"""Phase 3 运行时不变式修复：F1–F5 缺陷 + 联合回归。

守的不变量：
    F1  finish_run 的「open → 终态」是数据库原子条件更新；只有赢家释放名额/写审计，
        并发两个独立 Session 只释放一次，重复调用不覆盖终态。
    F2  实时重试审计写入失败不阻断已创建的新 run（entry 先更新、审计失败留 warning）。
    F3  cancel_open_runs / 启动对账按**实际收尾 run 数量**归还名额，并在 commit 后
        同步内存计数；重复取消不重复归还；commit 失败不动内存。
    F4  _launch_subtask 在 start_run 之后、执行协程接管之前的异常必须补偿 run；
        补偿失败留日志并交给 Reconciler。
    F5  run 终态但 Retry Intent 决策失败时回执保持未收尾，下一轮对账可重入补做
        决策，只扣一次 retry_count、只创建一条意图。

所有用例使用真实 SQLite 文件库（WAL）+ 独立 AgentRegistry + FakeAdapter，
不启动真实 Agent / 模型。
"""

from __future__ import annotations

import asyncio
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
    ExecutionLog,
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
from agent.services.dispatcher import TaskDispatcher, _active_runs
from agent.services.result_receipts import (
    ResultReceiptService,
    reconcile_pending_receipts,
    reconcile_receipt,
)
from agent.services.task_reconciler import TaskReconciler
from agent.services.task_service import TaskService
from tests.fakes.fake_adapter import FakeAdapter

pytestmark = pytest.mark.anyio

GOOD_OUTPUT = "已完成子任务分析：检查通过，关键结论与改动说明如下，无阻塞问题。"


# ----------------------------------------------------------------- 故障注入代理
class _FaultSessionProxy:
    """包装 AsyncSession：命中 predicate 时抛真实 OperationalError。"""

    def __init__(self, session: Any, fault: dict[str, Any]) -> None:
        self._session = session
        self._fault = fault

    def _check(self, statement: Any) -> None:
        if not self._fault.get("on"):
            return
        predicate = self._fault.get("predicate")
        if predicate is None:
            return
        if predicate(str(statement)):
            self._fault["seen"] = int(self._fault.get("seen", 0)) + 1
            if self._fault["seen"] <= int(self._fault.get("skip", 0)):
                return
            raise OperationalError(
                str(statement), {}, Exception(self._fault.get("message", "simulated database outage"))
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

    async def commit(self) -> None:
        if self._fault.get("fail_commit"):
            raise OperationalError("COMMIT", {}, Exception("simulated commit outage"))
        await self._session.commit()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._session, name)


class _FaultSessionCtx:
    def __init__(self, ctx: Any, fault: dict[str, Any]) -> None:
        self._ctx = ctx
        self._fault = fault

    async def __aenter__(self) -> _FaultSessionProxy:
        return _FaultSessionProxy(await self._ctx.__aenter__(), self._fault)

    async def __aexit__(self, *exc: Any) -> Any:
        return await self._ctx.__aexit__(*exc)


class _FaultFactory:
    def __init__(self, factory: Any, fault: dict[str, Any]) -> None:
        self._factory = factory
        self._fault = fault

    def __call__(self) -> _FaultSessionCtx:
        return _FaultSessionCtx(self._factory(), self._fault)


class _ReadGate:
    """让两个并发调用都读到 open 状态后再放行（确定性竞态，不用 sleep）。"""

    def __init__(self, parties: int = 2) -> None:
        self.parties = parties
        self.arrived = 0
        self.release = asyncio.Event()

    async def wait(self) -> None:
        if self.release.is_set():
            return
        self.arrived += 1
        if self.arrived >= self.parties:
            self.release.set()
        await asyncio.wait_for(self.release.wait(), timeout=5.0)


class _GateSession:
    def __init__(self, session: Any, gate: _ReadGate) -> None:
        self._session = session
        self._gate = gate

    async def get(self, entity: Any, ident: Any, **kwargs: Any) -> Any:
        obj = await self._session.get(entity, ident, **kwargs)
        if entity is AgentRun:
            await self._gate.wait()
        return obj

    def __getattr__(self, name: str) -> Any:
        return getattr(self._session, name)


class _GateCtx:
    def __init__(self, ctx: Any, gate: _ReadGate) -> None:
        self._ctx = ctx
        self._gate = gate

    async def __aenter__(self) -> _GateSession:
        return _GateSession(await self._ctx.__aenter__(), self._gate)

    async def __aexit__(self, *exc: Any) -> Any:
        return await self._ctx.__aexit__(*exc)


