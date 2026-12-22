"""Phase 3 独立验证：退避隔离 / 重试意图存储故障 / 多意图调度。

本文件由验证方独立编写，不依赖提交者新增用例的断言：
    A. 一个子任务的 10 秒退避不能阻塞同任务中已 ready 的独立子任务；
    B. 查询 agent_retry_intents 遇到数据库异常（真实 SQLite 表不可用）时，
       不得把未知降级成空列表、不得 BLOCKED 子任务 / FAILED 任务、不得作废意图，
       数据库恢复且租约过期后 TaskReconciler 能重新接管；
    C. 多个不同 not_before 的意图：到期先启动、未到期不提前、互不阻塞、
       心跳租约正常、不重复创建 AgentRun、不重复扣 retry_count。

全部使用真实 SQLite 文件库（WAL）+ FakeAdapter，不启动真实 Agent / 模型。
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
from sqlalchemy.exc import OperationalError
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
    ResultReceiptService,
    reconcile_pending_receipts,
)
from agent.services.task_reconciler import TaskReconciler
from agent.services.task_service import TaskService
from tests.fakes.fake_adapter import FakeAdapter

pytestmark = pytest.mark.anyio


class _FaultSessionProxy:
    """包装 AsyncSession：开启故障时，凡查询 agent_retry_intents 都抛数据库异常。"""

    def __init__(self, session: Any, fault: dict[str, Any]) -> None:
        self._session = session
        self._fault = fault

    def _check(self, statement: Any) -> None:
        sql = str(statement)
        if self._fault["on"] and "agent_retry_intents" in sql:
            if self._fault.get("only_subtask_query") and "subtask_id = " not in sql:
                return
            if self._fault.get("only_update") and not sql.lstrip().upper().startswith(
                "UPDATE AGENT_RETRY_INTENTS"
            ):
                return
            raise OperationalError(
                str(statement), {}, Exception("simulated database outage")
            )

    async def execute(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
        self._check(statement)
        return await self._session.execute(statement, *args, **kwargs)

    async def scalars(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
        self._check(statement)
        return await self._session.scalars(statement, *args, **kwargs)

    async def scalar(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
        self._check(statement)
        return await self._session.scalar(statement, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._session, name)


class _FaultSessionCtx:
    def __init__(self, ctx: Any, fault: dict[str, Any]) -> None:
        self._ctx = ctx
        self._fault = fault

    async def __aenter__(self) -> _FaultSessionProxy:
        session = await self._ctx.__aenter__()
        return _FaultSessionProxy(session, self._fault)

    async def __aexit__(self, *exc: Any) -> Any:
        return await self._ctx.__aexit__(*exc)


class _FaultFactory:
    def __init__(self, factory: Any, fault: dict[str, Any]) -> None:
        self._factory = factory
        self._fault = fault

    def __call__(self) -> _FaultSessionCtx:
        return _FaultSessionCtx(self._factory(), self._fault)

GOOD_OUTPUT = "已完成子任务分析：检查通过，关键结论与改动说明如下，无阻塞问题。"


@pytest.fixture
async def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[dict[str, Any]]:
    """独立 SQLite + 独立注册表 + 可编排 FakeAdapter。"""
    monkeypatch.setenv("ORCHESTRATOR_MODE", "agents")
    monkeypatch.setenv("RETRY_BACKOFF_BASE_SECONDS", "0")
    monkeypatch.setenv("RETRY_BACKOFF_MAX_SECONDS", "0")
    from agent.config.settings import get_settings

    get_settings.cache_clear()

    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'p3.db'}",
        connect_args={"timeout": 30},
    )
    async with engine.begin() as conn:
        await conn.exec_driver_sql("PRAGMA journal_mode=WAL")
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    registry = AgentRegistry(session_factory=factory)
    holder: dict[str, FakeAdapter] = {"adapter": FakeAdapter()}
    fault: dict[str, Any] = {"on": False}
    faulty_factory = _FaultFactory(factory, fault)

    monkeypatch.setattr(
        "agent.services.dispatcher.get_session_factory", lambda: faulty_factory
    )
    monkeypatch.setattr("agent.services.result_service.get_session_factory", lambda: factory)
    monkeypatch.setattr("agent.services.monitor.get_session_factory", lambda: factory)
    monkeypatch.setattr(
        "agent.services.result_receipts.result_receipt_service._session_factory", factory
    )
    monkeypatch.setattr("agent.services.dispatcher.agent_registry", registry)
    monkeypatch.setattr(
        "agent.services.dispatcher.build_adapter", lambda record: holder["adapter"]
    )

    def _no_real_llm(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("测试禁用真实模型调用")

    monkeypatch.setattr("agent.workflow.aggregator.build_llm", _no_real_llm)

    from agent.services.monitor import task_event_bus

    task_event_bus.reset()
    _active_runs.clear()

    async def add_agents(entries: list[tuple[str, list[str], int]]) -> None:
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
        "engine": engine,
        "factory": factory,
        "fault": fault,
        "registry": registry,
        "holder": holder,
        "add_agents": add_agents,
    }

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


def _plan(sid: str, *, depends_on: list[str] | None = None) -> SubtaskPlan:
    return SubtaskPlan(
        id=sid,
        title=f"子任务 {sid}",
        description=f"执行 {sid}",
        capability="code_analysis",
        depends_on=depends_on or [],
        requires_approval=False,
    )


def _timeout_payload(run_id: str, result_id: str) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "result_id": result_id,
        "error": "运行超时（超过 60 秒）",
        "exit_code": None,
        "output": "",
        "meta": {"stopped": True, "status": "timeout"},
    }


async def _seed(
    factory: async_sessionmaker[AsyncSession],
    plans: list[SubtaskPlan],
    *,
    crashed: dict[str, int] | None = None,
    agent_id: str = "agent_a",
) -> dict[str, Any]:
    """建运行中的任务；crashed: {plan_id: attempt} 表示该子任务有崩溃遗留的 open run。"""
    crashed = crashed or {}
    async with factory() as session:
        service = TaskService(session)
        conversation = await service.create_conversation("Phase3 独立验证")
        task = await service.create_task("Phase3 独立验证任务", conversation.id)
        task.orchestrator_mode = "agents"
        await service.mark_planning(task)
        rows = await service.store_subtasks(task.id, plans)
        await service.record_approval(task, ApprovalDecision.APPROVE)
        await service.transition(task, TaskStatus.RUNNING)

        run_ids: dict[str, str] = {}
        for row, plan in zip(rows, plans, strict=True):
            attempt = crashed.get(plan.id)
            if attempt is None:
                continue
            await service.transition_subtask(row.id, SubtaskStatus.READY)
            await service.transition_subtask(row.id, SubtaskStatus.ASSIGNED)
            run = await service.start_run(row.id, agent_id, attempt)
            assert run is not None
            run_ids[plan.id] = run.id

        old = utcnow() - timedelta(seconds=3600)
        await session.execute(
            update(Task)
            .where(Task.id == task.id)
            .values(
                lease_owner="crashed-instance",
                lease_expires_at=old,
                heartbeat_at=old,
                updated_at=old,
            )
        )
        await session.commit()
        return {
            "task_id": task.id,
            "subtask_ids": {plan.id: row.id for row, plan in zip(rows, plans, strict=True)},
            "run_ids": run_ids,
        }


async def _accept_receipt(
    factory: async_sessionmaker[AsyncSession],
    *,
    result_id: str,
    run_id: str,
    task_id: str,
    payload: dict[str, Any],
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
        payload=payload,
    )
    assert decision.accepted, decision.reason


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


async def _snapshot(factory: async_sessionmaker[AsyncSession], task_id: str) -> dict[str, Any]:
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
                .order_by(AgentRun.started_at, AgentRun.id)
                .execution_options(populate_existing=True)
            )
        ).all()
        intents = (
            await session.scalars(
                select(AgentRetryIntent)
                .where(AgentRetryIntent.task_id == task_id)
                .order_by(AgentRetryIntent.created_at, AgentRetryIntent.id)
                .execution_options(populate_existing=True)
            )
        ).all()
        receipts = (await session.scalars(select(AgentResultReceipt))).all()
        return {
            "task": task,
            "subtasks": list(subtasks),
            "runs": list(runs),
            "intents": list(intents),
            "receipts": list(receipts),
        }


async def _expire_lease(factory: async_sessionmaker[AsyncSession], task_id: str) -> None:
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


# ------------------------------------------------------------------ 测试 A：退避隔离


async def test_a_backoff_does_not_block_independent_ready_subtask(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 的重试需等待 10 秒；B 已 ready，必须立刻启动；A 到期后仍能启动并双双收尾。"""
    from agent.config.settings import get_settings

    monkeypatch.setenv("RETRY_BACKOFF_BASE_SECONDS", "10")
    monkeypatch.setenv("RETRY_BACKOFF_MAX_SECONDS", "10")
    get_settings.cache_clear()

    factory = env["factory"]
    await env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    env["holder"]["adapter"] = FakeAdapter(
        results=[
            AgentResult(status=AgentRunStatus.COMPLETED, output=GOOD_OUTPUT, exit_code=0),
            AgentResult(status=AgentRunStatus.COMPLETED, output=GOOD_OUTPUT, exit_code=0),
        ]
    )
    info = await _seed(factory, [_plan("s1"), _plan("s2")], crashed={"s1": 1})
    task_id = info["task_id"]
    s1_id, s2_id = info["subtask_ids"]["s1"], info["subtask_ids"]["s2"]

    await _accept_receipt(
        factory,
        result_id="rid_a_timeout",
        run_id=info["run_ids"]["s1"],
        task_id=task_id,
        payload=_timeout_payload(info["run_ids"]["s1"], "rid_a_timeout"),
    )
    await reconcile_pending_receipts(factory)

    before = await _snapshot(factory, task_id)
    assert len(before["intents"]) == 1
    intent = before["intents"][0]
    # 1) A 的恢复重试意图处于 pending，退避窗口约 10 秒
    assert intent.status == "pending"
    assert intent.subtask_id == s1_id
    assert intent.not_before is not None
    not_before = intent.not_before
    if not_before.tzinfo is None:
        from datetime import timezone

        not_before = not_before.replace(tzinfo=timezone.utc)
    wait = (not_before - utcnow()).total_seconds()
    assert 8.5 < wait <= 10.5, f"退避窗口应约 10 秒，实际 {wait:.2f}s"

    # 开始恢复调度
    start = time.monotonic()
    schedule_start = utcnow()
    reconciler = TaskReconciler(session_factory=factory)
    await reconciler.run_once()
    await _drain(timeout=40.0)
    elapsed = time.monotonic() - start

    after = await _snapshot(factory, task_id)
    runs = after["runs"]
    s2_runs = [r for r in runs if r.subtask_id == s2_id]
    s1_runs = sorted([r for r in runs if r.subtask_id == s1_id], key=lambda r: r.attempt)

    # 2) B 不需要等待 A 的退避
    assert s2_runs, "独立 ready 子任务 s2 必须启动"
    s2_started = s2_runs[0].started_at
    if s2_started.tzinfo is None:
        from datetime import timezone

        s2_started = s2_started.replace(tzinfo=timezone.utc)

    # 3) B 的 AgentRun 创建（started_at）早于 A 的 not_before
    assert s2_started < not_before, (
        f"s2 启动时间 {s2_started} 应早于 A 的 not_before {not_before}"
    )
    assert (s2_started - schedule_start).total_seconds() < 5, "s2 应在调度开始后立刻启动"

    # 4) A 到期后正常启动
    assert [r.attempt for r in s1_runs] == [1, 2]
    retry_started = s1_runs[1].started_at
    if retry_started.tzinfo is None:
        from datetime import timezone

        retry_started = retry_started.replace(tzinfo=timezone.utc)
    assert retry_started >= not_before, (
        f"A 的恢复重试 {retry_started} 不应早于 not_before {not_before}"
    )
    assert elapsed >= 9.0, f"整体调度应至少等待退避窗口，实际 {elapsed:.2f}s"

    # 5) 两个子任务最终都正确收尾
    assert [st.status for st in after["subtasks"]] == ["completed", "completed"]
    assert after["task"].status == TaskStatus.SUCCEEDED.value
    assert after["intents"][0].status == "done"
    assert after["task"].retry_count == 1


