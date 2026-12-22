"""Phase 3 第二批联合验收（F6/F7/F9/F5 交叉 + 名额不变量）。

覆盖任务书「八、联合测试」：
    - F6 + F7：历史终态冲突后拒绝 → 执行端进入死信；历史终态一致 → ACK 清 Outbox；
    - F6 + F9：历史 Run 冲突不污染 RetryIntent；
    - F9 + F5：重复对账不重复扣预算 / 不重复创建 Run；
    - 名额不变量：`Agent.active_runs == 实际活动 AgentRun 数量`，
      `AgentRegistry.active_runs == DB 活动名额`。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agent.agents.base import AgentResult
from agent.agents.registry import AgentRegistry
from agent.api.routes.ws import _handle_message
from agent.core.utils import utcnow
from agent.db.models import (
    Agent,
    AgentResultReceipt,
    AgentRetryIntent,
    AgentRun,
    Base,
    Subtask,
    Task,
)
from agent.executor.client import ExecutorClient
from agent.schemas.enums import (
    AgentRunStatus,
    AgentStatus,
    MessageType,
    SubtaskStatus,
    TaskStatus,
)
from agent.schemas.messages import WsEnvelope
from agent.services import dispatcher as dispatcher_module
from agent.services.dispatcher import _active_runs
from agent.services.registry import DeviceConnection
from agent.services.registry import registry as device_registry
from agent.services.result_receipts import (
    ResultReceiptService,
    reconcile_pending_receipts,
    result_receipt_service,
)
from agent.services.task_reconciler import TaskReconciler
from tests.fakes.fake_adapter import FakeAdapter

pytestmark = pytest.mark.anyio


# ---------------------------------------------------------------- 夹具


class SinkSocket:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_json(self, data: dict[str, Any]) -> None:
        self.sent.append(data)


class FakeClientSocket:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))


@pytest.fixture
async def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[dict[str, Any]]:
    monkeypatch.setenv("ORCHESTRATOR_MODE", "agents")
    monkeypatch.setenv("RETRY_BACKOFF_BASE_SECONDS", "0")
    monkeypatch.setenv("RETRY_BACKOFF_MAX_SECONDS", "0")
    from agent.config.settings import get_settings

    get_settings.cache_clear()

    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'joint.db'}",
        connect_args={"timeout": 30},
    )
    async with engine.begin() as conn:
        await conn.exec_driver_sql("PRAGMA journal_mode=WAL")
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    agent_registry = AgentRegistry(session_factory=factory)
    adapter = FakeAdapter()
    sink = SinkSocket()

    monkeypatch.setattr("agent.services.dispatcher.get_session_factory", lambda: factory)
    monkeypatch.setattr("agent.services.result_service.get_session_factory", lambda: factory)
    monkeypatch.setattr("agent.services.monitor.get_session_factory", lambda: factory)
    monkeypatch.setattr(
        "agent.services.result_receipts.result_receipt_service._session_factory", factory
    )
    monkeypatch.setattr("agent.services.dispatcher.agent_registry", agent_registry)
    monkeypatch.setattr(
        "agent.services.dispatcher.build_adapter", lambda record: adapter
    )
    monkeypatch.setattr(result_receipt_service, "_session_factory", factory)
    from agent.workflow import aggregator as aggregator_module

    def _no_real_llm(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("测试禁用真实模型调用")

    from agent.workflow import report as report_module

    monkeypatch.setattr(aggregator_module, "build_llm", _no_real_llm)
    monkeypatch.setattr(report_module, "build_llm", _no_real_llm)

    device_registry._devices["mac_1"] = DeviceConnection(
        device_id="mac_1",
        name="mac",
        hostname="mac",
        platform="macOS",
        websocket=sink,
        agent_ids=["claude_code"],
        result_outbox_stats={"available": True},
    )

    from agent.services.monitor import task_event_bus

    task_event_bus.reset()
    _active_runs.clear()

    async def add_agent(agent_id: str = "agent_a", max_concurrency: int = 2) -> None:
        async with factory() as session:
            session.add(
                Agent(
                    id=agent_id,
                    name=agent_id,
                    adapter_type="cli",
                    capabilities=["code_analysis"],
                    config={},
                    enabled=True,
                    status=AgentStatus.ONLINE.value,
                    max_concurrency=max_concurrency,
                    timeout_seconds=60,
                )
            )
            await session.commit()
        await agent_registry.load_from_db()

    yield {
        "engine": engine,
        "factory": factory,
        "registry": agent_registry,
        "adapter": adapter,
        "sink": sink,
        "add_agent": add_agent,
    }

    pending = [t for t in list(dispatcher_module._background_tasks) if not t.done()]
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    dispatcher_module._background_tasks.clear()
    _active_runs.clear()
    task_event_bus.reset()
    device_registry._devices.pop("mac_1", None)
    await engine.dispose()
    get_settings.cache_clear()


def _make_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ExecutorClient:
    settings = SimpleNamespace(
        idempotency_db_path=tmp_path / "executor-joint.sqlite3",
        executor_ws_url="ws://127.0.0.1:8765/ws/executor",
        device_token=None,
    )
    monkeypatch.setattr("agent.executor.client.get_settings", lambda: settings)
    monkeypatch.setattr("agent.executor.host_runner.get_settings", lambda: settings)
    return ExecutorClient(
        url="ws://127.0.0.1:8765/ws/executor",
        token="test-token",
        device_id="mac_1",
    )


async def _seed(
    factory: async_sessionmaker[AsyncSession],
    *,
    run_status: str = "running",
    output: str = "",
    error: str | None = None,
    exit_code: int | None = None,
    meta: dict[str, Any] | None = None,
    attempts: int = 1,
    retry_count: int = 0,
) -> dict[str, Any]:
    task_id = "task_joint"
    subtask_id = "sub_joint"
    async with factory() as session:
        session.add(
            Task(
                id=task_id,
                conversation_id="conv_joint",
                user_id="owner",
                user_input="检查项目并给出结论",
                title="joint",
                orchestrator_mode="agents",
                status=TaskStatus.RUNNING.value,
                retry_count=retry_count,
            )
        )
        session.add(
            Subtask(
                id=subtask_id,
                task_id=task_id,
                seq=1,
                title="子任务",
                capability="code_analysis",
                status=SubtaskStatus.RUNNING.value,
                assigned_agent_id="agent_a",
                started_at=utcnow(),
            )
        )
        run_ids: list[str] = []
        for attempt in range(1, attempts + 1):
            run_id = f"run_joint_{attempt}"
            run_ids.append(run_id)
            session.add(
                AgentRun(
                    id=run_id,
                    task_id=task_id,
                    subtask_id=subtask_id,
                    agent_id="agent_a",
                    device_id="mac_1",
                    attempt=attempt,
                    status=run_status if attempt == attempts else "failed",
                    output=output if attempt == attempts else "",
                    error=error if attempt == attempts else "历史失败",
                    exit_code=exit_code if attempt == attempts else 1,
                    meta=meta or {},
                    idempotency_key=f"{subtask_id}:{attempt}",
                )
            )
        await session.commit()
    return {
        "task_id": task_id,
        "subtask_id": subtask_id,
        "run_ids": run_ids,
        "source_run_id": run_ids[-1],
    }


async def _slot_snapshot(
    factory: async_sessionmaker[AsyncSession], agent_id: str
) -> dict[str, int]:
    """DB 活动名额 / 实际活动 AgentRun 数量 / 内存注册表名额。"""
    async with factory() as session:
        agent = await session.get(Agent, agent_id)
        open_runs = list(
            (
                await session.scalars(
                    select(AgentRun).where(
                        AgentRun.agent_id == agent_id,
                        AgentRun.status.in_(["pending", "running"]),
                    )
                )
            ).all()
        )
    record = agent_registry_record(agent_id)
    assert agent is not None
    return {
        "db_slot": int(agent.active_runs or 0),
        "open_runs": len(open_runs),
        "memory_slot": int(record or 0),
    }


def agent_registry_record(agent_id: str) -> int | None:
    from agent.services.dispatcher import agent_registry as live_registry

    record = live_registry.get(agent_id)
    return None if record is None else int(record.active_runs or 0)


async def _drain(timeout: float = 20.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        tasks = [t for t in list(dispatcher_module._background_tasks) if not t.done()]
        if not tasks:
            return
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise AssertionError("调度后台任务未在超时内结束")
        await asyncio.wait(tasks, timeout=remaining)


# ---------------------------------------------------------------- F6 + F7


async def test_joint_f6_f7_historical_conflict_reject_reaches_dead_letter(
    env: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    factory = env["factory"]
    info = await _seed(
        factory,
        run_status="completed",
        output="历史已经落库的产出",
        exit_code=0,
        meta={"stopped": True},
    )
    client = _make_client(tmp_path, monkeypatch)
    record = client._host_runner._result_outbox.enqueue(
        run_id=info["source_run_id"],
        task_id=info["task_id"],
        agent_id="agent_a",
        subtask_id=info["subtask_id"],
        status="completed",
        payload={
            "run_id": info["source_run_id"],
            "output": "与历史终态不同的新产出",
            "exit_code": 0,
            "meta": {"stopped": True},
        },
    )
    # 执行端把该结果发给云端（走真实上行消息处理）
    await _handle_message(
        WsEnvelope(
            type=MessageType.AGENT_COMPLETED.value,
            device_id="mac_1",
            task_id=info["task_id"],
            payload=record["payload"],
        ),
        device_id="mac_1",
    )
    rejections = [
        m for m in env["sink"].sent if m.get("type") == MessageType.AGENT_RESULT_REJECTED.value
    ]
    assert len(rejections) == 1
    # 执行端收到云端拒绝响应 → 转入死信
    await client._on_message(
        FakeClientSocket(), json.dumps(rejections[0])
    )
    dead = client._host_runner.dead_letter_results()
    assert len(dead) == 1
    assert dead[0]["result_id"] == record["result_id"]
    assert dead[0]["payload"] == record["payload"]
    assert dead[0]["dead_letter_reason"] == rejections[0]["payload"]["reason"]
    assert client._host_runner.pending_result_count() == 0
    stats = client._host_runner.result_outbox_stats()
    assert stats["pending_results"] == 0
    assert stats["dead_letter_results"] == 1
    # 云端业务未被污染
    async with factory() as session:
        run = await session.get(AgentRun, info["source_run_id"])
        receipts = list((await session.scalars(select(AgentResultReceipt))).all())
    assert run is not None and run.output == "历史已经落库的产出"
    assert receipts == []


async def test_joint_f6_f7_identical_history_acks_and_clears_outbox(
    env: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    factory = env["factory"]
    info = await _seed(
        factory,
        run_status="completed",
        output="done",
        exit_code=0,
        meta={"stopped": True, "artifacts": ["a.txt"]},
    )
    client = _make_client(tmp_path, monkeypatch)
    record = client._host_runner._result_outbox.enqueue(
        run_id=info["source_run_id"],
        task_id=info["task_id"],
        agent_id="agent_a",
        subtask_id=info["subtask_id"],
        status="completed",
        payload={
            "run_id": info["source_run_id"],
            "output": "done",
            "exit_code": 0,
            "artifacts": ["a.txt"],
            "meta": {"stopped": True},
        },
    )
    await _handle_message(
        WsEnvelope(
            type=MessageType.AGENT_COMPLETED.value,
            device_id="mac_1",
            task_id=info["task_id"],
            payload=record["payload"],
        ),
        device_id="mac_1",
    )
    acks = [m for m in env["sink"].sent if m.get("type") == MessageType.AGENT_RESULT_ACK.value]
    assert len(acks) == 1, f"一致的历史终态应 ACK：{env['sink'].sent}"
    await client._on_message(FakeClientSocket(), json.dumps(acks[0]))
    assert client._host_runner.pending_result_count() == 0
    assert client._host_runner.get_result(record["result_id"]) is None
    assert client._host_runner.dead_letter_results() == []
    async with factory() as session:
        receipts = list((await session.scalars(select(AgentResultReceipt))).all())
    assert receipts == []


# ---------------------------------------------------------------- F6 + F9


async def test_joint_f6_f9_historical_conflict_does_not_pollute_retry_intent(
    env: dict[str, Any],
) -> None:
    factory = env["factory"]
    info = await _seed(
        factory,
        run_status="completed",
        output="历史终态产出",
        exit_code=0,
        meta={"stopped": True},
    )
    now = utcnow()
    async with factory() as session:
        session.add(
            AgentRetryIntent(
                id="rtry_existing",
                task_id=info["task_id"],
                subtask_id=info["subtask_id"],
                result_id="rid_existing",
                source_run_id="run_previous",
                previous_agent_id="agent_a",
                attempt=2,
                reason="超时",
                switchable=True,
                backoff_seconds=0.0,
                not_before=now,
                budget_remaining=3,
                status="pending",
                created_at=now,
                updated_at=now,
            )
        )
        await session.commit()

    await _handle_message(
        WsEnvelope(
            type=MessageType.AGENT_COMPLETED.value,
            device_id="mac_1",
            task_id=info["task_id"],
            payload={
                "run_id": info["source_run_id"],
                "result_id": "rid_conflicting_history",
                "output": "与历史终态不同的产出",
                "exit_code": 0,
                "meta": {"stopped": True},
            },
        ),
        device_id="mac_1",
    )
    async with factory() as session:
        intents = list((await session.scalars(select(AgentRetryIntent))).all())
        task = await session.get(Task, info["task_id"])
        receipts = list((await session.scalars(select(AgentResultReceipt))).all())
        run = await session.get(AgentRun, info["source_run_id"])
    assert [intent.id for intent in intents] == ["rtry_existing"]
    assert intents[0].status == "pending"
    assert intents[0].error is None
    assert task is not None and int(task.retry_count or 0) == 0
    assert receipts == []
    assert run is not None and run.output == "历史终态产出"
    rejections = [
        m for m in env["sink"].sent if m.get("type") == MessageType.AGENT_RESULT_REJECTED.value
    ]
    assert len(rejections) == 1


# ---------------------------------------------------------------- F9 + F5


async def test_joint_f9_f5_repeated_reconciler_keeps_budget_and_slot_invariants(
    env: dict[str, Any],
) -> None:
    factory = env["factory"]
    await env["add_agent"]("agent_a", 2)
    adapter: FakeAdapter = env["adapter"]
    adapter.results = [
        AgentResult(status=AgentRunStatus.COMPLETED, output="重试成功", exit_code=0)
    ]
    info = await _seed(
        factory,
        run_status="running",
        attempts=1,
    )
    decision = await ResultReceiptService(factory).accept_terminal_result(
        result_id="rid_timeout_joint",
        run_id=info["source_run_id"],
        task_id=info["task_id"],
        subtask_id=None,
        agent_id=None,
        device_id="mac_1",
        status="failed",
        message_type="agent.failed",
        payload={
            "run_id": info["source_run_id"],
            "result_id": "rid_timeout_joint",
            "error": "运行超时（超过 60 秒）",
            "exit_code": None,
            "output": "",
            "meta": {"stopped": True, "status": "timeout"},
        },
    )
    assert decision.accepted, decision.reason

    # 重复对账：不得重复扣预算/写意图
    for _ in range(3):
        await reconcile_pending_receipts(factory)
    async with factory() as session:
        intents = list((await session.scalars(select(AgentRetryIntent))).all())
        task = await session.get(Task, info["task_id"])
    assert len(intents) == 1
    assert task is not None and int(task.retry_count or 0) == 1

    # 让调度接管：租约过期 → Reconciler 扫到并启动重试
    old = utcnow() - timedelta(seconds=3600)
    async with factory() as session:
        await session.execute(
            update(Task)
            .where(Task.id == info["task_id"])
            .values(lease_owner="crashed", lease_expires_at=old, heartbeat_at=old, updated_at=old)
        )
        await session.commit()

    reconciler = TaskReconciler(session_factory=factory)
    await reconciler.run_once()
    await reconciler.run_once()
    await _drain()

    async with factory() as session:
        intents = list((await session.scalars(select(AgentRetryIntent))).all())
        task = await session.get(Task, info["task_id"])
        runs = list(
            (
                await session.scalars(
                    select(AgentRun).where(AgentRun.subtask_id == info["subtask_id"])
                )
            ).all()
        )
    assert len(intents) == 1
    assert intents[0].status in ("launched", "done")
    assert task is not None and int(task.retry_count or 0) == 1
    assert len(runs) == 2, f"重复 Reconciler 不得创建重复 Run：{[r.id for r in runs]}"
    slots = await _slot_snapshot(factory, "agent_a")
    assert slots == {"db_slot": 0, "open_runs": 0, "memory_slot": 0}


async def test_joint_active_run_and_registry_slot_invariants_during_retry(
    env: dict[str, Any],
) -> None:
    """活动运行期间：库名额 == 内存名额 == 实际活动 AgentRun 数。"""
    factory = env["factory"]
    await env["add_agent"]("agent_a", 2)
    adapter: FakeAdapter = env["adapter"]
    adapter.delay = 0.3
    info = await _seed(factory, run_status="running", attempts=1)
    decision = await ResultReceiptService(factory).accept_terminal_result(
        result_id="rid_timeout_live",
        run_id=info["source_run_id"],
        task_id=info["task_id"],
        subtask_id=None,
        agent_id=None,
        device_id="mac_1",
        status="failed",
        message_type="agent.failed",
        payload={
            "run_id": info["source_run_id"],
            "result_id": "rid_timeout_live",
            "error": "运行超时（超过 60 秒）",
            "exit_code": None,
            "output": "",
            "meta": {"stopped": True, "status": "timeout"},
        },
    )
    assert decision.accepted, decision.reason

    old = utcnow() - timedelta(seconds=3600)
    async with factory() as session:
        await session.execute(
            update(Task)
            .where(Task.id == info["task_id"])
            .values(lease_owner="crashed", lease_expires_at=old, heartbeat_at=old, updated_at=old)
        )
        await session.commit()
    reconciler = TaskReconciler(session_factory=factory)
    await reconciler.run_once()

    observed: dict[str, int] | None = None
    for _ in range(100):
        async with factory() as session:
            open_runs = list(
                (
                    await session.scalars(
                        select(AgentRun).where(
                            AgentRun.agent_id == "agent_a",
                            AgentRun.status.in_(["pending", "running"]),
                        )
                    )
                ).all()
            )
        if open_runs:
            observed = await _slot_snapshot(factory, "agent_a")
            break
        await asyncio.sleep(0.01)
    assert observed is not None, "重试 run 未启动"
    assert observed["open_runs"] == 1
    assert observed["db_slot"] == observed["open_runs"], observed
    assert observed["memory_slot"] == observed["db_slot"], observed

    await _drain()
    final = await _slot_snapshot(factory, "agent_a")
    assert final == {"db_slot": 0, "open_runs": 0, "memory_slot": 0}
    async with factory() as session:
        task = await session.get(Task, info["task_id"])
        runs = list(
            (
                await session.scalars(
                    select(AgentRun).where(AgentRun.subtask_id == info["subtask_id"])
                )
            ).all()
        )
        intents = list((await session.scalars(select(AgentRetryIntent))).all())
    assert task is not None and task.status == TaskStatus.SUCCEEDED.value
    assert len(runs) == 2
    assert len(intents) == 1 and intents[0].status == "done"