# ----------------------------------------------------------------- 通用夹具
@pytest.fixture
async def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[dict[str, Any]]:
    monkeypatch.setenv("ORCHESTRATOR_MODE", "agents")
    monkeypatch.setenv("RETRY_BACKOFF_BASE_SECONDS", "0")
    monkeypatch.setenv("RETRY_BACKOFF_MAX_SECONDS", "0")
    monkeypatch.setenv("STEP_MAX_RETRIES", "2")
    monkeypatch.setenv("TASK_MAX_RETRIES", "2")
    from agent.config.settings import get_settings

    get_settings.cache_clear()

    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'inv.db'}",
        connect_args={"timeout": 30},
    )
    async with engine.begin() as conn:
        await conn.exec_driver_sql("PRAGMA journal_mode=WAL")
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    registry = AgentRegistry(session_factory=factory)
    holder: dict[str, FakeAdapter] = {"adapter": FakeAdapter()}
    fault: dict[str, Any] = {"on": False, "predicate": None}
    faulty_factory = _FaultFactory(factory, fault)

    monkeypatch.setattr(
        "agent.services.dispatcher.get_session_factory", lambda: faulty_factory
    )
    monkeypatch.setattr("agent.services.monitor.get_session_factory", lambda: factory)
    monkeypatch.setattr("agent.services.result_service.get_session_factory", lambda: factory)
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
        "faulty_factory": faulty_factory,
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


def _plan(sid: str, *, capability: str = "code_analysis") -> SubtaskPlan:
    return SubtaskPlan(
        id=sid,
        title=f"子任务 {sid}",
        description=f"执行 {sid}",
        capability=capability,
        depends_on=[],
        requires_approval=False,
    )


async def _make_approved_task(
    factory: async_sessionmaker[AsyncSession],
    plans: list[SubtaskPlan],
) -> dict[str, Any]:
    """建一个 approved（待调度）的 agents 任务，子任务均为 pending。"""
    async with factory() as session:
        service = TaskService(session)
        conversation = await service.create_conversation("运行时不变式")
        task = await service.create_task("运行时不变式任务", conversation.id)
        task.orchestrator_mode = "agents"
        await service.mark_planning(task)
        rows = await service.store_subtasks(task.id, plans)
        await service.record_approval(task, ApprovalDecision.APPROVE)
        return {
            "task_id": task.id,
            "subtask_ids": {plan.id: row.id for row, plan in zip(rows, plans, strict=True)},
        }


async def _seed_running_task(
    factory: async_sessionmaker[AsyncSession],
    plans: list[SubtaskPlan],
    *,
    crashed: dict[str, int],
    agent_id: str = "agent_a",
) -> dict[str, Any]:
    """建运行中任务，并为 crashed 中的子任务建 open run（attempt 指定）。"""
    async with factory() as session:
        service = TaskService(session)
        conversation = await service.create_conversation("运行时不变式")
        task = await service.create_task("运行时不变式任务", conversation.id)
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


async def _set_active(
    factory: async_sessionmaker[AsyncSession],
    registry: AgentRegistry,
    agent_id: str,
    count: int,
) -> None:
    async with factory() as session:
        await session.execute(
            update(Agent).where(Agent.id == agent_id).values(active_runs=count)
        )
        await session.commit()
    await registry.load_from_db()


async def _agent_active(factory: async_sessionmaker[AsyncSession], agent_id: str) -> int:
    async with factory() as session:
        agent = await session.get(Agent, agent_id, populate_existing=True)
        assert agent is not None
        return int(agent.active_runs or 0)


async def _run_status(factory: async_sessionmaker[AsyncSession], run_id: str) -> str:
    async with factory() as session:
        run = await session.get(AgentRun, run_id, populate_existing=True)
        assert run is not None
        return str(run.status)


async def _audit_count(
    factory: async_sessionmaker[AsyncSession], task_id: str, run_id: str
) -> int:
    async with factory() as session:
        logs = (
            await session.scalars(
                select(ExecutionLog).where(
                    ExecutionLog.task_id == task_id, ExecutionLog.kind == "agent_run"
                )
            )
        ).all()
    return sum(1 for log in logs if run_id in log.message)