# ------------------------------------------------------------------ 测试 B：数据库故障


async def test_b_retry_intent_store_outage_is_not_treated_as_empty(
    env: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    """查询 agent_retry_intents 抛数据库异常时：不收口、不作废、不 BLOCKED，恢复后可接管。"""
    factory = env["factory"]
    await env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    env["holder"]["adapter"] = FakeAdapter(
        results=[
            AgentResult(status=AgentRunStatus.COMPLETED, output=GOOD_OUTPUT, exit_code=0),
            AgentResult(status=AgentRunStatus.COMPLETED, output=GOOD_OUTPUT, exit_code=0),
        ]
    )
    info = await _seed(
        factory, [_plan("s1"), _plan("s2", depends_on=["s1"])], crashed={"s1": 1}
    )
    task_id = info["task_id"]
    s1_id, s2_id = info["subtask_ids"]["s1"], info["subtask_ids"]["s2"]

    await _accept_receipt(
        factory,
        result_id="rid_b_timeout",
        run_id=info["run_ids"]["s1"],
        task_id=task_id,
        payload=_timeout_payload(info["run_ids"]["s1"], "rid_b_timeout"),
    )
    await reconcile_pending_receipts(factory)
    before = await _snapshot(factory, task_id)
    assert len(before["intents"]) == 1 and before["intents"][0].status == "pending"
    intent_id = before["intents"][0].id

    # 让任务租约过期，TaskReconciler 重新入队（此时数据库还是健康的）
    await _expire_lease(factory, task_id)

    # 数据库层故障：调度器查询 agent_retry_intents 时抛 OperationalError
    env["fault"]["on"] = True
    caplog.clear()
    with caplog.at_level("WARNING"):
        reconciler = TaskReconciler(session_factory=factory)
        recovered = await reconciler.run_once()
        assert recovered == [task_id], f"应重新入队任务，实际 {recovered}"
        await _drain(timeout=15.0)

    # 1) 不允许把查询失败当成空列表：必须记录错误并中止本轮调度
    messages = [rec.getMessage() for rec in caplog.records]
    assert any("重试意图存储不可用" in m for m in messages), messages
    assert any("查询恢复重试意图失败" in m for m in messages), messages

    during = await _snapshot(factory, task_id)
    # 2) 不允许把相关子任务标记为 BLOCKED
    assert all(
        st.status != SubtaskStatus.BLOCKED.value for st in during["subtasks"]
    ), [st.status for st in during["subtasks"]]
    assert during["subtasks"][1].status == SubtaskStatus.PENDING.value
    # 3) 不允许把任务标记为 FAILED / 提前汇总
    assert during["task"].status == TaskStatus.RUNNING.value
    assert not during["task"].error
    # 4) 不允许删除或作废 pending 意图
    assert [i.id for i in during["intents"]] == [intent_id]
    assert during["intents"][0].status == "pending"
    assert during["intents"][0].error is None
    assert during["intents"][0].finished_at is None
    # 5) 调度协程已退出；租约未显式释放（如实记录现状）
    assert not [t for t in dispatcher_module._background_tasks if not t.done()]
    lease_expires = during["task"].lease_expires_at
    from datetime import timezone

    if lease_expires is not None and lease_expires.tzinfo is None:
        lease_expires = lease_expires.replace(tzinfo=timezone.utc)
    assert lease_expires is not None and lease_expires > utcnow(), (
        "当前实现不显式释放租约：任务仍被本实例租约占用，需等 TTL 过期后才能接管"
    )
    held_lease_owner = during["task"].lease_owner

    # 数据库恢复
    env["fault"]["on"] = False

    # 6) 恢复后：租约未过期时 Reconciler 不能接管
    reconciler2 = TaskReconciler(session_factory=factory)
    immediately = await reconciler2.run_once()
    assert immediately == [], "租约仍有效时 Reconciler 不应抢走任务"
    assert held_lease_owner is not None

    # 租约过期（TTL 到期）后 Reconciler 重新接管并完成重试
    await _expire_lease(factory, task_id)
    recovered_after = await reconciler2.run_once()
    assert recovered_after == [task_id]
    await _drain(timeout=20.0)

    after = await _snapshot(factory, task_id)
    assert after["task"].status == TaskStatus.SUCCEEDED.value
    assert [st.status for st in after["subtasks"]] == ["completed", "completed"]
    s1_runs = sorted(
        [r for r in after["runs"] if r.subtask_id == s1_id], key=lambda r: r.attempt
    )
    assert [r.attempt for r in s1_runs] == [1, 2]
    assert after["intents"][0].status == "done"
    assert after["task"].retry_count == 1
    assert s2_id


# ------------------------------------------------------------------ 测试 C：多意图调度


async def test_c_multiple_intents_schedule_by_deadline(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """两条意图（2s / 4s 退避）：到期先启动、未到期不提前、互不阻塞、不重复。"""
    from agent.config.settings import get_settings

    monkeypatch.setenv("RETRY_BACKOFF_BASE_SECONDS", "2")
    monkeypatch.setenv("RETRY_BACKOFF_MAX_SECONDS", "30")
    monkeypatch.setenv("STEP_MAX_RETRIES", "2")
    get_settings.cache_clear()

    factory = env["factory"]
    await env["add_agents"]([("agent_a", ["code_analysis"], 2)])
    env["holder"]["adapter"] = FakeAdapter(
        results=[
            AgentResult(status=AgentRunStatus.COMPLETED, output=GOOD_OUTPUT, exit_code=0),
            AgentResult(status=AgentRunStatus.COMPLETED, output=GOOD_OUTPUT, exit_code=0),
        ]
    )
    # s1 attempt=1 → 退避 2s；s2 attempt=2 → 退避 4s
    info = await _seed(
        factory, [_plan("s1"), _plan("s2")], crashed={"s1": 1, "s2": 2}
    )
    task_id = info["task_id"]
    s1_id, s2_id = info["subtask_ids"]["s1"], info["subtask_ids"]["s2"]

    await _accept_receipt(
        factory,
        result_id="rid_c_s1",
        run_id=info["run_ids"]["s1"],
        task_id=task_id,
        payload=_timeout_payload(info["run_ids"]["s1"], "rid_c_s1"),
    )
    await _accept_receipt(
        factory,
        result_id="rid_c_s2",
        run_id=info["run_ids"]["s2"],
        task_id=task_id,
        payload=_timeout_payload(info["run_ids"]["s2"], "rid_c_s2"),
    )
    await reconcile_pending_receipts(factory)

    before = await _snapshot(factory, task_id)
    assert len(before["intents"]) == 2
    by_subtask = {i.subtask_id: i for i in before["intents"]}
    nb1 = by_subtask[s1_id].not_before
    nb2 = by_subtask[s2_id].not_before
    from datetime import timezone

    nb1 = nb1 if nb1.tzinfo else nb1.replace(tzinfo=timezone.utc)
    nb2 = nb2 if nb2.tzinfo else nb2.replace(tzinfo=timezone.utc)
    assert nb1 < nb2, "attempt=1 的退避应早于 attempt=2"
    assert 1.0 < (nb1 - utcnow()).total_seconds() <= 2.5
    assert 3.0 < (nb2 - utcnow()).total_seconds() <= 4.5
    initial_heartbeat = before["task"].heartbeat_at
    if initial_heartbeat is not None and initial_heartbeat.tzinfo is None:
        initial_heartbeat = initial_heartbeat.replace(tzinfo=timezone.utc)

    # 调度并采样
    reconciler = TaskReconciler(session_factory=factory)
    await reconciler.run_once()
    heartbeat_seen: list[Any] = []
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        tasks = [t for t in list(dispatcher_module._background_tasks) if not t.done()]
        async with factory() as session:
            row = await session.get(Task, task_id, populate_existing=True)
            if row is not None and row.heartbeat_at is not None:
                heartbeat_seen.append(row.heartbeat_at)
        if not tasks:
            break
        await asyncio.sleep(0.05)
    await _drain(timeout=10.0)

    after = await _snapshot(factory, task_id)
    assert after["task"].status == TaskStatus.SUCCEEDED.value
    assert [st.status for st in after["subtasks"]] == ["completed", "completed"]

    s1_runs = sorted([r for r in after["runs"] if r.subtask_id == s1_id], key=lambda r: r.attempt)
    s2_runs = sorted([r for r in after["runs"] if r.subtask_id == s2_id], key=lambda r: r.attempt)
    # 不重复创建 AgentRun
    assert [r.attempt for r in s1_runs] == [1, 2]
    assert [r.attempt for r in s2_runs] == [2, 3]
    keys = [r.idempotency_key for r in after["runs"]]
    assert len(keys) == len(set(keys)) == 4

    def _aware(value: Any) -> Any:
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)

    start1 = _aware(s1_runs[1].started_at)
    start2 = _aware(s2_runs[1].started_at)
    # 到期的先启动；未到期的不提前启动
    assert start1 >= nb1, f"s1 重试提前启动：{start1} < {nb1}"
    assert start2 >= nb2, f"s2 重试提前启动：{start2} < {nb2}"
    assert start1 < start2, "先到期的意图应先启动"
    assert start1 < nb2, "s1 到期后应立即启动，无需等待 s2 的退避"
    # 心跳在等待期间被续租（不能停摆）
    hb_aware = [_aware(h) for h in heartbeat_seen]
    assert any(h > _aware(initial_heartbeat) for h in hb_aware), "退避等待期间必须续租心跳"
    # 不重复扣减 retry_count
    assert after["task"].retry_count == 2
    assert all(i.status == "done" for i in after["intents"])


# ------------------------------------------------------------------ 测试 D：启动路径查询故障


async def test_d_launch_path_intent_query_outage_does_not_fail_task(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """故障发生在 _launch_subtask 的 pending_for_subtask 查询时，任务也不能被标 FAILED。"""
    from agent.config.settings import get_settings

    monkeypatch.setenv("RETRY_BACKOFF_BASE_SECONDS", "10")
    monkeypatch.setenv("RETRY_BACKOFF_MAX_SECONDS", "10")
    get_settings.cache_clear()

    factory = env["factory"]
    await env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    env["holder"]["adapter"] = FakeAdapter(
        results=[
            AgentResult(status=AgentRunStatus.COMPLETED, output=GOOD_OUTPUT, exit_code=0),
            AgentResult(status=AgentRunStatus.COMPLETED, output=GOOD_OUTPUT, exit_code=0),
        ]
    )
    info = await _seed(factory, [_plan("s1"), _plan("s2")], crashed={"s1": 1})
    task_id = info["task_id"]
    s1_id = info["subtask_ids"]["s1"]

    await _accept_receipt(
        factory,
        result_id="rid_d_timeout",
        run_id=info["run_ids"]["s1"],
        task_id=task_id,
        payload=_timeout_payload(info["run_ids"]["s1"], "rid_d_timeout"),
    )
    await reconcile_pending_receipts(factory)
    await _expire_lease(factory, task_id)

    # 只让「按子任务查询意图」这一条 SQL 失败（pending_for_task 正常）
    env["fault"]["only_subtask_query"] = True
    env["fault"]["on"] = True
    reconciler = TaskReconciler(session_factory=factory)
    recovered = await reconciler.run_once()
    assert recovered == [task_id]
    await _drain(timeout=15.0)
    env["fault"]["on"] = False

    during = await _snapshot(factory, task_id)
    assert during["task"].status != TaskStatus.FAILED.value, (
        f"启动路径查询故障不应把任务标 FAILED（实际 {during['task'].status}，"
        f"error={during['task'].error}）"
    )
    assert [i.status for i in during["intents"]] == ["pending"]
    assert s1_id


# ------------------------------------------------------------------ 测试 E：租约保护


async def test_e_valid_lease_is_not_taken_over_by_another_instance(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """调度暂停后租约仍有效：另一个实例的 Reconciler 不能抢占；租约过期后才能接管。"""
    from agent.config.settings import get_settings

    monkeypatch.setenv("INSTANCE_ID", "instance-a")
    get_settings.cache_clear()

    factory = env["factory"]
    await env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    env["holder"]["adapter"] = FakeAdapter(
        results=[
            AgentResult(status=AgentRunStatus.COMPLETED, output=GOOD_OUTPUT, exit_code=0),
        ]
    )
    info = await _seed(factory, [_plan("s1")], crashed={"s1": 1})
    task_id = info["task_id"]
    await _accept_receipt(
        factory,
        result_id="rid_e_timeout",
        run_id=info["run_ids"]["s1"],
        task_id=task_id,
        payload=_timeout_payload(info["run_ids"]["s1"], "rid_e_timeout"),
    )
    await reconcile_pending_receipts(factory)
    await _expire_lease(factory, task_id)

    # 实例 A 调度时数据库故障 → 暂停，租约归实例 A 且仍有效
    env["fault"]["on"] = True
    reconciler_a = TaskReconciler(session_factory=factory)
    assert await reconciler_a.run_once() == [task_id]
    await _drain(timeout=15.0)
    env["fault"]["on"] = False

    paused = await _snapshot(factory, task_id)
    assert paused["task"].status == TaskStatus.RUNNING.value
    assert paused["task"].lease_owner == "instance-a"
    lease_expires = paused["task"].lease_expires_at
    from datetime import timezone

    if lease_expires is not None and lease_expires.tzinfo is None:
        lease_expires = lease_expires.replace(tzinfo=timezone.utc)
    assert lease_expires is not None and lease_expires > utcnow(), "租约应仍有效"

    # 切换到另一个实例：租约有效期内不能抢占
    monkeypatch.setenv("INSTANCE_ID", "instance-b")
    get_settings.cache_clear()
    reconciler_b = TaskReconciler(session_factory=factory)
    assert await reconciler_b.run_once() == [], "租约有效时其它实例不得接管"
    still = await _snapshot(factory, task_id)
    assert still["task"].status == TaskStatus.RUNNING.value
    assert still["task"].lease_owner == "instance-a", "租约所有者不应被改写"
    assert [i.status for i in still["intents"]] == ["pending"]
    assert not [t for t in dispatcher_module._background_tasks if not t.done()]

    # 租约过期后实例 B 可以接管并完成
    await _expire_lease(factory, task_id)
    assert await reconciler_b.run_once() == [task_id]
    await _drain(timeout=20.0)
    done = await _snapshot(factory, task_id)
    assert done["task"].status == TaskStatus.SUCCEEDED.value
    assert done["task"].lease_owner == "instance-b"
    assert [i.status for i in done["intents"]] == ["done"]
    assert done["task"].retry_count == 1


# ------------------------------------------------------------------ 测试 F：mark_launched 写入故障


async def test_f_mark_launched_write_failure_keeps_task_and_no_duplicate_run(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """mark_launched 写库异常：任务不收口、意图保留、不执行重复 run，恢复后正常完成。"""
    from agent.config.settings import get_settings

    monkeypatch.setenv("INSTANCE_ID", "instance-f")
    monkeypatch.setenv("RETRY_BACKOFF_BASE_SECONDS", "0")
    monkeypatch.setenv("RETRY_BACKOFF_MAX_SECONDS", "0")
    get_settings.cache_clear()

    factory = env["factory"]
    await env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    adapter = FakeAdapter(
        results=[
            AgentResult(status=AgentRunStatus.COMPLETED, output=GOOD_OUTPUT, exit_code=0),
        ]
    )
    env["holder"]["adapter"] = adapter
    info = await _seed(factory, [_plan("s1")], crashed={"s1": 1})
    task_id = info["task_id"]
    s1_id = info["subtask_ids"]["s1"]

    await _accept_receipt(
        factory,
        result_id="rid_f_timeout",
        run_id=info["run_ids"]["s1"],
        task_id=task_id,
        payload=_timeout_payload(info["run_ids"]["s1"], "rid_f_timeout"),
    )
    await reconcile_pending_receipts(factory)
    await _expire_lease(factory, task_id)

    # 只让 UPDATE agent_retry_intents（mark_launched）失败
    env["fault"]["only_update"] = True
    env["fault"]["on"] = True
    reconciler = TaskReconciler(session_factory=factory)
    assert await reconciler.run_once() == [task_id]
    await _drain(timeout=15.0)
    env["fault"]["on"] = False

    during = await _snapshot(factory, task_id)
    # 任务不能被错误终结
    assert during["task"].status == TaskStatus.RUNNING.value
    assert not during["task"].error
    # 意图保留 pending
    assert [i.status for i in during["intents"]] == ["pending"]
    # 刚建的 run 未执行并被收尾为 failed；适配器一次都没被调用
    runs = sorted(
        [r for r in during["runs"] if r.subtask_id == s1_id], key=lambda r: r.attempt
    )
    assert [r.attempt for r in runs] == [1, 2]
    assert [r.status for r in runs] == ["timeout", "failed"]
    assert adapter.calls == []
    # 并发名额已归还
    async with factory() as session:
        agent = await session.get(Agent, "agent_a", populate_existing=True)
        assert agent is not None and agent.active_runs == 0
    # 租约仍有效（与 B/E 一致，靠 TTL 后接管）
    lease_expires = during["task"].lease_expires_at
    from datetime import timezone

    if lease_expires is not None and lease_expires.tzinfo is None:
        lease_expires = lease_expires.replace(tzinfo=timezone.utc)
    assert lease_expires is not None and lease_expires > utcnow()

    # 数据库恢复 + 租约过期 → 重新接管，attempt 顺延，不产生重复 run
    await _expire_lease(factory, task_id)
    reconciler2 = TaskReconciler(session_factory=factory)
    assert await reconciler2.run_once() == [task_id]
    await _drain(timeout=20.0)

    after = await _snapshot(factory, task_id)
    assert after["task"].status == TaskStatus.SUCCEEDED.value
    runs = sorted(
        [r for r in after["runs"] if r.subtask_id == s1_id], key=lambda r: r.attempt
    )
    assert [r.attempt for r in runs] == [1, 2, 3]
    assert [r.status for r in runs] == ["timeout", "failed", "completed"]
    keys = [r.idempotency_key for r in runs]
    assert len(keys) == len(set(keys)) == 3, "不得出现重复 (subtask, attempt) 的 run"
    assert len(adapter.calls) == 1, "只应真正执行一次重试"
    assert after["task"].retry_count == 1, "重试预算不得重复扣减"
    assert [i.status for i in after["intents"]] == ["done"]


# ------------------------------------------------------------------ 测试 G：写入 + 清理双故障


async def test_g_mark_launched_and_cleanup_failure_stays_consistent_and_recovers(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """mark_launched 与清理 run 同时失败：状态一致、任务不收口，恢复后不重复执行。"""
    from agent.config.settings import get_settings

    monkeypatch.setenv("INSTANCE_ID", "instance-g")
    monkeypatch.setenv("RETRY_BACKOFF_BASE_SECONDS", "0")
    monkeypatch.setenv("RETRY_BACKOFF_MAX_SECONDS", "0")
    get_settings.cache_clear()

    factory = env["factory"]
    registry = env["registry"]
    await env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    adapter = FakeAdapter(
        results=[
            AgentResult(status=AgentRunStatus.COMPLETED, output=GOOD_OUTPUT, exit_code=0),
        ]
    )
    env["holder"]["adapter"] = adapter
    info = await _seed(factory, [_plan("s1")], crashed={"s1": 1})
    task_id = info["task_id"]
    s1_id = info["subtask_ids"]["s1"]

    await _accept_receipt(
        factory,
        result_id="rid_g_timeout",
        run_id=info["run_ids"]["s1"],
        task_id=task_id,
        payload=_timeout_payload(info["run_ids"]["s1"], "rid_g_timeout"),
    )
    await reconcile_pending_receipts(factory)
    await _expire_lease(factory, task_id)

    # 注入 1：mark_launched 写失败；注入 2：清理刚建 run 的 finish_run 也失败
    env["fault"]["only_update"] = True
    env["fault"]["on"] = True
    original_finish = TaskService.finish_run

    async def broken_finish_run(self: Any, *args: Any, **kwargs: Any) -> Any:
        raise OperationalError(
            "UPDATE agent_runs", {}, Exception("simulated cleanup outage")
        )

    monkeypatch.setattr(TaskService, "finish_run", broken_finish_run)

    reconciler = TaskReconciler(session_factory=factory, agent_registry=registry)
    assert await reconciler.run_once() == [task_id]
    await _drain(timeout=15.0)
    env["fault"]["on"] = False
    monkeypatch.setattr(TaskService, "finish_run", original_finish)

    during = await _snapshot(factory, task_id)
    runs = sorted(
        [r for r in during["runs"] if r.subtask_id == s1_id], key=lambda r: r.attempt
    )
    # Run 一致：attempt=1 超时终态；attempt=2 已建但未执行（清理失败，仍 open）
    assert [r.attempt for r in runs] == [1, 2]
    assert [r.status for r in runs] == ["timeout", "running"]
    assert adapter.calls == [], "未拿到意图确认的 run 绝不能交给适配器执行"
    # 数据库名额与 open run 一致（1 个 running run → active_runs=1）
    async with factory() as session:
        agent_row = await session.get(Agent, "agent_a", populate_existing=True)
        assert agent_row is not None and agent_row.active_runs == 1
    # 内存计数与数据库一致
    record = registry.get("agent_a")
    assert record is not None and record.active_runs == 1
    # 任务/意图/子任务一致：任务不收口、意图保留、子任务未收尾
    assert during["task"].status == TaskStatus.RUNNING.value
    assert not during["task"].error
    assert [i.status for i in during["intents"]] == ["pending"]
    assert during["subtasks"][0].status == SubtaskStatus.RUNNING.value
    # 租约仍有效
    lease_expires = during["task"].lease_expires_at
    from datetime import timezone

    if lease_expires is not None and lease_expires.tzinfo is None:
        lease_expires = lease_expires.replace(tzinfo=timezone.utc)
    assert lease_expires is not None and lease_expires > utcnow()

    # 数据库恢复 + 租约过期 → Reconciler 安全接管，不重复执行
    await _expire_lease(factory, task_id)
    reconciler2 = TaskReconciler(session_factory=factory, agent_registry=registry)
    assert await reconciler2.run_once() == [task_id]
    await _drain(timeout=20.0)

    after = await _snapshot(factory, task_id)
    assert after["task"].status == TaskStatus.SUCCEEDED.value, (
        f"恢复后任务应收尾成功，实际 {after['task'].status}"
    )
    runs = sorted(
        [r for r in after["runs"] if r.subtask_id == s1_id], key=lambda r: r.attempt
    )
    assert [r.attempt for r in runs] == [1, 2, 3]
    assert [r.status for r in runs] == ["timeout", "failed", "completed"]
    keys = [r.idempotency_key for r in runs]
    assert len(keys) == len(set(keys)) == 3
    assert len(adapter.calls) == 1, "恢复后只应真正执行一次"
    assert after["task"].retry_count == 1
    assert [i.status for i in after["intents"]] == ["done"]
    # 名额全部归还：数据库 + 内存
    async with factory() as session:
        agent_row = await session.get(Agent, "agent_a", populate_existing=True)
        assert agent_row is not None and agent_row.active_runs == 0
    record = registry.get("agent_a")
    assert record is not None and record.active_runs == 0
