"""F9 独立验收：RetryIntent 并发所有权与作废粒度（SQLite）。

验收点（对应任务书 F9 第 1–12 项；第 3 项的**真实 PostgreSQL 行锁**证据见
`tests/integration_tests/test_phase3_pg_retry_lock.py`）：
    1/2. 同 result_id 重复 decide 只有一条意图、只扣一次预算；
    3. 同子任务不同 result_id 并发 decide 不得留下多条活动意图；
    4. 已有 pending 意图时不得被不相关的新意图覆盖；
    5/6. launched 意图只有 new_run_id == source_run_id 才允许顺接，且只关闭父意图；
    7. 旧调度帧 abort(intent-A) 时 intent-B 保持原状态；
    8. 多条活动意图存在时拒绝继续决策，不擅自清理；
    9/10/11. 冲突不扣预算、Receipt 保持可恢复、Subtask 不被错误标成终态；
    12. 重复 Reconciler 不得重复扣预算或创建重复 Run。

SQLite 只用于状态级验证；SQLite 没有行锁，不能用它宣称并发语义已证。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agent.agents.registry import AgentRegistry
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
from agent.schemas.enums import (
    AgentStatus,
    SubtaskStatus,
    TaskStatus,
)
from agent.services import dispatcher as dispatcher_module
from agent.services.dispatcher import _active_runs
from agent.services.result_receipts import (
    ResultReceiptService,
    reconcile_pending_receipts,
)
from agent.services.retry_intents import RetryIntentService
from agent.services.task_reconciler import TaskReconciler
from tests.fakes.fake_adapter import FakeAdapter

pytestmark = pytest.mark.anyio

GOOD_OUTPUT = "已完成子任务分析：检查通过，关键结论与改动说明如下，无阻塞问题。"


@pytest.fixture
async def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[dict[str, Any]]:
    """独立 SQLite（WAL）+ 独立注册表 + 可注入 FakeAdapter。"""
    monkeypatch.setenv("ORCHESTRATOR_MODE", "agents")
    monkeypatch.setenv("RETRY_BACKOFF_BASE_SECONDS", "0")
    monkeypatch.setenv("RETRY_BACKOFF_MAX_SECONDS", "0")
    from agent.config.settings import get_settings

    get_settings.cache_clear()

    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'f9.db'}",
        connect_args={"timeout": 30},
    )
    async with engine.begin() as conn:
        await conn.exec_driver_sql("PRAGMA journal_mode=WAL")
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    registry = AgentRegistry(session_factory=factory)
    adapter = FakeAdapter()

    monkeypatch.setattr("agent.services.dispatcher.get_session_factory", lambda: factory)
    monkeypatch.setattr("agent.services.result_service.get_session_factory", lambda: factory)
    monkeypatch.setattr("agent.services.monitor.get_session_factory", lambda: factory)
    monkeypatch.setattr(
        "agent.services.result_receipts.result_receipt_service._session_factory", factory
    )
    monkeypatch.setattr("agent.services.dispatcher.agent_registry", registry)
    monkeypatch.setattr(
        "agent.services.dispatcher.build_adapter", lambda record: adapter
    )

    def _no_real_llm(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("测试禁用真实模型调用")

    from agent.workflow import aggregator as aggregator_module
    from agent.workflow import report as report_module

    monkeypatch.setattr(aggregator_module, "build_llm", _no_real_llm)
    monkeypatch.setattr(report_module, "build_llm", _no_real_llm)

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
        await registry.load_from_db()

    yield {"engine": engine, "factory": factory, "adapter": adapter, "add_agent": add_agent}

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


async def _seed_subtask(
    factory: async_sessionmaker[AsyncSession],
    *,
    attempts: int = 1,
    retry_count: int = 0,
    task_status: str = TaskStatus.RUNNING.value,
    subtask_status: str = SubtaskStatus.RUNNING.value,
    agent_id: str = "agent_a",
) -> dict[str, Any]:
    """直接种一条 running 任务 + running 子任务 + N 个 open/失败 run。"""
    task_id = "task_f9"
    subtask_id = "sub_f9"
    async with factory() as session:
        session.add(
            Task(
                id=task_id,
                conversation_id="conv_f9",
                user_id="owner",
                user_input="检查项目并给出结论",
                title="f9",
                orchestrator_mode="agents",
                status=task_status,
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
                status=subtask_status,
                assigned_agent_id=agent_id,
                started_at=utcnow(),
            )
        )
        run_ids: list[str] = []
        for attempt in range(1, attempts + 1):
            run_id = f"run_f9_{attempt}"
            run_ids.append(run_id)
            session.add(
                AgentRun(
                    id=run_id,
                    task_id=task_id,
                    subtask_id=subtask_id,
                    agent_id=agent_id,
                    attempt=attempt,
                    status="running",
                    meta={},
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


def _timeout_payload(run_id: str, result_id: str) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "result_id": result_id,
        "error": "运行超时（超过 60 秒）",
        "exit_code": None,
        "output": "",
        "meta": {"stopped": True, "status": "timeout"},
    }


async def _accept_timeout_receipt(
    factory: async_sessionmaker[AsyncSession],
    *,
    result_id: str,
    run_id: str,
    task_id: str,
) -> None:
    decision = await ResultReceiptService(factory).accept_terminal_result(
        result_id=result_id,
        run_id=run_id,
        task_id=task_id,
        subtask_id=None,
        agent_id=None,
        device_id="mac_1",
        status="failed",
        message_type="agent.failed",
        payload=_timeout_payload(run_id, result_id),
    )
    assert decision.accepted, decision.reason


async def _intents(factory: async_sessionmaker[AsyncSession]) -> list[AgentRetryIntent]:
    async with factory() as session:
        return list(
            (
                await session.scalars(
                    select(AgentRetryIntent).order_by(AgentRetryIntent.created_at, AgentRetryIntent.id)
                )
            ).all()
        )


async def _task_retry_count(factory: async_sessionmaker[AsyncSession], task_id: str) -> int:
    async with factory() as session:
        task = await session.get(Task, task_id)
    assert task is not None
    return int(task.retry_count or 0)


async def _decide_kwargs(
    factory: async_sessionmaker[AsyncSession], info: dict[str, Any]
) -> dict[str, Any]:
    return {
        "task_id": info["task_id"],
        "subtask_id": info["subtask_id"],
        "source_run_id": info["source_run_id"],
        "previous_agent_id": "agent_a",
        "attempt": 2,
        "reason": "超时",
        "switchable": True,
        "backoff_seconds": 0.0,
        "max_retries": 2,
    }


async def _drain(timeout: float) -> None:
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


# ---------------------------------------------------------------- 1/2. 幂等


async def test_f9_repeated_decide_same_result_id_single_intent_single_budget(
    env: dict[str, Any],
) -> None:
    factory = env["factory"]
    info = await _seed_subtask(factory, attempts=1)
    kwargs = await _decide_kwargs(factory, info)
    service = RetryIntentService(factory)

    first_id, first_note = await service.decide(result_id="rid_same", **kwargs)
    second_id, second_note = await service.decide(result_id="rid_same", **kwargs)

    assert first_id is not None and first_note == "created"
    assert second_id == first_id
    assert "幂等" in second_note
    intents = await _intents(factory)
    assert len(intents) == 1
    assert await _task_retry_count(factory, info["task_id"]) == 1


async def test_f9_concurrent_decide_same_result_id_single_intent(env: dict[str, Any]) -> None:
    factory = env["factory"]
    info = await _seed_subtask(factory, attempts=1)
    kwargs = await _decide_kwargs(factory, info)

    results = await asyncio.gather(
        *[RetryIntentService(factory).decide(result_id="rid_conc_same", **kwargs) for _ in range(3)]
    )
    ids = {intent_id for intent_id, _ in results if intent_id is not None}
    assert len(ids) == 1, f"并发同 result_id 只应有一条意图：{results}"
    intents = await _intents(factory)
    assert len(intents) == 1
    assert await _task_retry_count(factory, info["task_id"]) == 1


async def test_f9_concurrent_decide_different_result_ids_single_active_intent_on_sqlite(
    env: dict[str, Any],
) -> None:
    """F9 第 3 项（SQLite 侧状态级）：同子任务不同 result_id 并发 decide。

    真实行锁证据见 PostgreSQL 专项；这里验证默认 SQLite 部署下是否也只会留下
    一条活动意图（实现注释声称 SQLite 由写事务串行化保证，本用例直接检验它）。
    """
    factory = env["factory"]
    info = await _seed_subtask(factory, attempts=2)
    kwargs = await _decide_kwargs(factory, info)

    results = await asyncio.gather(
        RetryIntentService(factory).decide(result_id="rid_conc_x", **kwargs),
        RetryIntentService(factory).decide(result_id="rid_conc_y", **kwargs),
    )
    created = [intent_id for intent_id, note in results if note == "created"]
    intents = await _intents(factory)
    active = [intent for intent in intents if intent.status in ("pending", "launched")]

    assert len(active) == 1, f"并发决策留下了多条活动意图：{[i.id for i in intents]} / {results}"
    assert len(created) == 1
    assert await _task_retry_count(factory, info["task_id"]) == 1


# ---------------------------------------------------------------- 3/4/8. 活动意图冲突


async def test_f9_pending_intent_blocks_unrelated_new_intent(env: dict[str, Any]) -> None:
    factory = env["factory"]
    info = await _seed_subtask(factory, attempts=2)
    kwargs = await _decide_kwargs(factory, info)
    service = RetryIntentService(factory)
    first_id, _ = await service.decide(result_id="rid_pending_owner", **kwargs)
    assert first_id is not None

    second_id, note = await service.decide(result_id="rid_intruder", **kwargs)

    assert second_id is None
    assert "子任务已有其他活动重试意图" in note
    assert first_id in note
    intents = await _intents(factory)
    assert [intent.id for intent in intents] == [first_id]
    assert intents[0].status == "pending"
    assert intents[0].error is None
    assert await _task_retry_count(factory, info["task_id"]) == 1


async def test_f9_multiple_active_intents_refuse_decision_and_keep_all_rows(
    env: dict[str, Any],
) -> None:
    factory = env["factory"]
    info = await _seed_subtask(factory, attempts=1)
    now = utcnow()
    async with factory() as session:
        session.add_all(
            [
                AgentRetryIntent(
                    id="rtry_a",
                    task_id=info["task_id"],
                    subtask_id=info["subtask_id"],
                    result_id="rid_a",
                    source_run_id=info["source_run_id"],
                    previous_agent_id="agent_a",
                    attempt=2,
                    reason="超时",
                    switchable=True,
                    backoff_seconds=0.0,
                    not_before=now,
                    budget_remaining=1,
                    status="pending",
                    created_at=now,
                    updated_at=now,
                ),
                AgentRetryIntent(
                    id="rtry_b",
                    task_id=info["task_id"],
                    subtask_id=info["subtask_id"],
                    result_id="rid_b",
                    source_run_id=info["source_run_id"],
                    previous_agent_id="agent_a",
                    attempt=2,
                    reason="超时",
                    switchable=True,
                    backoff_seconds=0.0,
                    not_before=now,
                    budget_remaining=1,
                    status="launched",
                    new_run_id="run_other",
                    created_at=now,
                    updated_at=now,
                ),
            ]
        )
        await session.commit()

    intent_id, note = await RetryIntentService(factory).decide(
        result_id="rid_new", **(await _decide_kwargs(factory, info))
    )
    assert intent_id is None
    assert "子任务已有其他活动重试意图" in note
    intents = {intent.id: intent for intent in await _intents(factory)}
    assert set(intents) == {"rtry_a", "rtry_b"}
    assert intents["rtry_a"].status == "pending"
    assert intents["rtry_b"].status == "launched"
    assert await _task_retry_count(factory, info["task_id"]) == 0  # 冲突不扣预算


# ---------------------------------------------------------------- 5/6. 顺接


async def test_f9_launched_intent_advances_only_when_run_matches(env: dict[str, Any]) -> None:
    factory = env["factory"]
    info = await _seed_subtask(factory, attempts=2)
    now = utcnow()
    async with factory() as session:
        session.add(
            AgentRetryIntent(
                id="rtry_parent",
                task_id=info["task_id"],
                subtask_id=info["subtask_id"],
                result_id="rid_parent",
                source_run_id=info["run_ids"][0],
                previous_agent_id="agent_a",
                attempt=2,
                reason="超时",
                switchable=True,
                backoff_seconds=0.0,
                not_before=now,
                budget_remaining=1,
                status="launched",
                new_run_id=info["run_ids"][1],
                created_at=now,
                updated_at=now,
            )
        )
        await session.commit()

    # 不匹配的 source_run 拒绝，父意图保持 launched
    service = RetryIntentService(factory)
    mismatch_id, mismatch_note = await service.decide(
        result_id="rid_wrong_source",
        **{
            **(await _decide_kwargs(factory, info)),
            "source_run_id": "run_unrelated",
        },
    )
    assert mismatch_id is None
    assert "子任务已有其他活动重试意图" in mismatch_note
    intents = {intent.id: intent for intent in await _intents(factory)}
    assert intents["rtry_parent"].status == "launched"
    assert intents["rtry_parent"].new_run_id == info["run_ids"][1]

    # 匹配的 source_run（= 父意图创建的新 run）允许顺接，并且只关闭父意图
    async with factory() as session:
        session.add(
            AgentRetryIntent(
                id="rtry_unrelated",
                task_id=info["task_id"],
                subtask_id="other_subtask",
                result_id="rid_other",
                source_run_id="run_x",
                previous_agent_id="agent_a",
                attempt=2,
                reason="超时",
                switchable=True,
                backoff_seconds=0.0,
                not_before=now,
                budget_remaining=1,
                status="pending",
                created_at=now,
                updated_at=now,
            )
        )
        await session.commit()

    child_id, child_note = await service.decide(
        result_id="rid_child", **(await _decide_kwargs(factory, info))
    )
    assert child_id is not None and child_note == "created"
    intents = {intent.id: intent for intent in await _intents(factory)}
    assert intents["rtry_parent"].status == "done"
    assert intents["rtry_parent"].error
    assert intents["rtry_parent"].finished_at is not None
    assert intents[child_id].status == "pending"
    assert intents[child_id].source_run_id == info["run_ids"][1]
    # 不相关子任务的意图完全不受影响
    assert intents["rtry_unrelated"].status == "pending"
    assert await _task_retry_count(factory, info["task_id"]) == 1


# ---------------------------------------------------------------- 7. abort 粒度


async def test_f9_abort_by_id_does_not_touch_other_active_intent(env: dict[str, Any]) -> None:
    factory = env["factory"]
    info = await _seed_subtask(factory, attempts=2)
    now = utcnow()
    async with factory() as session:
        session.add_all(
            [
                AgentRetryIntent(
                    id="rtry_old",
                    task_id=info["task_id"],
                    subtask_id=info["subtask_id"],
                    result_id="rid_old",
                    source_run_id=info["run_ids"][0],
                    previous_agent_id="agent_a",
                    attempt=2,
                    reason="超时",
                    switchable=True,
                    backoff_seconds=0.0,
                    not_before=now,
                    budget_remaining=1,
                    status="launched",
                    new_run_id=info["run_ids"][1],
                    created_at=now,
                    updated_at=now,
                ),
                AgentRetryIntent(
                    id="rtry_new",
                    task_id=info["task_id"],
                    subtask_id=info["subtask_id"],
                    result_id="rid_new",
                    source_run_id=info["run_ids"][1],
                    previous_agent_id="agent_a",
                    attempt=3,
                    reason="超时",
                    switchable=True,
                    backoff_seconds=0.0,
                    not_before=now,
                    budget_remaining=0,
                    status="pending",
                    created_at=now + timedelta(microseconds=1),
                    updated_at=now,
                ),
            ]
        )
        session.add(
            AgentResultReceipt(
                result_id="rid_old",
                run_id=info["run_ids"][0],
                task_id=info["task_id"],
                subtask_id=info["subtask_id"],
                agent_id="agent_a",
                device_id="mac_1",
                status="failed",
                message_type="agent.failed",
                payload=_timeout_payload(info["run_ids"][0], "rid_old"),
                received_at=now,
                duplicate_count=0,
            )
        )
        await session.commit()

    service = RetryIntentService(factory)
    assert await service.abort("rtry_old", "旧调度帧放弃") is True
    assert await service.abort("rtry_old", "旧调度帧放弃") is False  # 已作废不再生效

    intents = {intent.id: intent for intent in await _intents(factory)}
    assert intents["rtry_old"].status == "aborted"
    assert intents["rtry_old"].error == "旧调度帧放弃"
    assert intents["rtry_new"].status == "pending"
    assert intents["rtry_new"].error is None
    assert intents["rtry_new"].finished_at is None
    async with factory() as session:
        receipt = await session.get(AgentResultReceipt, "rid_old")
    assert receipt is not None
    assert receipt.reconciled_at is not None
    assert receipt.reconcile_error == "旧调度帧放弃"


async def test_f9_dispatcher_abort_retry_intent_only_aborts_target(
    env: dict[str, Any],
) -> None:
    """旧调度帧走 dispatcher._abort_retry_intent 时，只能作废那一条意图。"""
    factory = env["factory"]
    info = await _seed_subtask(factory, attempts=2)
    now = utcnow()
    async with factory() as session:
        for intent_id, result_id, status, new_run in (
            ("rtry_frame_a", "rid_a", "launched", info["run_ids"][1]),
            ("rtry_frame_b", "rid_b", "pending", None),
        ):
            session.add(
                AgentRetryIntent(
                    id=intent_id,
                    task_id=info["task_id"],
                    subtask_id=info["subtask_id"],
                    result_id=result_id,
                    source_run_id=info["run_ids"][0],
                    previous_agent_id="agent_a",
                    attempt=2,
                    reason="超时",
                    switchable=True,
                    backoff_seconds=0.0,
                    not_before=now,
                    budget_remaining=1,
                    status=status,
                    new_run_id=new_run,
                    created_at=now,
                    updated_at=now,
                )
            )
        await session.commit()

    dispatcher = dispatcher_module.TaskDispatcher()
    await dispatcher._abort_retry_intent("rtry_frame_a", "旧调度帧已过期")

    intents = {intent.id: intent for intent in await _intents(factory)}
    assert intents["rtry_frame_a"].status == "aborted"
    assert intents["rtry_frame_b"].status == "pending"


# ---------------------------------------------------------------- 10/11. 冲突保持可恢复


async def test_f9_conflict_keeps_receipt_recoverable_and_subtask_running(
    env: dict[str, Any],
) -> None:
    factory = env["factory"]
    info = await _seed_subtask(factory, attempts=1)
    now = utcnow()
    # 已有另一条活动意图（属于别的 result），并由它占着子任务
    async with factory() as session:
        session.add(
            AgentRetryIntent(
                id="rtry_owner",
                task_id=info["task_id"],
                subtask_id=info["subtask_id"],
                result_id="rid_owner",
                source_run_id=info["run_ids"][0],
                previous_agent_id="agent_a",
                attempt=2,
                reason="超时",
                switchable=True,
                backoff_seconds=0.0,
                not_before=now,
                budget_remaining=1,
                status="pending",
                created_at=now,
                updated_at=now,
            )
        )
        await session.commit()

    await _accept_timeout_receipt(
        factory,
        result_id="rid_conflicting",
        run_id=info["run_ids"][0],
        task_id=info["task_id"],
    )

    # 对账轮：settle_recovered_result → finish_run → _decide_recovered_retry 冲突
    await reconcile_pending_receipts(factory)

    async with factory() as session:
        receipt = await session.get(AgentResultReceipt, "rid_conflicting")
        subtask = await session.get(Subtask, info["subtask_id"])
        run = await session.get(AgentRun, info["run_ids"][0])
    assert receipt is not None
    assert receipt.reconciled_at is None, "冲突后 Receipt 必须保持可恢复（未收尾）"
    assert receipt.reconcile_error and "活动意图冲突" in receipt.reconcile_error
    assert subtask is not None and subtask.status == SubtaskStatus.RUNNING.value
    assert run is not None and run.status == "timeout"  # run 本身按终态写入，不覆盖业务
    intents = {intent.id: intent for intent in await _intents(factory)}
    assert set(intents) == {"rtry_owner"}
    assert intents["rtry_owner"].status == "pending"
    assert await _task_retry_count(factory, info["task_id"]) == 0


# ---------------------------------------------------------------- 12. 重复对账


async def test_f9_repeated_reconcile_no_double_budget_and_no_duplicate_runs(
    env: dict[str, Any],
) -> None:
    factory = env["factory"]
    await env["add_agent"]("agent_a", 2)
    info = await _seed_subtask(factory, attempts=1)
    await _accept_timeout_receipt(
        factory,
        result_id="rid_reconcile",
        run_id=info["source_run_id"],
        task_id=info["task_id"],
    )

    assert await reconcile_pending_receipts(factory) == 1
    # 回执在意图存活期间保持未收尾，重复对账每轮都能识别到它但不重复决策
    assert await reconcile_pending_receipts(factory) == 1
    assert await reconcile_pending_receipts(factory) == 1

    intents = await _intents(factory)
    assert len(intents) == 1
    assert intents[0].status == "pending"
    assert await _task_retry_count(factory, info["task_id"]) == 1
    async with factory() as session:
        receipt = await session.get(AgentResultReceipt, "rid_reconcile")
    assert receipt is not None
    assert receipt.reconciled_at is None

    # 重复 Reconciler 扫描：不得重复扣预算或创建重复 Run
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
    await _drain(timeout=20.0)

    intents = await _intents(factory)
    assert len(intents) == 1
    assert await _task_retry_count(factory, info["task_id"]) == 1
    async with factory() as session:
        runs = list(
            (
                await session.scalars(
                    select(AgentRun).where(AgentRun.subtask_id == info["subtask_id"])
                )
            ).all()
        )
    # 原 run + 恰好一条重试 run（attempt=2）
    assert len(runs) == 2, f"不应创建重复 Run：{[r.id for r in runs]}"
    assert sorted(int(run.attempt) for run in runs) == [1, 2]
