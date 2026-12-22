"""Phase 3：云端恢复终态结果的「继续重试」测试。

覆盖：
    A. 恢复重试基本链路：TIMEOUT / 传输类 FAILED → 持久化意图 → 新 run → 真正派发执行；
    B. 不允许重试的情况：业务失败 / CANCELLED / cancel_confirmed=False / 超 attempt /
       预算耗尽 / 任务已取消 / run 已终态 / 子任务已被其他路径收尾；
    C. Agent 重新路由：换人、原 Agent 无名额、有 artifacts 必须同 Agent、
       适配器构造失败要还名额、回退原 Agent；
    D. 崩溃与幂等：意图后崩溃、新 run 创建后崩溃、下发后重启、重复恢复、并发扫描、
       无 Agent 期间持续扫描、成功后再次扫描；
    E. 任务继续推进：依赖子任务继续执行、不可重试失败正常汇总、任务进正确终态。

全部用真实 SQLite 文件库（WAL）+ FakeAdapter；不启动真实 Agent，不打真实模型。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agent.agents.base import AgentResult
from agent.agents.registry import AgentRegistry
from agent.core.utils import utcnow
from agent.db.models import (
    Agent,
    AgentResultReceipt,
    AgentRetryIntent,
    AgentRun,
    Base,
    ExecutionLog,
    Subtask,
    Task,
)
from agent.schemas.enums import (
    AgentRunStatus,
    AgentStatus,
    ApprovalDecision,
    SubtaskStatus,
    TaskStatus,
)
from agent.schemas.task import SubtaskPlan
from agent.services import dispatcher as dispatcher_module
from agent.services.dispatcher import _active_runs
from agent.services.result_receipts import (
    ReceiptDecision,
    ResultReceiptService,
    reconcile_pending_receipts,
    reconcile_receipt,
)
from agent.services.retry_intents import RetryIntentService
from agent.services.task_reconciler import TaskReconciler
from agent.services.task_service import TaskService
from tests.fakes.fake_adapter import FakeAdapter

pytestmark = pytest.mark.anyio

GOOD_OUTPUT = "已完成子任务分析：检查通过，关键结论与改动说明如下，无阻塞问题。"


# ---------------------------------------------------------------- 夹具


@pytest.fixture
async def recovery_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[dict[str, Any]]:
    """独立 SQLite + 独立注册表 + 可编排 FakeAdapter + 恢复依赖全部指向测试库。"""
    monkeypatch.setenv("ORCHESTRATOR_MODE", "agents")
    # 测试默认不退避，避免无谓等待（退避另用专门用例）
    monkeypatch.setenv("RETRY_BACKOFF_BASE_SECONDS", "0")
    monkeypatch.setenv("RETRY_BACKOFF_MAX_SECONDS", "0")
    from agent.config.settings import get_settings

    get_settings.cache_clear()

    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'recovery.db'}",
        connect_args={"timeout": 30},
    )
    async with engine.begin() as conn:
        await conn.exec_driver_sql("PRAGMA journal_mode=WAL")
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    registry = AgentRegistry(session_factory=factory)
    holder: dict[str, FakeAdapter] = {"adapter": FakeAdapter()}
    build_calls: list[str] = []

    monkeypatch.setattr(
        "agent.services.dispatcher.get_session_factory", lambda: factory
    )
    monkeypatch.setattr(
        "agent.services.result_service.get_session_factory", lambda: factory
    )
    monkeypatch.setattr(
        "agent.services.monitor.get_session_factory", lambda: factory
    )
    monkeypatch.setattr(
        "agent.services.result_receipts.result_receipt_service._session_factory",
        factory,
    )
    monkeypatch.setattr("agent.services.dispatcher.agent_registry", registry)
    monkeypatch.setattr(
        "agent.services.dispatcher.build_adapter",
        lambda record: (build_calls.append(record.id), holder["adapter"])[1],
    )

    def _no_real_llm(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("测试禁用真实模型调用")

    monkeypatch.setattr("agent.workflow.aggregator.build_llm", _no_real_llm)

    from agent.services.monitor import task_event_bus

    task_event_bus.reset()
    _active_runs.clear()

    async def add_agents(entries: list[tuple[str, list[str], int]]) -> None:
        """插入 Agent 并加载到注册表；entries: (id, capabilities, max_concurrency)。"""
        async with factory() as session:
            for agent_id, capabilities, max_concurrency in entries:
                session.add(
                    Agent(
                        id=agent_id,
                        name=agent_id,
                        adapter_type="cli",
                        capabilities=capabilities,
                        config={},
                        enabled=True,
                        status=AgentStatus.ONLINE.value,
                        max_concurrency=max_concurrency,
                        timeout_seconds=60,
                    )
                )
            await session.commit()
        await registry.load_from_db()

    yield {
        "factory": factory,
        "registry": registry,
        "holder": holder,
        "build_calls": build_calls,
        "add_agents": add_agents,
    }

    # 清理残留后台调度任务，避免污染下一个用例
    pending = [t for t in list(dispatcher_module._background_tasks) if not t.done()]
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    dispatcher_module._background_tasks.clear()
    _active_runs.clear()
    task_event_bus.reset()
    await engine.dispose()
    get_settings.cache_clear()


# ---------------------------------------------------------------- 造数据 / 工具


def _plan(sid: str, *, depends_on: list[str] | None = None) -> SubtaskPlan:
    return SubtaskPlan(
        id=sid,
        title=f"子任务 {sid}",
        description=f"执行 {sid}",
        capability="code_analysis",
        depends_on=depends_on or [],
        requires_approval=False,
    )


async def _seed_task(
    factory: async_sessionmaker[AsyncSession],
    plans: list[SubtaskPlan],
    *,
    agent_id: str = "agent_a",
    attempt: int = 1,
    task_status: TaskStatus = TaskStatus.RUNNING,
    subtask_status: SubtaskStatus = SubtaskStatus.RUNNING,
    stale: bool = True,
) -> dict[str, Any]:
    """建「云端崩溃后遗留」的任务：任务 running、首个子任务有 open run。"""
    async with factory() as session:
        service = TaskService(session)
        conversation = await service.create_conversation("恢复重试")
        task = await service.create_task("恢复重试任务", conversation.id)
        task.orchestrator_mode = "agents"
        await service.mark_planning(task)
        rows = await service.store_subtasks(task.id, plans)
        await service.record_approval(task, ApprovalDecision.APPROVE)
        await service.transition(task, TaskStatus.RUNNING)

        subtask_id = rows[0].id
        await service.transition_subtask(subtask_id, SubtaskStatus.READY)
        await service.transition_subtask(subtask_id, SubtaskStatus.ASSIGNED)
        run = await service.start_run(subtask_id, agent_id, attempt)
        assert run is not None
        if subtask_status is not SubtaskStatus.RUNNING:
            await service.transition_subtask(subtask_id, subtask_status)
        if task_status is not TaskStatus.RUNNING:
            await service.transition(task, task_status)

        now = utcnow()
        old = now - timedelta(seconds=3600)
        values: dict[str, Any] = {
            "lease_owner": "crashed-instance",
            "lease_expires_at": old,
        }
        if stale:
            values.update(heartbeat_at=old, updated_at=old)
        else:
            values["heartbeat_at"] = now
        await session.execute(
            update(Task).where(Task.id == task.id).values(**values)
        )
        await session.commit()
        return {
            "task_id": task.id,
            "subtask_id": subtask_id,
            "subtask_ids": [row.id for row in rows],
            "run_id": run.id,
        }


async def _expire_task(factory: async_sessionmaker[AsyncSession], task_id: str) -> None:
    """把任务租约与心跳拨到过期/陈旧（模拟上一任进程已死）。"""
    old = utcnow() - timedelta(seconds=3600)
    async with factory() as session:
        await session.execute(
            update(Task)
            .where(Task.id == task_id)
            .values(
                lease_owner="crashed-instance",
                lease_expires_at=old,
                heartbeat_at=old,
                updated_at=old,
            )
        )
        await session.commit()


async def _accept_receipt(
    factory: async_sessionmaker[AsyncSession],
    *,
    result_id: str,
    run_id: str,
    task_id: str,
    status: str,
    message_type: str,
    payload: dict[str, Any],
    expect_accepted: bool = True,
) -> ReceiptDecision:
    """像云端收到终态结果那样：只落持久化回执（不经过实时 broker）。

    `expect_accepted=False` 用于「与历史终态冲突必须被拒绝」的场景。
    """
    service = ResultReceiptService(factory)
    decision = await service.accept_terminal_result(
        result_id=result_id,
        run_id=run_id,
        task_id=task_id,
        subtask_id=None,
        agent_id=None,
        device_id="mac_1",
        status=status,
        message_type=message_type,
        payload=payload,
    )
    if expect_accepted:
        assert decision.accepted, decision.reason
    else:
        assert not decision.accepted, "历史终态冲突必须被拒绝"
    return decision


def _timeout_payload(run_id: str, result_id: str, **meta_overrides: Any) -> dict[str, Any]:
    meta: dict[str, Any] = {"stopped": True, "status": "timeout"}
    meta.update(meta_overrides)
    return {
        "run_id": run_id,
        "result_id": result_id,
        "error": "运行超时（超过 60 秒）",
        "exit_code": None,
        "output": "",
        "meta": meta,
    }


def _failed_payload(
    run_id: str, result_id: str, *, error: str, status: str = "failed", stopped: bool = True
) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "result_id": result_id,
        "error": error,
        "exit_code": 1 if status == "failed" else None,
        "output": "",
        "meta": {"stopped": stopped, "status": status},
    }


def _completed_payload(
    run_id: str, result_id: str, *, output: str = GOOD_OUTPUT, artifacts: list[str] | None = None
) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "result_id": result_id,
        "output": output,
        "exit_code": 0,
        "artifacts": list(artifacts or []),
        "meta": {"stopped": True, "status": "completed"},
    }


async def _drain_dispatcher(timeout: float = 10.0) -> None:
    """等待 dispatcher 起的后台调度任务跑完（含子任务执行与汇总）。"""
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


async def _snapshot(
    factory: async_sessionmaker[AsyncSession], task_id: str
) -> dict[str, Any]:
    """读任务的完整业务快照（新会话，避免读到调度器缓存的对象）。"""
    async with factory() as session:
        task = await session.get(Task, task_id, populate_existing=True)
        subtasks = (
            await session.scalars(
                select(Subtask)
                .where(Subtask.task_id == task_id)
                .order_by(Subtask.seq)
                .execution_options(populate_existing=True)
            )
        ).all()
        runs = (
            await session.scalars(
                select(AgentRun)
                .where(AgentRun.task_id == task_id)
                .order_by(AgentRun.attempt)
                .execution_options(populate_existing=True)
            )
        ).all()
        intents = (
            await session.scalars(
                select(AgentRetryIntent)
                .where(AgentRetryIntent.task_id == task_id)
                .order_by(AgentRetryIntent.created_at)
                .execution_options(populate_existing=True)
            )
        ).all()
        receipts = (await session.scalars(select(AgentResultReceipt))).all()
        agents = (await session.scalars(select(Agent))).all()
        logs = (
            await session.scalars(
                select(ExecutionLog)
                .where(ExecutionLog.task_id == task_id)
                .order_by(ExecutionLog.id)
                .execution_options(populate_existing=True)
            )
        ).all()
        return {
            "task": task,
            "subtasks": list(subtasks),
            "runs": list(runs),
            "intents": list(intents),
            "receipts": list(receipts),
            "agents": {row.id: row for row in agents},
            "logs": list(logs),
        }


async def _recover_and_drain(
    env: dict[str, Any], *, result_id_already: bool = False
) -> None:
    """恢复扫描 + 恢复轮询 + 等调度跑完（多数用例共用的「重启后恢复」序列）。"""
    factory = env["factory"]
    if not result_id_already:
        await reconcile_pending_receipts(factory)
    reconciler = TaskReconciler(session_factory=factory)
    await reconciler.run_once()
    await _drain_dispatcher()


# ---------------------------------------------------------------- A 基本恢复重试


async def test_recovered_timeout_retries_and_task_continues(
    recovery_env: dict[str, Any],
) -> None:
    """重启后恢复 TIMEOUT：按原规则重试 → 新 run → 依赖子任务继续 → 任务 succeeded。"""
    factory = recovery_env["factory"]
    await recovery_env["add_agents"](
        [("agent_a", ["code_analysis"], 1), ("agent_b", ["code_analysis"], 1)]
    )
    recovery_env["holder"]["adapter"] = FakeAdapter(
        results=[
            AgentResult(status=AgentRunStatus.COMPLETED, output=GOOD_OUTPUT, exit_code=0),
            AgentResult(status=AgentRunStatus.COMPLETED, output=GOOD_OUTPUT, exit_code=0),
        ]
    )
    info = await _seed_task(
        factory, [_plan("s1"), _plan("s2", depends_on=["s1"])]
    )
    task_id, subtask_id, run1_id = info["task_id"], info["subtask_id"], info["run_id"]

    from agent.services.monitor import task_event_bus

    stream = task_event_bus.subscribe(task_id)

    await _accept_receipt(
        factory,
        result_id="rid_timeout",
        run_id=run1_id,
        task_id=task_id,
        status="failed",
        message_type="agent.failed",
        payload=_timeout_payload(run1_id, "rid_timeout"),
    )
    await _recover_and_drain(recovery_env)

    snap = await _snapshot(factory, task_id)
    task = snap["task"]
    runs = snap["runs"]
    intents = snap["intents"]
    receipt = snap["receipts"][0]

    # 1) 任务最终正确终态 + 依赖子任务继续执行完成
    assert task is not None and task.status == TaskStatus.SUCCEEDED.value
    assert [st.status for st in snap["subtasks"]] == ["completed", "completed"]
    assert snap["subtasks"][0].id == subtask_id

    # 2) attempt 正确递增；旧 run 完整保留
    s1_runs = [run for run in runs if run.subtask_id == subtask_id]
    assert [run.attempt for run in s1_runs] == [1, 2]
    assert [run.status for run in s1_runs] == ["timeout", "completed"]
    assert s1_runs[0].id == run1_id
    assert s1_runs[0].error and "超时" in s1_runs[0].error
    assert s1_runs[1].agent_id == "agent_b"  # 无 artifacts → 按原规则换人
    assert s1_runs[1].idempotency_key == f"{subtask_id}:2"

    # 3) 新 run 真正进入执行调度（FakeAdapter 收到新 run_id 的请求）
    adapter = recovery_env["holder"]["adapter"]
    assert len(adapter.calls) == 2  # 重试 run + 依赖子任务 s2
    assert adapter.calls[0].run_id == s1_runs[1].id
    assert adapter.calls[0].agent_id == "agent_b"
    assert adapter.calls[1].subtask_id == snap["subtasks"][1].id

    # 4) 重试意图：launched → done，记录新 run / 切换 Agent / 预算
    assert len(intents) == 1
    intent = intents[0]
    assert intent.result_id == "rid_timeout"
    assert intent.source_run_id == run1_id
    assert intent.status == "done"
    assert intent.previous_agent_id == "agent_a"
    assert intent.agent_id == "agent_b"
    assert intent.new_run_id == s1_runs[1].id
    assert intent.switched is True
    assert intent.attempt == 2
    assert intent.budget_remaining == max(0, 11)  # 默认 task_max_retries=12，扣 1

    # 5) 任务级预算只扣一次
    assert task.retry_count == 1

    # 6) 审计：execution_logs(kind=agent_run) + subtask_retry 事件
    retry_logs = [
        log
        for log in snap["logs"]
        if log.kind == "agent_run" and "恢复重试" in log.message
    ]
    assert retry_logs, "恢复重试必须写 execution_logs"
    message = retry_logs[0].message
    assert f"原run={run1_id}" in message
    assert f"新run={s1_runs[1].id}" in message
    assert "回执=rid_timeout" in message
    assert "agent_a → agent_b" in message
    assert "切换 Agent" in message
    assert "退避" in message
    assert "重试预算剩余=" in message
    assert "第 2 次重试" in message

    events = [event async for event in stream]
    retry_events = [e for e in events if e["kind"] == "subtask_retry"]
    assert len(retry_events) == 1
    assert "恢复重试" in retry_events[0]["message"]

    # 7) 回执已收尾（在意图启动时标记）
    assert receipt.reconciled_at is not None


async def test_recovered_transport_failed_retries_with_same_agent_when_single(
    recovery_env: dict[str, Any],
) -> None:
    """重启后恢复传输类 FAILED：只有一个 Agent 时沿用原 Agent（不伪造成换人）。"""
    factory = recovery_env["factory"]
    await recovery_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    recovery_env["holder"]["adapter"] = FakeAdapter(
        results=[AgentResult(status=AgentRunStatus.COMPLETED, output=GOOD_OUTPUT, exit_code=0)]
    )
    info = await _seed_task(factory, [_plan("s1")])
    task_id, run1_id = info["task_id"], info["run_id"]

    await _accept_receipt(
        factory,
        result_id="rid_transport",
        run_id=run1_id,
        task_id=task_id,
        status="failed",
        message_type="agent.failed",
        payload=_failed_payload(
            run1_id, "rid_transport", error="连接失败：传输中断"
        ),
    )
    await _recover_and_drain(recovery_env)

    snap = await _snapshot(factory, task_id)
    assert snap["task"] is not None and snap["task"].status == TaskStatus.SUCCEEDED.value
    assert [run.attempt for run in snap["runs"]] == [1, 2]
    assert [run.status for run in snap["runs"]] == ["failed", "completed"]
    assert snap["runs"][1].agent_id == "agent_a"
    intent = snap["intents"][0]
    assert intent.status == "done"
    assert intent.agent_id == "agent_a"
    assert intent.switched is False
    assert intent.reason and "传输" in intent.reason
    assert [call.run_id for call in recovery_env["holder"]["adapter"].calls] == [
        snap["runs"][1].id
    ]


# ---------------------------------------------------------------- B 不允许重试


async def test_business_failure_is_not_retried_and_task_aggregates(
    recovery_env: dict[str, Any],
) -> None:
    """普通业务 FAILED：不产生意图、不启动新 Agent，正常收尾并汇总到终态。"""
    factory = recovery_env["factory"]
    await recovery_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    info = await _seed_task(factory, [_plan("s1")])
    task_id, run1_id = info["task_id"], info["run_id"]

    await _accept_receipt(
        factory,
        result_id="rid_business",
        run_id=run1_id,
        task_id=task_id,
        status="failed",
        message_type="agent.failed",
        payload=_failed_payload(run1_id, "rid_business", error="测试没通过（业务失败）"),
    )
    await _recover_and_drain(recovery_env)

    snap = await _snapshot(factory, task_id)
    assert snap["intents"] == []
    assert len(snap["runs"]) == 1  # 没有新 run
    assert recovery_env["holder"]["adapter"].calls == []
    assert snap["subtasks"][0].status == "failed"
    assert snap["task"] is not None
    assert snap["task"].status in {TaskStatus.FAILED.value, TaskStatus.PARTIAL.value}
    assert snap["task"].retry_count == 0
    assert snap["receipts"][0].reconciled_at is not None


async def test_cancelled_result_is_not_retried(
    recovery_env: dict[str, Any],
) -> None:
    """CANCELLED 结果不允许重试。"""
    factory = recovery_env["factory"]
    await recovery_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    info = await _seed_task(factory, [_plan("s1")])
    task_id, run1_id = info["task_id"], info["run_id"]

    await _accept_receipt(
        factory,
        result_id="rid_cancelled",
        run_id=run1_id,
        task_id=task_id,
        status="failed",
        message_type="agent.failed",
        payload=_failed_payload(
            run1_id, "rid_cancelled", error="运行被取消", status="cancelled"
        ),
    )
    await reconcile_pending_receipts(factory)

    snap = await _snapshot(factory, task_id)
    assert snap["intents"] == []
    assert len(snap["runs"]) == 1
    assert snap["subtasks"][0].status == "cancelled"
    assert snap["task"].retry_count == 0  # type: ignore[union-attr]


async def test_cancel_unconfirmed_never_retries(
    recovery_env: dict[str, Any],
) -> None:
    """cancel_confirmed=False（Host 未确认进程树停止）绝不重试。"""
    factory = recovery_env["factory"]
    await recovery_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    info = await _seed_task(factory, [_plan("s1")])
    task_id, run1_id = info["task_id"], info["run_id"]

    await _accept_receipt(
        factory,
        result_id="rid_unconfirmed",
        run_id=run1_id,
        task_id=task_id,
        status="failed",
        message_type="agent.failed",
        payload=_timeout_payload(run1_id, "rid_unconfirmed", stopped=False),
    )
    await reconcile_pending_receipts(factory)

    snap = await _snapshot(factory, task_id)
    assert snap["intents"] == []
    assert len(snap["runs"]) == 1
    assert snap["subtasks"][0].status == "failed"
    assert snap["task"].retry_count == 0  # type: ignore[union-attr]


async def test_attempt_beyond_limit_not_retried(
    recovery_env: dict[str, Any],
) -> None:
    """超过最大 attempt（step_max_retries）不再重试。"""
    factory = recovery_env["factory"]
    await recovery_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    info = await _seed_task(factory, [_plan("s1")], attempt=5)
    task_id, run1_id = info["task_id"], info["run_id"]

    await _accept_receipt(
        factory,
        result_id="rid_attempt5",
        run_id=run1_id,
        task_id=task_id,
        status="failed",
        message_type="agent.failed",
        payload=_timeout_payload(run1_id, "rid_attempt5"),
    )
    await reconcile_pending_receipts(factory)

    snap = await _snapshot(factory, task_id)
    assert snap["intents"] == []
    assert len(snap["runs"]) == 1
    assert snap["task"].retry_count == 0  # type: ignore[union-attr]


async def test_task_retry_budget_exhausted_not_retried(
    recovery_env: dict[str, Any],
) -> None:
    """任务级预算耗尽：不重试、不扣预算、正常收尾。"""
    from agent.config.settings import get_settings

    factory = recovery_env["factory"]
    limit = get_settings().task_max_retries
    await recovery_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    info = await _seed_task(factory, [_plan("s1")])
    task_id, run1_id = info["task_id"], info["run_id"]
    async with factory() as session:
        await session.execute(
            update(Task).where(Task.id == task_id).values(retry_count=limit)
        )
        await session.commit()

    await _accept_receipt(
        factory,
        result_id="rid_budget",
        run_id=run1_id,
        task_id=task_id,
        status="failed",
        message_type="agent.failed",
        payload=_timeout_payload(run1_id, "rid_budget"),
    )
    await reconcile_pending_receipts(factory)

    snap = await _snapshot(factory, task_id)
    assert snap["intents"] == []
    assert len(snap["runs"]) == 1
    assert snap["task"].retry_count == limit  # type: ignore[union-attr]
    assert snap["subtasks"][0].status == "timeout"
    assert snap["receipts"][0].reconciled_at is not None


async def test_cancelled_task_never_restarts_agent(
    recovery_env: dict[str, Any],
) -> None:
    """任务已取消：绝不重新启动 Agent。"""
    factory = recovery_env["factory"]
    await recovery_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    info = await _seed_task(
        factory,
        [_plan("s1")],
        task_status=TaskStatus.CANCELLED,
        subtask_status=SubtaskStatus.CANCELLED,
    )
    task_id, run1_id = info["task_id"], info["run_id"]

    await _accept_receipt(
        factory,
        result_id="rid_task_cancelled",
        run_id=run1_id,
        task_id=task_id,
        status="failed",
        message_type="agent.failed",
        payload=_timeout_payload(run1_id, "rid_task_cancelled"),
    )
    await reconcile_pending_receipts(factory)
    await TaskReconciler(session_factory=factory).run_once()
    await _drain_dispatcher()

    snap = await _snapshot(factory, task_id)
    assert snap["intents"] == []
    assert len(snap["runs"]) == 1
    assert snap["task"] is not None and snap["task"].status == TaskStatus.CANCELLED.value
    assert snap["subtasks"][0].status == "cancelled"
    assert recovery_env["holder"]["adapter"].calls == []


async def test_terminal_run_not_overwritten_and_no_retry(
    recovery_env: dict[str, Any],
) -> None:
    """run 已是 timeout 终态：迟到回执与历史终态冲突 → 拒绝，不覆盖、不建意图。

    F6 语义：不创建 Receipt、不产生 RetryIntent、AgentRun/Subtask 终态一字不改。
    """
    factory = recovery_env["factory"]
    await recovery_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    info = await _seed_task(
        factory,
        [_plan("s1")],
        subtask_status=SubtaskStatus.TIMEOUT,
    )
    task_id, run1_id = info["task_id"], info["run_id"]
    async with factory() as session:
        await session.execute(
            update(AgentRun)
            .where(AgentRun.id == run1_id)
            .values(status=AgentRunStatus.TIMEOUT.value, error="已超时收尾")
        )
        await session.commit()

    decision = await _accept_receipt(
        factory,
        result_id="rid_late_terminal",
        run_id=run1_id,
        task_id=task_id,
        status="failed",
        message_type="agent.failed",
        payload=_timeout_payload(run1_id, "rid_late_terminal"),
        expect_accepted=False,
    )
    assert decision.reason == "该 run 已有不同的历史终态结果"
    assert decision.status == "failed"
    await reconcile_pending_receipts(factory)

    snap = await _snapshot(factory, task_id)
    assert snap["intents"] == []
    assert snap["receipts"] == []
    assert snap["runs"][0].status == "timeout"
    assert snap["runs"][0].error == "已超时收尾"
    assert snap["runs"][0].output in (None, "")
    assert snap["subtasks"][0].status == "timeout"

    # 即便重复投递同一冲突结果，也仍是被拒绝且业务状态不变
    await _accept_receipt(
        factory,
        result_id="rid_late_terminal",
        run_id=run1_id,
        task_id=task_id,
        status="failed",
        message_type="agent.failed",
        payload=_timeout_payload(run1_id, "rid_late_terminal"),
        expect_accepted=False,
    )
    await reconcile_pending_receipts(factory)
    snap_after = await _snapshot(factory, task_id)
    assert snap_after["intents"] == []
    assert snap_after["receipts"] == []
    assert snap_after["runs"][0].status == "timeout"
    assert snap_after["runs"][0].error == "已超时收尾"


async def test_subtask_finalized_by_other_path_never_retries(
    recovery_env: dict[str, Any],
) -> None:
    """子任务已被其他路径收尾：不重试、不覆盖子任务状态。"""
    factory = recovery_env["factory"]
    await recovery_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    info = await _seed_task(
        factory,
        [_plan("s1")],
        task_status=TaskStatus.AGGREGATING,
        subtask_status=SubtaskStatus.FAILED,
    )
    task_id, run1_id = info["task_id"], info["run_id"]

    await _accept_receipt(
        factory,
        result_id="rid_subtask_done",
        run_id=run1_id,
        task_id=task_id,
        status="failed",
        message_type="agent.failed",
        payload=_timeout_payload(run1_id, "rid_subtask_done"),
    )
    await reconcile_pending_receipts(factory)

    snap = await _snapshot(factory, task_id)
    assert snap["intents"] == []
    assert len(snap["runs"]) == 1
    assert snap["runs"][0].status == "timeout"
    assert snap["subtasks"][0].status == "failed"
    assert snap["receipts"][0].reconciled_at is not None


# ---------------------------------------------------------------- C Agent 重路由


async def test_reroute_to_other_agent_when_original_unavailable(
    recovery_env: dict[str, Any],
) -> None:
    """原 Agent 不可用（被禁用/下架），有别的可用 Agent → 换人重试。"""
    factory = recovery_env["factory"]
    await recovery_env["add_agents"](
        [("agent_a", ["code_analysis"], 1), ("agent_b", ["code_analysis"], 1)]
    )
    # 原 Agent 在播种后被禁用（注册表重新加载后不可选）
    async with factory() as session:
        await session.execute(
            update(Agent).where(Agent.id == "agent_a").values(enabled=False)
        )
        await session.commit()
    await recovery_env["registry"].load_from_db()
    recovery_env["holder"]["adapter"] = FakeAdapter(
        results=[AgentResult(status=AgentRunStatus.COMPLETED, output=GOOD_OUTPUT, exit_code=0)]
    )
    info = await _seed_task(factory, [_plan("s1")], agent_id="agent_a")
    task_id, run1_id = info["task_id"], info["run_id"]

    await _accept_receipt(
        factory,
        result_id="rid_reroute",
        run_id=run1_id,
        task_id=task_id,
        status="failed",
        message_type="agent.failed",
        payload=_timeout_payload(run1_id, "rid_reroute"),
    )
    await _recover_and_drain(recovery_env)

    snap = await _snapshot(factory, task_id)
    assert snap["task"].status == TaskStatus.SUCCEEDED.value  # type: ignore[union-attr]
    assert snap["runs"][1].agent_id == "agent_b"
    assert snap["intents"][0].switched is True
    assert [call.agent_id for call in recovery_env["holder"]["adapter"].calls] == [
        "agent_b"
    ]


async def test_original_agent_reused_when_it_has_slot(
    recovery_env: dict[str, Any],
) -> None:
    """只有一个 Agent 且它有名额：沿用原 Agent（同 Agent 重试）。"""
    factory = recovery_env["factory"]
    await recovery_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    recovery_env["holder"]["adapter"] = FakeAdapter(
        results=[AgentResult(status=AgentRunStatus.COMPLETED, output=GOOD_OUTPUT, exit_code=0)]
    )
    info = await _seed_task(factory, [_plan("s1")], agent_id="agent_a")
    task_id, run1_id = info["task_id"], info["run_id"]

    await _accept_receipt(
        factory,
        result_id="rid_same_agent",
        run_id=run1_id,
        task_id=task_id,
        status="failed",
        message_type="agent.failed",
        payload=_timeout_payload(run1_id, "rid_same_agent"),
    )
    await _recover_and_drain(recovery_env)

    snap = await _snapshot(factory, task_id)
    assert snap["task"].status == TaskStatus.SUCCEEDED.value  # type: ignore[union-attr]
    assert snap["runs"][1].agent_id == "agent_a"
    assert snap["intents"][0].switched is False
    assert snap["agents"]["agent_a"].active_runs == 0  # 名额归还


async def test_no_slot_and_no_other_agent_keeps_intent_pending(
    recovery_env: dict[str, Any],
) -> None:
    """原 Agent 没有并发名额、也没有别的 Agent：不伪造成功，保留意图等待轮询。"""
    factory = recovery_env["factory"]
    await recovery_env["add_agents"]([("agent_a", ["code_analysis"], 1)])

    info = await _seed_task(factory, [_plan("s1")], agent_id="agent_a")
    task_id, run1_id = info["task_id"], info["run_id"]

    await _accept_receipt(
        factory,
        result_id="rid_no_slot",
        run_id=run1_id,
        task_id=task_id,
        status="failed",
        message_type="agent.failed",
        payload=_timeout_payload(run1_id, "rid_no_slot"),
    )
    await reconcile_pending_receipts(factory)
    # 模拟名额被其它 run 占满（原 run 收尾已归还自己的名额，这里占上的是别的 run）
    async with factory() as session:
        await session.execute(
            update(Agent).where(Agent.id == "agent_a").values(active_runs=1)
        )
        await session.commit()
    await recovery_env["registry"].load_from_db()
    await _recover_and_drain(recovery_env, result_id_already=True)

    snap = await _snapshot(factory, task_id)
    assert len(snap["runs"]) == 1  # 没有创建新 run
    assert snap["intents"][0].status == "pending"
    assert snap["intents"][0].agent_id is None
    assert snap["subtasks"][0].status == "pending"
    assert snap["task"] is not None and snap["task"].status == TaskStatus.RUNNING.value
    # 回执不能提前标成已处理
    assert snap["receipts"][0].reconciled_at is None
    assert snap["task"].retry_count == 1  # 预算只扣一次
    assert recovery_env["holder"]["adapter"].calls == []

    # 名额释放后下一次恢复轮询能继续启动
    async with factory() as session:
        await session.execute(
            update(Agent).where(Agent.id == "agent_a").values(active_runs=0)
        )
        await session.commit()
    await recovery_env["registry"].load_from_db()
    recovery_env["holder"]["adapter"] = FakeAdapter(
        results=[AgentResult(status=AgentRunStatus.COMPLETED, output=GOOD_OUTPUT, exit_code=0)]
    )
    await _expire_task(factory, task_id)
    await _recover_and_drain(recovery_env, result_id_already=True)

    snap = await _snapshot(factory, task_id)
    assert snap["task"].status == TaskStatus.SUCCEEDED.value  # type: ignore[union-attr]
    assert [run.attempt for run in snap["runs"]] == [1, 2]
    assert snap["intents"][0].status == "done"
    assert snap["task"].retry_count == 1  # type: ignore[union-attr]
    assert snap["receipts"][0].reconciled_at is not None


async def test_artifacts_force_same_agent_and_never_switch(
    recovery_env: dict[str, Any],
) -> None:
    """有 artifacts：必须沿用原 Agent（即使别的 Agent 有空也不换）。"""
    factory = recovery_env["factory"]
    await recovery_env["add_agents"](
        [("agent_a", ["code_analysis"], 1), ("agent_b", ["code_analysis"], 1)]
    )
    info = await _seed_task(factory, [_plan("s1")], agent_id="agent_a")
    task_id, run1_id = info["task_id"], info["run_id"]

    await _accept_receipt(
        factory,
        result_id="rid_artifacts",
        run_id=run1_id,
        task_id=task_id,
        status="failed",
        message_type="agent.failed",
        payload={
            **_timeout_payload(run1_id, "rid_artifacts"),
            "artifacts": ["/tmp/changed.py"],
        },
    )
    await reconcile_pending_receipts(factory)
    # 原 Agent 名额被占：有 artifacts 不允许换人 → 必须保持 pending（不偷偷用 agent_b）
    async with factory() as session:
        await session.execute(
            update(Agent).where(Agent.id == "agent_a").values(active_runs=1)
        )
        await session.commit()
    await recovery_env["registry"].load_from_db()
    await _recover_and_drain(recovery_env, result_id_already=True)

    snap = await _snapshot(factory, task_id)
    assert snap["intents"][0].switchable is False
    assert snap["intents"][0].status == "pending"
    assert len(snap["runs"]) == 1  # 没有偷偷换 agent_b
    assert recovery_env["holder"]["adapter"].calls == []

    # 原 Agent 有名额后：同 Agent 重试
    async with factory() as session:
        await session.execute(
            update(Agent).where(Agent.id == "agent_a").values(active_runs=0)
        )
        await session.commit()
    await recovery_env["registry"].load_from_db()
    recovery_env["holder"]["adapter"] = FakeAdapter(
        results=[AgentResult(status=AgentRunStatus.COMPLETED, output=GOOD_OUTPUT, exit_code=0)]
    )
    await _expire_task(factory, task_id)
    await _recover_and_drain(recovery_env, result_id_already=True)

    snap = await _snapshot(factory, task_id)
    assert snap["runs"][1].agent_id == "agent_a"
    assert snap["intents"][0].switched is False
    assert [call.agent_id for call in recovery_env["holder"]["adapter"].calls] == [
        "agent_a"
    ]


async def test_adapter_build_failure_releases_slot_and_keeps_intent(
    recovery_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """适配器构造失败：必须释放已抢到的名额，保留意图（不伪造重试成功）。"""
    factory = recovery_env["factory"]
    await recovery_env["add_agents"]([("agent_a", ["code_analysis"], 1)])

    def _broken_adapter(record: Any) -> Any:
        raise RuntimeError("适配器配置错误")

    monkeypatch.setattr("agent.services.dispatcher.build_adapter", _broken_adapter)
    info = await _seed_task(factory, [_plan("s1")], agent_id="agent_a")
    task_id, run1_id = info["task_id"], info["run_id"]

    await _accept_receipt(
        factory,
        result_id="rid_adapter_fail",
        run_id=run1_id,
        task_id=task_id,
        status="failed",
        message_type="agent.failed",
        payload=_timeout_payload(run1_id, "rid_adapter_fail"),
    )
    await _recover_and_drain(recovery_env)

    snap = await _snapshot(factory, task_id)
    assert snap["intents"][0].status == "pending"
    assert len(snap["runs"]) == 1
    assert snap["agents"]["agent_a"].active_runs == 0, "构造失败必须释放名额"
    assert snap["receipts"][0].reconciled_at is None

    # 适配器恢复可用后，下一次恢复轮询能正常启动
    monkeypatch.setattr(
        "agent.services.dispatcher.build_adapter",
        lambda record: recovery_env["holder"]["adapter"],
    )
    recovery_env["holder"]["adapter"] = FakeAdapter(
        results=[AgentResult(status=AgentRunStatus.COMPLETED, output=GOOD_OUTPUT, exit_code=0)]
    )
    await _expire_task(factory, task_id)
    await _recover_and_drain(recovery_env, result_id_already=True)

    snap = await _snapshot(factory, task_id)
    assert snap["task"].status == TaskStatus.SUCCEEDED.value  # type: ignore[union-attr]
    assert [run.attempt for run in snap["runs"]] == [1, 2]


async def test_adapter_build_failure_on_reroute_falls_back_to_original_agent(
    recovery_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """换人（agent_b）构造适配器失败 → 释放名额并回退原 Agent（与实时链路一致）。"""
    factory = recovery_env["factory"]
    await recovery_env["add_agents"](
        [("agent_a", ["code_analysis"], 1), ("agent_b", ["code_analysis"], 1)]
    )
    adapter = FakeAdapter(
        results=[AgentResult(status=AgentRunStatus.COMPLETED, output=GOOD_OUTPUT, exit_code=0)]
    )
    recovery_env["holder"]["adapter"] = adapter

    def _adapter_for(record: Any) -> Any:
        if record.id == "agent_b":
            raise RuntimeError("agent_b 适配器不可用")
        return adapter

    monkeypatch.setattr("agent.services.dispatcher.build_adapter", _adapter_for)
    info = await _seed_task(factory, [_plan("s1")], agent_id="agent_a")
    task_id, run1_id = info["task_id"], info["run_id"]

    await _accept_receipt(
        factory,
        result_id="rid_reroute_fail",
        run_id=run1_id,
        task_id=task_id,
        status="failed",
        message_type="agent.failed",
        payload=_timeout_payload(run1_id, "rid_reroute_fail"),
    )
    await _recover_and_drain(recovery_env)

    snap = await _snapshot(factory, task_id)
    assert snap["task"].status == TaskStatus.SUCCEEDED.value  # type: ignore[union-attr]
    assert snap["runs"][1].agent_id == "agent_a"
    assert snap["intents"][0].switched is False
    assert snap["agents"]["agent_b"].active_runs == 0, "失败的 agent_b 名额必须归还"
    assert snap["agents"]["agent_a"].active_runs == 0
    assert [call.agent_id for call in adapter.calls] == ["agent_a"]


# ---------------------------------------------------------------- D 崩溃与幂等


async def test_intent_persisted_then_crash_can_resume(
    recovery_env: dict[str, Any],
) -> None:
    """创建重试意图后立刻崩溃：重放恢复 + 新轮询器能继续执行，预算不重复扣。"""
    factory = recovery_env["factory"]
    await recovery_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    recovery_env["holder"]["adapter"] = FakeAdapter(
        results=[AgentResult(status=AgentRunStatus.COMPLETED, output=GOOD_OUTPUT, exit_code=0)]
    )
    info = await _seed_task(factory, [_plan("s1")])
    task_id, run1_id = info["task_id"], info["run_id"]

    await _accept_receipt(
        factory,
        result_id="rid_crash_after_decision",
        run_id=run1_id,
        task_id=task_id,
        status="failed",
        message_type="agent.failed",
        payload=_timeout_payload(run1_id, "rid_crash_after_decision"),
    )
    # 第一次恢复：只落意图（尚未调度），随后「进程崩溃」
    assert await reconcile_pending_receipts(factory) == 1
    snap = await _snapshot(factory, task_id)
    assert len(snap["intents"]) == 1 and snap["intents"][0].status == "pending"
    assert snap["task"].retry_count == 1  # type: ignore[union-attr]
    assert len(snap["runs"]) == 1
    assert snap["receipts"][0].reconciled_at is None

    # 重复恢复（模拟重启后的对账轮）：不得重复建意图 / 重复扣预算
    assert await reconcile_pending_receipts(factory) == 1
    snap = await _snapshot(factory, task_id)
    assert len(snap["intents"]) == 1
    assert snap["task"].retry_count == 1  # type: ignore[union-attr]
    assert len(snap["runs"]) == 1

    # 重启后的新轮询器（新实例，无任何内存状态）继续恢复
    await _recover_and_drain(recovery_env, result_id_already=True)
    snap = await _snapshot(factory, task_id)
    assert snap["task"].status == TaskStatus.SUCCEEDED.value  # type: ignore[union-attr]
    assert [run.attempt for run in snap["runs"]] == [1, 2]
    assert snap["intents"][0].status == "done"
    assert snap["task"].retry_count == 1  # type: ignore[union-attr]
    assert len(recovery_env["holder"]["adapter"].calls) == 1


async def test_crash_after_new_run_created_before_dispatch_resumes_without_duplicate(
    recovery_env: dict[str, Any],
) -> None:
    """新 run 已创建但 Agent 尚未下发时崩溃：重启后继续恢复，且旧 run 不被重复派发。"""
    factory = recovery_env["factory"]
    await recovery_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    info = await _seed_task(factory, [_plan("s1")], agent_id="agent_a")
    task_id, subtask_id, run1_id = (
        info["task_id"],
        info["subtask_id"],
        info["run_id"],
    )

    await _accept_receipt(
        factory,
        result_id="rid_crash_after_run",
        run_id=run1_id,
        task_id=task_id,
        status="failed",
        message_type="agent.failed",
        payload=_timeout_payload(run1_id, "rid_crash_after_run"),
    )
    await reconcile_pending_receipts(factory)

    # 模拟「新 run 已创建 + 意图已 launched，但还没下发 Agent 就崩溃」
    async with factory() as session:
        service = TaskService(session)
        run2 = await service.start_run(subtask_id, "agent_a", 2)
        assert run2 is not None
        run2_id = run2.id
    intent_id = (await _snapshot(factory, task_id))["intents"][0].id
    store = RetryIntentService(factory)
    assert await store.mark_launched(
        intent_id,
        new_run_id=run2_id,
        agent_id="agent_a",
        served_capability="code_analysis",
        switched=False,
        attempt=2,
    )
    snap = await _snapshot(factory, task_id)
    assert [run.status for run in snap["runs"]] == ["timeout", "running"]
    assert snap["intents"][0].status == "launched"

    # 云端重启：新轮询器接管；未下发的 run2 被收尾成 failed，意图回到 pending 重派
    recovery_env["holder"]["adapter"] = FakeAdapter(
        results=[AgentResult(status=AgentRunStatus.COMPLETED, output=GOOD_OUTPUT, exit_code=0)]
    )
    await _expire_task(factory, task_id)
    await _recover_and_drain(recovery_env, result_id_already=True)

    snap = await _snapshot(factory, task_id)
    task = snap["task"]
    assert task is not None and task.status == TaskStatus.SUCCEEDED.value
    assert [run.attempt for run in snap["runs"]] == [1, 2, 3]
    assert snap["runs"][1].id == run2_id and snap["runs"][1].status == "failed"
    assert "重新入队" in (snap["runs"][1].error or "")
    assert snap["runs"][2].status == "completed"
    # 只有真正派发的 run3 进入了适配器；run2 从未下发（无重复执行）
    adapter = recovery_env["holder"]["adapter"]
    assert [call.run_id for call in adapter.calls] == [snap["runs"][2].id]
    assert snap["intents"][0].status == "done"
    assert snap["task"].retry_count == 1  # type: ignore[union-attr]
    assert snap["receipts"][0].reconciled_at is not None


async def test_crash_after_dispatch_restart_relaunches_once(
    recovery_env: dict[str, Any],
) -> None:
    """Agent 已下发后云端重启：未完成的 run 被收尾、意图重派一次，不并发双跑。"""
    factory = recovery_env["factory"]
    await recovery_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    info = await _seed_task(factory, [_plan("s1")], agent_id="agent_a")
    task_id, subtask_id, run1_id = (
        info["task_id"],
        info["subtask_id"],
        info["run_id"],
    )

    await _accept_receipt(
        factory,
        result_id="rid_crash_after_dispatch",
        run_id=run1_id,
        task_id=task_id,
        status="failed",
        message_type="agent.failed",
        payload=_timeout_payload(run1_id, "rid_crash_after_dispatch"),
    )
    await reconcile_pending_receipts(factory)

    async with factory() as session:
        service = TaskService(session)
        run2 = await service.start_run(subtask_id, "agent_a", 2)
        assert run2 is not None
        run2.device_id = "mac_1"  # 已下发到远端设备
        await session.commit()
        run2_id = run2.id
    intent_id = (await _snapshot(factory, task_id))["intents"][0].id
    await RetryIntentService(factory).mark_launched(
        intent_id,
        new_run_id=run2_id,
        agent_id="agent_a",
        served_capability="code_analysis",
        switched=False,
        attempt=2,
    )

    recovery_env["holder"]["adapter"] = FakeAdapter(
        results=[AgentResult(status=AgentRunStatus.COMPLETED, output=GOOD_OUTPUT, exit_code=0)]
    )
    await _expire_task(factory, task_id)
    await _recover_and_drain(recovery_env, result_id_already=True)

    snap = await _snapshot(factory, task_id)
    assert snap["task"].status == TaskStatus.SUCCEEDED.value  # type: ignore[union-attr]
    # 只有一次真正的适配器执行（没有新旧两个 Agent 同时跑）
    assert len(recovery_env["holder"]["adapter"].calls) == 1
    assert [run.status for run in snap["runs"]] == ["timeout", "failed", "completed"]
    assert snap["intents"][0].status == "done"
    assert snap["agents"]["agent_a"].active_runs == 0


async def test_repeated_reconcile_is_idempotent_after_success(
    recovery_env: dict[str, Any],
) -> None:
    """重复执行同一回执恢复 / 成功后再次扫描：不重复建 run、不重复派发、不再扣预算。"""
    factory = recovery_env["factory"]
    await recovery_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    recovery_env["holder"]["adapter"] = FakeAdapter(
        results=[AgentResult(status=AgentRunStatus.COMPLETED, output=GOOD_OUTPUT, exit_code=0)]
    )
    info = await _seed_task(factory, [_plan("s1")])
    task_id, run1_id = info["task_id"], info["run_id"]

    await _accept_receipt(
        factory,
        result_id="rid_repeat",
        run_id=run1_id,
        task_id=task_id,
        status="failed",
        message_type="agent.failed",
        payload=_timeout_payload(run1_id, "rid_repeat"),
    )
    await reconcile_pending_receipts(factory)
    # 同一回执再恢复两次（模拟对账轮与 ws 即时恢复重复触发）
    assert await reconcile_receipt("rid_repeat", session_factory=factory) is True
    assert await reconcile_receipt("rid_repeat", session_factory=factory) is True
    snap = await _snapshot(factory, task_id)
    assert len(snap["intents"]) == 1
    assert snap["task"].retry_count == 1  # type: ignore[union-attr]
    assert len(snap["runs"]) == 1

    await _expire_task(factory, task_id)
    await _recover_and_drain(recovery_env, result_id_already=True)
    snap = await _snapshot(factory, task_id)
    assert snap["task"].status == TaskStatus.SUCCEEDED.value  # type: ignore[union-attr]
    assert len(snap["runs"]) == 2

    # 成功之后再次扫描：不再有可处理回执 / 意图 / 任务
    assert await reconcile_pending_receipts(factory) == 0
    recovered = await TaskReconciler(session_factory=factory).run_once()
    assert recovered == []
    await _drain_dispatcher()
    snap = await _snapshot(factory, task_id)
    assert len(snap["runs"]) == 2
    assert snap["task"].retry_count == 1  # type: ignore[union-attr]
    assert len(recovery_env["holder"]["adapter"].calls) == 1


async def test_two_concurrent_recovery_scans_create_one_run(
    recovery_env: dict[str, Any],
) -> None:
    """两个恢复扫描同时处理同一条回执：只建一条意图、一个新 run、一次派发。"""
    factory = recovery_env["factory"]
    await recovery_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    recovery_env["holder"]["adapter"] = FakeAdapter(
        results=[AgentResult(status=AgentRunStatus.COMPLETED, output=GOOD_OUTPUT, exit_code=0)]
    )
    info = await _seed_task(factory, [_plan("s1")])
    task_id, run1_id = info["task_id"], info["run_id"]

    await _accept_receipt(
        factory,
        result_id="rid_concurrent",
        run_id=run1_id,
        task_id=task_id,
        status="failed",
        message_type="agent.failed",
        payload=_timeout_payload(run1_id, "rid_concurrent"),
    )
    results = await asyncio.gather(
        reconcile_pending_receipts(factory),
        reconcile_pending_receipts(factory),
    )
    assert any(results)  # 至少一边完成恢复
    snap = await _snapshot(factory, task_id)
    assert len(snap["intents"]) == 1
    assert snap["task"].retry_count == 1  # type: ignore[union-attr]
    assert len(snap["runs"]) == 1

    # 两个恢复轮询器实例同时扫描：只有一个能抢到任务租约并派发
    await _expire_task(factory, task_id)
    await asyncio.gather(
        TaskReconciler(session_factory=factory).run_once(),
        TaskReconciler(session_factory=factory).run_once(),
    )
    await _drain_dispatcher()

    snap = await _snapshot(factory, task_id)
    assert snap["task"].status == TaskStatus.SUCCEEDED.value  # type: ignore[union-attr]
    assert [run.attempt for run in snap["runs"]] == [1, 2]
    assert len(recovery_env["holder"]["adapter"].calls) == 1
    assert snap["task"].retry_count == 1  # type: ignore[union-attr]
    assert snap["intents"][0].status == "done"


async def test_offline_agent_keeps_retry_recoverable_across_scans(
    recovery_env: dict[str, Any],
) -> None:
    """设备离线 / 无可用 Agent 期间持续恢复扫描：状态可恢复、不重复扣预算，恢复后能跑。"""
    factory = recovery_env["factory"]
    # 先不放任何 Agent（= 执行器离线）
    info = await _seed_task(factory, [_plan("s1")], agent_id="agent_a")
    task_id, run1_id = info["task_id"], info["run_id"]

    await _accept_receipt(
        factory,
        result_id="rid_offline",
        run_id=run1_id,
        task_id=task_id,
        status="failed",
        message_type="agent.failed",
        payload=_timeout_payload(run1_id, "rid_offline"),
    )
    await reconcile_pending_receipts(factory)

    # 连续三轮恢复扫描（设备一直离线）
    for _ in range(3):
        await _expire_task(factory, task_id)
        await _recover_and_drain(recovery_env, result_id_already=True)
        snap = await _snapshot(factory, task_id)
        assert len(snap["intents"]) == 1
        assert snap["intents"][0].status == "pending"
        assert len(snap["runs"]) == 1
        assert snap["task"].retry_count == 1  # type: ignore[union-attr]
        assert snap["receipts"][0].reconciled_at is None
        assert snap["task"] is not None and snap["task"].status == TaskStatus.RUNNING.value
        assert snap["subtasks"][0].status == "pending"

    # 设备重新上线
    await recovery_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    recovery_env["holder"]["adapter"] = FakeAdapter(
        results=[AgentResult(status=AgentRunStatus.COMPLETED, output=GOOD_OUTPUT, exit_code=0)]
    )
    await _expire_task(factory, task_id)
    await _recover_and_drain(recovery_env, result_id_already=True)

    snap = await _snapshot(factory, task_id)
    assert snap["task"].status == TaskStatus.SUCCEEDED.value  # type: ignore[union-attr]
    assert [run.attempt for run in snap["runs"]] == [1, 2]
    assert snap["task"].retry_count == 1  # type: ignore[union-attr]
    assert snap["receipts"][0].reconciled_at is not None


async def test_retry_backoff_comes_from_settings_and_is_persisted(
    recovery_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """退避来自现有 settings 配置并持久化到意图（重启不丢），启动前要等过退避窗口。"""
    from agent.config.settings import get_settings

    monkeypatch.setenv("RETRY_BACKOFF_BASE_SECONDS", "0.4")
    monkeypatch.setenv("RETRY_BACKOFF_MAX_SECONDS", "0.4")
    get_settings.cache_clear()
    factory = recovery_env["factory"]
    await recovery_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    recovery_env["holder"]["adapter"] = FakeAdapter(
        results=[AgentResult(status=AgentRunStatus.COMPLETED, output=GOOD_OUTPUT, exit_code=0)]
    )
    info = await _seed_task(factory, [_plan("s1")])
    task_id, run1_id = info["task_id"], info["run_id"]

    await _accept_receipt(
        factory,
        result_id="rid_backoff",
        run_id=run1_id,
        task_id=task_id,
        status="failed",
        message_type="agent.failed",
        payload=_timeout_payload(run1_id, "rid_backoff"),
    )
    await reconcile_pending_receipts(factory)
    snap = await _snapshot(factory, task_id)
    intent = snap["intents"][0]
    assert intent.backoff_seconds == pytest.approx(0.4)
    assert intent.not_before is not None

    started = time.monotonic()
    await _recover_and_drain(recovery_env, result_id_already=True)
    elapsed = time.monotonic() - started

    snap = await _snapshot(factory, task_id)
    assert snap["task"].status == TaskStatus.SUCCEEDED.value  # type: ignore[union-attr]
    assert elapsed >= 0.35, "调度必须等过退避窗口才启动新 Agent"
    retry_logs = [
        log for log in snap["logs"] if log.kind == "agent_run" and "恢复重试" in log.message
    ]
    assert retry_logs and "退避 0.4s" in retry_logs[0].message


async def test_pending_retry_intent_is_aborted_when_task_cancelled(
    recovery_env: dict[str, Any],
) -> None:
    """待启动的重试意图遇到用户取消：作废意图、不再启动 Agent、回执写明原因。"""
    factory = recovery_env["factory"]
    await recovery_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    info = await _seed_task(factory, [_plan("s1")], agent_id="agent_a")
    task_id, run1_id = info["task_id"], info["run_id"]

    await _accept_receipt(
        factory,
        result_id="rid_cancel_pending",
        run_id=run1_id,
        task_id=task_id,
        status="failed",
        message_type="agent.failed",
        payload=_timeout_payload(run1_id, "rid_cancel_pending"),
    )
    await reconcile_pending_receipts(factory)
    snap = await _snapshot(factory, task_id)
    assert snap["intents"][0].status == "pending"

    message = await dispatcher_module.dispatcher.cancel_task(task_id)
    assert message == "已取消"
    snap = await _snapshot(factory, task_id)
    assert snap["task"].status == TaskStatus.CANCELLED.value  # type: ignore[union-attr]
    assert snap["intents"][0].status == "aborted"
    assert "取消" in (snap["intents"][0].error or "")
    assert snap["receipts"][0].reconciled_at is not None
    assert "取消" in (snap["receipts"][0].reconcile_error or "")
    assert len(snap["runs"]) == 1

    # 取消后再跑恢复轮询：绝不会重启 Agent
    await _expire_task(factory, task_id)
    assert await TaskReconciler(session_factory=factory).run_once() == []
    await _drain_dispatcher()
    assert recovery_env["holder"]["adapter"].calls == []
    assert len((await _snapshot(factory, task_id))["runs"]) == 1


async def test_reconciler_reaps_intent_when_task_already_terminal(
    recovery_env: dict[str, Any],
) -> None:
    """任务被其他路径置成终态（未走 cancel_task）：对账轮清理遗留意图并同步回执。"""
    factory = recovery_env["factory"]
    await recovery_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    info = await _seed_task(factory, [_plan("s1")], agent_id="agent_a")
    task_id, run1_id = info["task_id"], info["run_id"]

    await _accept_receipt(
        factory,
        result_id="rid_reap",
        run_id=run1_id,
        task_id=task_id,
        status="failed",
        message_type="agent.failed",
        payload=_timeout_payload(run1_id, "rid_reap"),
    )
    await reconcile_pending_receipts(factory)
    async with factory() as session:
        await session.execute(
            update(Task).where(Task.id == task_id).values(status=TaskStatus.FAILED.value)
        )
        await session.commit()

    recovered = await TaskReconciler(session_factory=factory).run_once()
    assert recovered == []
    snap = await _snapshot(factory, task_id)
    assert snap["intents"][0].status == "aborted"
    assert "终态" in (snap["intents"][0].error or "")
    assert snap["receipts"][0].reconciled_at is not None
    assert len(snap["runs"]) == 1
    assert recovery_env["holder"]["adapter"].calls == []



# ---------------------------------------------------------------- Phase 3 审查补充：退避隔离与存储故障

async def test_retry_intent_wait_uses_earliest_deadline() -> None:
    """不同子任务的退避互相独立；等待时间取最早到期项，而不是最晚到期项。"""
    now = utcnow()
    waits = dispatcher_module.TaskDispatcher._retry_intent_wait_seconds(
        [
            {"not_before": now + timedelta(seconds=1)},
            {"not_before": now + timedelta(seconds=10)},
        ]
    )
    assert 0.0 < waits <= 1.1


async def test_pending_retry_intent_query_failure_is_not_treated_as_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """数据库查询失败必须显式中止本轮调度，不能伪装成「没有待处理意图」。"""

    class BrokenRetryIntentStore:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        async def pending_for_task(self, _task_id: str) -> list[dict[str, Any]]:
            raise RuntimeError("simulated database outage")

    monkeypatch.setattr(
        dispatcher_module, "RetryIntentService", BrokenRetryIntentStore
    )
    with pytest.raises(dispatcher_module.RetryIntentStoreUnavailable):
        await dispatcher_module.TaskDispatcher()._pending_intents_for_task("task-db-down")


async def test_future_retry_backoff_does_not_block_independent_ready_subtask(
    recovery_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """s1 的重试需等待 0.4 秒时，独立 ready 的 s2 应立即启动，不被 s1 阻塞。"""
    from agent.config.settings import get_settings

    monkeypatch.setenv("RETRY_BACKOFF_BASE_SECONDS", "0.4")
    monkeypatch.setenv("RETRY_BACKOFF_MAX_SECONDS", "0.4")
    get_settings.cache_clear()

    factory = recovery_env["factory"]
    await recovery_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    recovery_env["holder"]["adapter"] = FakeAdapter(
        results=[
            AgentResult(status=AgentRunStatus.COMPLETED, output=GOOD_OUTPUT, exit_code=0),
            AgentResult(status=AgentRunStatus.COMPLETED, output=GOOD_OUTPUT, exit_code=0),
        ]
    )
    info = await _seed_task(factory, [_plan("s1"), _plan("s2")])
    task_id, first_subtask_id, first_run_id = (
        info["task_id"],
        info["subtask_id"],
        info["run_id"],
    )
    second_subtask_id = info["subtask_ids"][1]

    await _accept_receipt(
        factory,
        result_id="rid_backoff_independent",
        run_id=first_run_id,
        task_id=task_id,
        status="failed",
        message_type="agent.failed",
        payload=_timeout_payload(first_run_id, "rid_backoff_independent"),
    )
    await reconcile_pending_receipts(factory)
    before = await _snapshot(factory, task_id)
    not_before = before["intents"][0].not_before
    assert not_before is not None

    await _recover_and_drain(recovery_env, result_id_already=True)

    after = await _snapshot(factory, task_id)
    second_runs = [
        run for run in after["runs"] if run.subtask_id == second_subtask_id
    ]
    assert second_runs, "独立 ready 子任务应在重试退避期间启动"
    assert second_runs[0].started_at is not None
    assert second_runs[0].started_at <= not_before, (
        "独立子任务的 AgentRun 应早于第一个恢复重试的 not_before"
    )
    assert any(
        run.subtask_id == first_subtask_id and run.attempt == 2
        for run in after["runs"]
    ), "退避到期后，原子任务的恢复重试仍应正常启动"