async def _assert_slot_invariants(
    factory: async_sessionmaker[AsyncSession], registry: AgentRegistry
) -> None:
    """DB active_runs == 实际活动 run 数；registry 内存快照 == 数据库名额。"""
    async with factory() as session:
        agents = (await session.scalars(select(Agent))).all()
        runs = (
            await session.scalars(
                select(AgentRun).where(
                    AgentRun.status.in_(
                        [AgentRunStatus.PENDING.value, AgentRunStatus.RUNNING.value]
                    )
                )
            )
        ).all()
    for agent in agents:
        expected = sum(1 for run in runs if run.agent_id == agent.id)
        assert int(agent.active_runs or 0) == expected, (
            f"agent={agent.id} db active_runs={agent.active_runs} 实际活动 run={expected}"
        )
        record = registry._agents.get(agent.id)
        if record is not None:
            assert record.active_runs == expected, (
                f"agent={agent.id} 内存={record.active_runs} 期望={expected}"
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


async def _expire_lease(factory: async_sessionmaker[AsyncSession], task_id: str) -> None:
    old = utcnow() - timedelta(seconds=3600)
    async with factory() as session:
        await session.execute(
            update(Task)
            .where(Task.id == task_id)
            .values(lease_owner="expired", lease_expires_at=old, heartbeat_at=old)
        )
        await session.commit()


# ----------------------------------------------------------------- F1 finish_run
async def test_f1_concurrent_finish_run_releases_slot_once(env: dict[str, Any]) -> None:
    """两个独立 Session 同时 finish 同一 run：只有一个完成转换，名额/回调/审计各一次。"""
    factory = env["factory"]
    registry: AgentRegistry = env["registry"]
    await env["add_agents"]([("agent_a", ["code_analysis"], 2)])
    info = await _make_approved_task(factory, [_plan("s1")])
    subtask_id = info["subtask_ids"]["s1"]
    async with factory() as session:
        service = TaskService(session)
        await service.transition_subtask(subtask_id, SubtaskStatus.READY)
        await service.transition_subtask(subtask_id, SubtaskStatus.ASSIGNED)
        run = await service.start_run(subtask_id, "agent_a", 1)
        assert run is not None
        run_id = run.id
    await _set_active(factory, registry, "agent_a", 1)

    gate = _ReadGate(2)
    released: list[str] = []

    def on_release(agent_id: str) -> None:
        released.append(agent_id)
        registry.note_run_finished(agent_id)

    async def finish_one() -> Any:
        async with _GateCtx(factory(), gate) as gated_session:
            return await TaskService(gated_session).finish_run(
                run_id,
                AgentResult(status=AgentRunStatus.COMPLETED, output=GOOD_OUTPUT, exit_code=0),
                on_slot_released=on_release,
            )

    results = await asyncio.gather(finish_one(), finish_one())

    assert all(r is not None for r in results)
    assert gate.arrived == 2
    assert await _run_status(factory, run_id) == AgentRunStatus.COMPLETED.value
    assert await _agent_active(factory, "agent_a") == 0
    assert released == ["agent_a"], f"名额回调必须恰好一次，实际 {released}"
    assert registry._agents["agent_a"].active_runs == 0
    assert await _audit_count(factory, info["task_id"], run_id) == 1
    await _assert_slot_invariants(factory, registry)


async def test_f1_repeated_finish_does_not_overwrite_or_double_release(
    env: dict[str, Any],
) -> None:
    """重复 finish_run：终态不可覆盖，第二次不再释放名额、不再写审计。"""
    factory = env["factory"]
    registry: AgentRegistry = env["registry"]
    await env["add_agents"]([("agent_a", ["code_analysis"], 2)])
    info = await _make_approved_task(factory, [_plan("s1")])
    subtask_id = info["subtask_ids"]["s1"]
    async with factory() as session:
        service = TaskService(session)
        await service.transition_subtask(subtask_id, SubtaskStatus.READY)
        await service.transition_subtask(subtask_id, SubtaskStatus.ASSIGNED)
        run = await service.start_run(subtask_id, "agent_a", 1)
        assert run is not None
        run_id = run.id
    await _set_active(factory, registry, "agent_a", 1)

    calls: list[str] = []

    def cb(agent_id: str) -> None:
        calls.append(agent_id)
        registry.note_run_finished(agent_id)

    async with factory() as session:
        first = await TaskService(session).finish_run(
            run_id,
            AgentResult(status=AgentRunStatus.FAILED, output="", error="第一次失败"),
            on_slot_released=cb,
        )
        assert first is not None
    async with factory() as session:
        second = await TaskService(session).finish_run(
            run_id,
            AgentResult(status=AgentRunStatus.COMPLETED, output=GOOD_OUTPUT, exit_code=0),
            on_slot_released=cb,
        )
        assert second is not None
        assert second.status == AgentRunStatus.FAILED.value
    assert await _run_status(factory, run_id) == AgentRunStatus.FAILED.value
    assert await _agent_active(factory, "agent_a") == 0
    assert calls == ["agent_a"]
    assert await _audit_count(factory, info["task_id"], run_id) == 1
    await _assert_slot_invariants(factory, registry)


# ----------------------------------------------------------------- F3 取消 / 对账
async def test_f3_cancel_open_runs_releases_each_run_and_syncs_memory(
    env: dict[str, Any],
) -> None:
    """同一 Agent 两个 run 同时被取消：名额减两次、内存同步两次；重复取消不再归还。"""
    factory = env["factory"]
    registry: AgentRegistry = env["registry"]
    await env["add_agents"]([("agent_a", ["code_analysis"], 3)])
    info = await _make_approved_task(factory, [_plan("s1"), _plan("s2")])
    run_ids: list[str] = []
    async with factory() as session:
        service = TaskService(session)
        for sid in ("s1", "s2"):
            st_id = info["subtask_ids"][sid]
            await service.transition_subtask(st_id, SubtaskStatus.READY)
            await service.transition_subtask(st_id, SubtaskStatus.ASSIGNED)
            run = await service.start_run(st_id, "agent_a", 1)
            assert run is not None
            run_ids.append(run.id)
    await _set_active(factory, registry, "agent_a", 2)
    assert registry._agents["agent_a"].active_runs == 2

    async with factory() as session:
        cancelled = await TaskService(session).cancel_open_runs(
            info["task_id"],
            "用户取消",
            on_slot_released=registry.note_run_finished,
        )
    assert cancelled == 2
    assert await _agent_active(factory, "agent_a") == 0
    assert registry._agents["agent_a"].active_runs == 0
    for run_id in run_ids:
        assert await _run_status(factory, run_id) == AgentRunStatus.CANCELLED.value
    await _assert_slot_invariants(factory, registry)

    # 重复取消：不再归还、不再改内存
    await _set_active(factory, registry, "agent_a", 0)
    async with factory() as session:
        again = await TaskService(session).cancel_open_runs(
            info["task_id"], on_slot_released=registry.note_run_finished
        )
    assert again == 0
    assert await _agent_active(factory, "agent_a") == 0
    assert registry._agents["agent_a"].active_runs == 0


async def test_f3_recover_interrupted_releases_all_runs_and_syncs_memory(
    env: dict[str, Any],
) -> None:
    """启动对账收尾多个 open run：DB 名额按数量归还，commit 后同步内存；重复调用不重复归还。"""
    factory = env["factory"]
    registry: AgentRegistry = env["registry"]
    await env["add_agents"]([("agent_a", ["code_analysis"], 3)])
    info = await _seed_running_task(
        factory, [_plan("s1"), _plan("s2")], crashed={"s1": 1, "s2": 1}
    )
    # 把任务推到 VERIFYING，让 recover_interrupted 走 _recover_agents_task 分支
    async with factory() as session:
        task = await session.get(Task, info["task_id"])
        assert task is not None
        task.status = TaskStatus.VERIFYING.value
        await session.commit()
    await _set_active(factory, registry, "agent_a", 2)

    async with factory() as session:
        processed = await TaskService(session).recover_interrupted(
            on_slot_released=registry.note_run_finished
        )
    assert [t.id for t in processed] == [info["task_id"]]
    assert await _agent_active(factory, "agent_a") == 0
    assert registry._agents["agent_a"].active_runs == 0
    for run_id in info["run_ids"].values():
        assert await _run_status(factory, run_id) == AgentRunStatus.FAILED.value
    await _assert_slot_invariants(factory, registry)

    # 重复对账：无 open run，不得再次归还
    async with factory() as session:
        again = await TaskService(session).recover_interrupted(
            on_slot_released=registry.note_run_finished
        )
    assert again == []
    assert await _agent_active(factory, "agent_a") == 0
    assert registry._agents["agent_a"].active_runs == 0


async def test_f3_cancel_commit_failure_does_not_touch_memory(
    env: dict[str, Any],
) -> None:
    """事务提交失败：内存计数不提前减少，重试成功后正常归还。"""
    factory = env["factory"]
    registry: AgentRegistry = env["registry"]
    await env["add_agents"]([("agent_a", ["code_analysis"], 2)])
    info = await _make_approved_task(factory, [_plan("s1"), _plan("s2")])
    async with factory() as session:
        service = TaskService(session)
        for sid in ("s1", "s2"):
            st_id = info["subtask_ids"][sid]
            await service.transition_subtask(st_id, SubtaskStatus.READY)
            await service.transition_subtask(st_id, SubtaskStatus.ASSIGNED)
            assert await service.start_run(st_id, "agent_a", 1) is not None
    await _set_active(factory, registry, "agent_a", 2)

    fault = env["fault"]
    fault["on"] = True
    fault["fail_commit"] = True
    async with factory() as raw_session:
        with pytest.raises(OperationalError):
            await TaskService(_FaultSessionProxy(raw_session, fault)).cancel_open_runs(
                info["task_id"],
                on_slot_released=registry.note_run_finished,
            )
    assert await _agent_active(factory, "agent_a") == 2
    assert registry._agents["agent_a"].active_runs == 2

    fault["on"] = False
    fault["fail_commit"] = False
    async with factory() as session:
        cancelled = await TaskService(session).cancel_open_runs(
            info["task_id"], on_slot_released=registry.note_run_finished
        )
    assert cancelled == 2
    assert await _agent_active(factory, "agent_a") == 0
    assert registry._agents["agent_a"].active_runs == 0
    await _assert_slot_invariants(factory, registry)


# ----------------------------------------------------------------- F2 重试审计失败
async def test_f2_retry_audit_failure_keeps_new_run_ownership(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """重试审计写失败：entry 已切到新 run，任务继续完成，不遗留 running run/名额。"""
    factory = env["factory"]
    registry: AgentRegistry = env["registry"]
    await env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    from agent.services.dispatcher import _TRANSPORT_ERROR_MARKERS

    marker = next(iter(_TRANSPORT_ERROR_MARKERS))
    env["holder"]["adapter"] = FakeAdapter(
        results=[
            AgentResult(
                status=AgentRunStatus.FAILED, output="", error=f"连接失败：{marker}"
            ),
            AgentResult(status=AgentRunStatus.COMPLETED, output=GOOD_OUTPUT, exit_code=0),
        ]
    )
    info = await _make_approved_task(factory, [_plan("s1")])
    task_id = info["task_id"]

    async def boom(*args: Any, **kwargs: Any) -> None:
        raise OperationalError("INSERT execution_logs", {}, Exception("audit outage"))

    monkeypatch.setattr(TaskDispatcher, "_record_retry", boom)

    caplog.clear()
    with caplog.at_level("WARNING"):
        dispatcher = TaskDispatcher()
        await dispatcher.dispatch_orchestrated(task_id)

    async with factory() as session:
        task = await session.get(Task, task_id, populate_existing=True)
        assert task is not None
        assert task.status == TaskStatus.SUCCEEDED.value, task.error
        runs = (
            await session.scalars(
                select(AgentRun).where(AgentRun.task_id == task_id).order_by(AgentRun.attempt)
            )
        ).all()
    assert [(r.attempt, r.status) for r in runs] == [
        (1, AgentRunStatus.FAILED.value),
        (2, AgentRunStatus.COMPLETED.value),
    ]
    assert "重试审计写入失败" in "\n".join(rec.getMessage() for rec in caplog.records)
    assert await _agent_active(factory, "agent_a") == 0
    assert registry._agents["agent_a"].active_runs == 0
    await _assert_slot_invariants(factory, registry)


# ----------------------------------------------------------------- F4 启动中途异常
async def test_f4_start_active_run_failure_compensates_run(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """_start_active_run 抛异常：补偿把 run 收成 failed，名额归还，任务走失败收尾。"""
    factory = env["factory"]
    registry: AgentRegistry = env["registry"]
    await env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    info = await _make_approved_task(factory, [_plan("s1")])
    task_id = info["task_id"]

    def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("simulated start failure")

    monkeypatch.setattr(TaskDispatcher, "_start_active_run", boom)
    caplog.clear()
    with caplog.at_level("ERROR"):
        dispatcher = TaskDispatcher()
        await dispatcher.dispatch_orchestrated(task_id)

    async with factory() as session:
        task = await session.get(Task, task_id, populate_existing=True)
        assert task is not None
        assert task.status == TaskStatus.FAILED.value
        runs = (
            await session.scalars(select(AgentRun).where(AgentRun.task_id == task_id))
        ).all()
    assert len(runs) == 1
    assert runs[0].status == AgentRunStatus.FAILED.value
    assert await _agent_active(factory, "agent_a") == 0
    assert registry._agents["agent_a"].active_runs == 0
    assert "启动阶段异常" in "\n".join(rec.getMessage() for rec in caplog.records)
    await _assert_slot_invariants(factory, registry)


async def test_f4_degraded_add_log_failure_compensates_run(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """start_run 之后 add_log（能力降级日志）失败：同样补偿 run，不泄漏名额。"""
    factory = env["factory"]
    registry: AgentRegistry = env["registry"]
    await env["add_agents"]([("agent_a", ["general_task"], 1)])
    info = await _make_approved_task(factory, [_plan("s1", capability="code_review")])
    task_id = info["task_id"]

    original_add_log = TaskService.add_log

    async def flaky_add_log(self: TaskService, task_id: str, message: str, **kwargs: Any) -> None:
        if "能力降级" in message:
            raise OperationalError("INSERT execution_logs", {}, Exception("log outage"))
        await original_add_log(self, task_id, message, **kwargs)

    monkeypatch.setattr(TaskService, "add_log", flaky_add_log)
    dispatcher = TaskDispatcher()
    await dispatcher.dispatch_orchestrated(task_id)

    async with factory() as session:
        task = await session.get(Task, task_id, populate_existing=True)
        assert task is not None
        assert task.status == TaskStatus.FAILED.value
        runs = (
            await session.scalars(select(AgentRun).where(AgentRun.task_id == task_id))
        ).all()
    assert [r.status for r in runs] == [AgentRunStatus.FAILED.value]
    assert await _agent_active(factory, "agent_a") == 0
    assert registry._agents["agent_a"].active_runs == 0
    await _assert_slot_invariants(factory, registry)


async def test_f4_compensation_failure_leaves_run_for_reconciler(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """补偿本身失败：记录 ERROR，不伪装成功；_fail_task 的取消收尾仍能回收 run 与名额。"""
    factory = env["factory"]
    registry: AgentRegistry = env["registry"]
    await env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    info = await _make_approved_task(factory, [_plan("s1")])
    task_id = info["task_id"]

    def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("simulated start failure")

    original_finish = TaskService.finish_run

    async def failing_finish(
        self: TaskService, run_id: str, result: AgentResult, **kwargs: Any
    ) -> Any:
        if "启动阶段异常" in (result.error or ""):
            raise OperationalError("UPDATE agent_runs", {}, Exception("comp outage"))
        return await original_finish(self, run_id, result, **kwargs)

    monkeypatch.setattr(TaskDispatcher, "_start_active_run", boom)
    monkeypatch.setattr(TaskService, "finish_run", failing_finish)

    caplog.clear()
    with caplog.at_level("ERROR"):
        dispatcher = TaskDispatcher()
        await dispatcher.dispatch_orchestrated(task_id)

    messages = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "启动补偿失败" in messages
    async with factory() as session:
        task = await session.get(Task, task_id, populate_existing=True)
        assert task is not None
        runs = (
            await session.scalars(select(AgentRun).where(AgentRun.task_id == task_id))
        ).all()
    assert task.status == TaskStatus.FAILED.value
    # 补偿失败后交给 _fail_task → cancel_open_runs 收尾该 run（终态 + 名额归还）
    assert [r.status for r in runs] == [AgentRunStatus.CANCELLED.value]
    assert await _agent_active(factory, "agent_a") == 0
    assert registry._agents["agent_a"].active_runs == 0
    await _assert_slot_invariants(factory, registry)


# ----------------------------------------------------------------- F5 恢复决策丢失
async def test_f5_decide_failure_keeps_receipt_recoverable_and_replays_once(
    env: dict[str, Any],
) -> None:
    """finish_run 成功但 decide 写库失败：回执不标 reconciled；恢复后只补一次决策/一次预算。"""
    factory = env["factory"]
    registry: AgentRegistry = env["registry"]
    await env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    env["holder"]["adapter"] = FakeAdapter(
        results=[
            AgentResult(status=AgentRunStatus.COMPLETED, output=GOOD_OUTPUT, exit_code=0),
        ]
    )
    info = await _seed_running_task(factory, [_plan("s1")], crashed={"s1": 1})
    task_id = info["task_id"]
    run_id = info["run_ids"]["s1"]
    await _set_active(factory, registry, "agent_a", 1)
    result_id = "rid_f5_timeout"
    await _accept_timeout_receipt(
        factory, result_id=result_id, run_id=run_id, task_id=task_id
    )

    fault = env["fault"]
    faulty_factory = env["faulty_factory"]
    fault["on"] = True
    fault["seen"] = 0
    fault["skip"] = 1  # 放行顶层的「按 result_id 查意图」，让 decide 的查询失败
    fault["predicate"] = lambda sql: "FROM agent_retry_intents" in sql
    ok = await reconcile_receipt(result_id, session_factory=faulty_factory)
    assert ok is False

    # run 已被 finish_run 收成 timeout；receipt 保持未收尾，带 reconcile_error；无意图、预算未扣
    assert await _run_status(factory, run_id) == AgentRunStatus.TIMEOUT.value
    async with factory() as session:
        receipt = await session.get(
            AgentResultReceipt, result_id, populate_existing=True
        )
        assert receipt is not None
        assert receipt.reconciled_at is None
        assert receipt.reconcile_error and (
            "恢复失败" in receipt.reconcile_error
            or "重试决策失败" in receipt.reconcile_error
        )
        task = await session.get(Task, task_id, populate_existing=True)
        assert task is not None
        assert task.status == TaskStatus.RUNNING.value
        assert int(task.retry_count or 0) == 0
        intents = (await session.scalars(select(AgentRetryIntent))).all()
        assert intents == []
    assert await _agent_active(factory, "agent_a") == 0
    assert registry._agents["agent_a"].active_runs == 0

    # 数据库恢复：下一轮对账重放（run 已终态走 F5 补决策路径）
    fault["on"] = False
    ok2 = await reconcile_receipt(result_id, session_factory=faulty_factory)
    assert ok2 is True
    async with factory() as session:
        receipt = await session.get(
            AgentResultReceipt, result_id, populate_existing=True
        )
        assert receipt is not None
        # 意图已持久化（pending），回执保持未收尾等意图生命周期结束
        assert receipt.reconciled_at is None
        intents = (await session.scalars(select(AgentRetryIntent))).all()
        task = await session.get(Task, task_id, populate_existing=True)
        assert task is not None
    assert len(intents) == 1
    assert intents[0].status == "pending"
    assert intents[0].result_id == result_id
    assert int(intents[0].attempt) == 2
    assert int(task.retry_count or 0) == 1

    # 重复对账不能重复扣预算/建第二条意图
    await reconcile_pending_receipts(faulty_factory)
    async with factory() as session:
        intents_again = (await session.scalars(select(AgentRetryIntent))).all()
        task_again = await session.get(Task, task_id, populate_existing=True)
        assert task_again is not None
    assert len(intents_again) == 1
    assert int(task_again.retry_count or 0) == 1

    # 租约过期 → Reconciler 接管 → 重试 run 完成 → 任务 succeeded
    await _expire_lease(factory, task_id)
    reconciler = TaskReconciler(session_factory=factory)
    recovered = await reconciler.run_once()
    assert recovered == [task_id]
    await _drain(timeout=20.0)

    async with factory() as session:
        final_task = await session.get(Task, task_id, populate_existing=True)
        assert final_task is not None
        assert final_task.status == TaskStatus.SUCCEEDED.value
        final_intents = (await session.scalars(select(AgentRetryIntent))).all()
        final_runs = (
            await session.scalars(
                select(AgentRun).where(AgentRun.subtask_id == info["subtask_ids"]["s1"])
            )
        ).all()
        final_receipt = await session.get(
            AgentResultReceipt, result_id, populate_existing=True
        )
        assert final_receipt is not None
    assert final_intents[0].status == "done"
    assert int(final_task.retry_count or 0) == 1
    assert sorted(int(r.attempt) for r in final_runs) == [1, 2]
    assert final_receipt.reconciled_at is not None
    assert await _agent_active(factory, "agent_a") == 0
    assert registry._agents["agent_a"].active_runs == 0
    await _assert_slot_invariants(factory, registry)


# ----------------------------------------------------------------- 联合回归
async def test_joint_f1_f3_concurrent_finish_and_cancel(
    env: dict[str, Any],
) -> None:
    """F1 并发 finish_run + F3 cancel_open_runs 同时归还同一 Agent 的名额：各还一次，DB/内存一致。"""
    factory = env["factory"]
    registry: AgentRegistry = env["registry"]
    await env["add_agents"]([("agent_a", ["code_analysis"], 3)])
    info_a = await _make_approved_task(factory, [_plan("s1")])
    info_b = await _make_approved_task(factory, [_plan("s2")])
    run_ids: dict[str, str] = {}
    async with factory() as session:
        service = TaskService(session)
        for key, info, sid in (("a", info_a, "s1"), ("b", info_b, "s2")):
            st_id = info["subtask_ids"][sid]
            await service.transition_subtask(st_id, SubtaskStatus.READY)
            await service.transition_subtask(st_id, SubtaskStatus.ASSIGNED)
            run = await service.start_run(st_id, "agent_a", 1)
            assert run is not None
            run_ids[key] = run.id
    await _set_active(factory, registry, "agent_a", 2)

    gate = _ReadGate(2)
    released: list[str] = []

    def cb(agent_id: str) -> None:
        released.append(agent_id)
        registry.note_run_finished(agent_id)

    async def finish_a() -> Any:
        async with _GateCtx(factory(), gate) as gated:
            return await TaskService(gated).finish_run(
                run_ids["a"],
                AgentResult(status=AgentRunStatus.COMPLETED, output=GOOD_OUTPUT, exit_code=0),
                on_slot_released=cb,
            )

    async def cancel_b() -> int:
        async with factory() as session:
            return await TaskService(session).cancel_open_runs(
                info_b["task_id"], error="联合回归取消", on_slot_released=cb
            )

    results = await asyncio.gather(finish_a(), finish_a(), cancel_b())
    assert results[2] == 1
    assert await _run_status(factory, run_ids["a"]) == AgentRunStatus.COMPLETED.value
    assert await _run_status(factory, run_ids["b"]) == AgentRunStatus.CANCELLED.value
    assert await _agent_active(factory, "agent_a") == 0
    assert registry._agents["agent_a"].active_runs == 0
    # 两个 run 各只归还一次（共 2 次回调）：并发 finish 的第二次不能重复扣
    assert len(released) == 2, released
    assert await _audit_count(factory, info_a["task_id"], run_ids["a"]) == 1
    await _assert_slot_invariants(factory, registry)


async def test_joint_f2_f4_launch_failure_and_retry_audit_failure(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """F4 启动失败补偿 + F2 审计失败重试共存：名额与内存最终一致，无孤儿 running run。"""
    factory = env["factory"]
    registry: AgentRegistry = env["registry"]
    await env["add_agents"]([("agent_a", ["code_analysis"], 2)])
    from agent.services.dispatcher import _TRANSPORT_ERROR_MARKERS

    marker = next(iter(_TRANSPORT_ERROR_MARKERS))
    env["holder"]["adapter"] = FakeAdapter(
        results=[
            AgentResult(
                status=AgentRunStatus.FAILED, output="", error=f"连接失败：{marker}"
            ),
            AgentResult(status=AgentRunStatus.COMPLETED, output=GOOD_OUTPUT, exit_code=0),
        ]
    )
    info = await _make_approved_task(factory, [_plan("s1"), _plan("s2")])
    task_id = info["task_id"]

    async def boom_audit(*args: Any, **kwargs: Any) -> None:
        raise OperationalError("INSERT execution_logs", {}, Exception("audit outage"))

    monkeypatch.setattr(TaskDispatcher, "_record_retry", boom_audit)

    original_start = TaskDispatcher._start_active_run
    failed_once = {"done": False}

    def flaky_start(self: TaskDispatcher, **kwargs: Any) -> None:
        if not failed_once["done"] and kwargs.get("attempt") == 1:
            failed_once["done"] = True
            raise RuntimeError("simulated launch failure")
        original_start(self, **kwargs)

    monkeypatch.setattr(TaskDispatcher, "_start_active_run", flaky_start)

    dispatcher = TaskDispatcher()
    await dispatcher.dispatch_orchestrated(task_id)

    async with factory() as session:
        task = await session.get(Task, task_id, populate_existing=True)
        assert task is not None
        runs = (
            await session.scalars(
                select(AgentRun).where(AgentRun.task_id == task_id).order_by(AgentRun.id)
            )
        ).all()
    assert task.status == TaskStatus.FAILED.value
    # 失败的那次 run 被 F4 补偿成 failed，没有遗留 running/pending
    assert all(
        r.status != AgentRunStatus.RUNNING.value and r.status != AgentRunStatus.PENDING.value
        for r in runs
    )
    assert await _agent_active(factory, "agent_a") == 0
    assert registry._agents["agent_a"].active_runs == 0
    await _assert_slot_invariants(factory, registry)


async def test_joint_f3_f4_cancel_after_launch_failure_keeps_counts(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """F4 启动失败补偿后再走 F3 取消：不得重复归还，DB/内存一致。"""
    factory = env["factory"]
    registry: AgentRegistry = env["registry"]
    await env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    info = await _make_approved_task(factory, [_plan("s1")])
    task_id = info["task_id"]

    def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("simulated start failure")

    monkeypatch.setattr(TaskDispatcher, "_start_active_run", boom)
    dispatcher = TaskDispatcher()
    await dispatcher.dispatch_orchestrated(task_id)

    async with factory() as session:
        cancelled = await TaskService(session).cancel_open_runs(
            task_id, on_slot_released=registry.note_run_finished
        )
    assert cancelled == 0
    assert await _agent_active(factory, "agent_a") == 0
    assert registry._agents["agent_a"].active_runs == 0
    await _assert_slot_invariants(factory, registry)


async def test_joint_f5_repeated_reconciler_recovery(
    env: dict[str, Any],
) -> None:
    """F5 回执恢复 + 重复 Reconciler 扫描：意图/预算/终态各只产生一次。"""
    factory = env["factory"]
    registry: AgentRegistry = env["registry"]
    await env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    env["holder"]["adapter"] = FakeAdapter(
        results=[
            AgentResult(status=AgentRunStatus.COMPLETED, output=GOOD_OUTPUT, exit_code=0),
        ]
    )
    info = await _seed_running_task(factory, [_plan("s1")], crashed={"s1": 1})
    task_id = info["task_id"]
    run_id = info["run_ids"]["s1"]
    await _set_active(factory, registry, "agent_a", 1)
    result_id = "rid_f5_joint"
    await _accept_timeout_receipt(
        factory, result_id=result_id, run_id=run_id, task_id=task_id
    )
    await reconcile_pending_receipts(factory)
    await _expire_lease(factory, task_id)

    reconciler = TaskReconciler(session_factory=factory)
    first = await reconciler.run_once()
    assert first == [task_id]
    await _drain(timeout=20.0)
    # 再次扫描 + 重复对账：不能重复创建 run / 意图 / 扣预算
    second = await reconciler.run_once()
    assert second == []
    await reconcile_pending_receipts(factory)

    async with factory() as session:
        task = await session.get(Task, task_id, populate_existing=True)
        assert task is not None
        assert task.status == TaskStatus.SUCCEEDED.value
        assert int(task.retry_count or 0) == 1
        intents = (await session.scalars(select(AgentRetryIntent))).all()
        runs = (
            await session.scalars(
                select(AgentRun).where(AgentRun.subtask_id == info["subtask_ids"]["s1"])
            )
        ).all()
    assert len(intents) == 1 and intents[0].status == "done"
    assert sorted(int(r.attempt) for r in runs) == [1, 2]
    assert await _agent_active(factory, "agent_a") == 0
    assert registry._agents["agent_a"].active_runs == 0
    await _assert_slot_invariants(factory, registry)


async def test_joint_all_invariants_after_mixed_failures(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """F1–F5 混合场景结束后：DB active_runs == 活动 run 数，registry == DB，无重复扣减。"""
    factory = env["factory"]
    registry: AgentRegistry = env["registry"]
    await env["add_agents"]([("agent_a", ["code_analysis"], 4)])
    info = await _seed_running_task(
        factory, [_plan("s1"), _plan("s2"), _plan("s3")], crashed={"s1": 1, "s2": 1}
    )
    task_id = info["task_id"]
    await _set_active(factory, registry, "agent_a", 2)

    # F1：并发 finish 同一 run（含一个重复）
    gate = _ReadGate(2)
    mk = lambda: AgentResult(status=AgentRunStatus.FAILED, output="", error="连接失败：connection reset")  # noqa: E731

    async def dup_finish() -> Any:
        async with _GateCtx(factory(), gate) as gated:
            return await TaskService(gated).finish_run(
                info["run_ids"]["s1"], mk(), on_slot_released=registry.note_run_finished
            )

    await asyncio.gather(dup_finish(), dup_finish())

    # F3：取消剩余 open run（s2 的 run）
    async with factory() as session:
        cancelled = await TaskService(session).cancel_open_runs(
            task_id, on_slot_released=registry.note_run_finished
        )
    assert cancelled == 1
    assert await _agent_active(factory, "agent_a") == 0
    assert registry._agents["agent_a"].active_runs == 0

    # F4：再派发一个新任务且启动失败 → 补偿后名额仍为 0、无孤儿 run
    info_d = await _make_approved_task(factory, [_plan("s4")])
    def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("simulated start failure")

    monkeypatch.setattr(TaskDispatcher, "_start_active_run", boom)
    await TaskDispatcher().dispatch_orchestrated(info_d["task_id"])
    async with factory() as session:
        failed_task = await session.get(Task, info_d["task_id"], populate_existing=True)
        assert failed_task is not None
        assert failed_task.status == TaskStatus.FAILED.value
        runs_d = (
            await session.scalars(
                select(AgentRun).where(AgentRun.task_id == info_d["task_id"])
            )
        ).all()
    assert [r.status for r in runs_d] == [AgentRunStatus.FAILED.value]
    assert await _agent_active(factory, "agent_a") == 0
    assert registry._agents["agent_a"].active_runs == 0
    await _assert_slot_invariants(factory, registry)
