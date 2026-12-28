"""多 Agent Dispatcher 单元测试。

全部使用 FakeAdapter（monkeypatch build_adapter）+ 临时 SQLite，
不启动真实 Agent 子进程、不打真实 API。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agent.agents.base import AgentResult
from agent.agents.registry import AgentRegistry
from agent.db.models import Agent, AgentRun, Base
from agent.schemas.enums import (
    AgentRunStatus,
    AgentStatus,
    ApprovalDecision,
    SubtaskStatus,
    TaskStatus,
)
from agent.schemas.task import SubtaskPlan
from agent.services.dispatcher import (
    _active_runs,
    _cancel_last_attempts,
    _cancel_locks,
    _cancel_requested_tasks,
    derive_permissions,
    dispatcher,
)
from agent.services.task_service import TaskService
from tests.fakes.fake_adapter import FakeAdapter

pytestmark = pytest.mark.anyio


@pytest.fixture
async def dispatch_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[dict[str, Any]]:
    """独立 SQLite + 独立注册表 + 可替换的 FakeAdapter。"""
    monkeypatch.setenv("ORCHESTRATOR_MODE", "agents")

    from agent.config.settings import get_settings

    get_settings.cache_clear()

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'dispatch.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    registry = AgentRegistry(session_factory=factory)
    holder: dict[str, FakeAdapter] = {"adapter": FakeAdapter()}

    monkeypatch.setattr(
        "agent.services.dispatcher.get_session_factory", lambda: factory
    )
    # 汇总/看门狗各自按模块导入 session 工厂，必须一起指到测试库
    monkeypatch.setattr(
        "agent.services.result_service.get_session_factory", lambda: factory
    )
    monkeypatch.setattr(
        "agent.services.monitor.get_session_factory", lambda: factory
    )
    monkeypatch.setattr("agent.services.dispatcher.agent_registry", registry)
    monkeypatch.setattr(
        "agent.services.dispatcher.build_adapter",
        lambda record: holder["adapter"],
    )
    # 测试绝不打真实模型：让汇总走代码兜底（兜底报告含「全部成功」等结论）
    def _no_real_llm(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("测试禁用真实模型调用")

    monkeypatch.setattr("agent.workflow.aggregator.build_llm", _no_real_llm)

    from agent.services.monitor import task_event_bus

    task_event_bus.reset()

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

    async def add_raw_agents(rows: list[dict[str, Any]]) -> None:
        """按字段插入 Agent（需要 host 类型等特殊配置时用）。"""
        async with factory() as session:
            for row in rows:
                session.add(
                    Agent(
                        id=str(row["id"]),
                        name=str(row["id"]),
                        adapter_type=str(row.get("adapter_type", "cli")),
                        capabilities=list(row["capabilities"]),
                        config=dict(row.get("config") or {}),
                        enabled=bool(row.get("enabled", True)),
                        status=str(row.get("status", AgentStatus.ONLINE.value)),
                        max_concurrency=int(row.get("max_concurrency", 1)),
                        timeout_seconds=int(row.get("timeout_seconds", 60)),
                        permission_ceiling=dict(row.get("permission_ceiling") or {}),
                    )
                )
            await session.commit()
        await registry.load_from_db()

    _active_runs.clear()
    _cancel_requested_tasks.clear()
    _cancel_last_attempts.clear()
    _cancel_locks.clear()
    yield {
        "factory": factory,
        "registry": registry,
        "holder": holder,
        "add_agents": add_agents,
        "add_raw_agents": add_raw_agents,
    }

    _active_runs.clear()
    _cancel_requested_tasks.clear()
    _cancel_last_attempts.clear()
    _cancel_locks.clear()
    from agent.services.monitor import task_event_bus

    task_event_bus.reset()
    await engine.dispose()
    get_settings.cache_clear()


async def _make_task(
    factory: async_sessionmaker[AsyncSession],
    plans: list[SubtaskPlan],
    *,
    approve: bool = True,
    working_directory: str | None = None,
) -> str:
    """建会话 + 任务 + 子任务，并按需写一条计划级审批。"""
    async with factory() as session:
        service = TaskService(session)
        conversation = await service.create_conversation("调度测试")
        task = await service.create_task(
            "请完成目标",
            conversation.id,
            working_directory=working_directory,
        )
        await service.mark_planning(task)
        await service.store_subtasks(task.id, plans)
        if approve:
            await service.record_approval(task, ApprovalDecision.APPROVE)
        return task.id


async def _read(
    factory: async_sessionmaker[AsyncSession], task_id: str
) -> tuple[Any, list[Any]]:
    """读任务与子任务（新会话，避免拿到调度器会话里的旧对象）。"""
    async with factory() as session:
        service = TaskService(session)
        task = await service.get_task(task_id)
        subtasks = await service.list_subtasks(task_id)
        return task, subtasks


async def _runs(
    factory: async_sessionmaker[AsyncSession], task_id: str
) -> list[AgentRun]:
    """按 attempt 读运行记录。"""
    async with factory() as session:
        rows = await session.scalars(
            select(AgentRun)
            .where(AgentRun.task_id == task_id)
            .order_by(AgentRun.attempt)
        )
        return list(rows.all())


def _plan(
    sid: str,
    capability: str,
    *,
    depends_on: list[str] | None = None,
    requires_approval: bool = False,
) -> SubtaskPlan:
    """构造子任务计划。"""
    return SubtaskPlan(
        id=sid,
        title=sid,
        description=f"执行 {sid}",
        capability=capability,
        depends_on=depends_on or [],
        requires_approval=requires_approval,
    )


def test_derive_permissions_matrix() -> None:
    """纯函数矩阵：能力决定默认权限，已批准的审批子任务两项都放行。"""
    assert derive_permissions(
        "code_testing", requires_approval=False, approved=False
    ) == (False, True)
    assert derive_permissions(
        "code_edit", requires_approval=False, approved=False
    ) == (True, True)
    assert derive_permissions(
        "code_review", requires_approval=False, approved=False
    ) == (False, False)
    # 审批状态不再扩张权限；权限只由 capability 和 Agent ceiling 决定。
    assert derive_permissions(
        "code_review", requires_approval=True, approved=True
    ) == (False, False)
    assert derive_permissions(
        "code_review", requires_approval=True, approved=False
    ) == (False, False)


async def test_single_subtask_success(dispatch_env: dict[str, Any]) -> None:
    """单子任务成功 → 子任务 completed、任务 succeeded、有汇总摘要。"""
    await dispatch_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    task_id = await _make_task(
        dispatch_env["factory"], [_plan("s1", "code_analysis")]
    )

    await dispatcher.dispatch_orchestrated(task_id)

    task, subtasks = await _read(dispatch_env["factory"], task_id)
    runs = await _runs(dispatch_env["factory"], task_id)
    assert task.status == "succeeded"
    assert [row.status for row in subtasks] == ["completed"]
    assert [row.status for row in runs] == ["completed"]
    assert runs[0].attempt == 1
    assert task.aggregate["completed_count"] == 1
    assert "全部成功" in (task.result_summary or "")


async def test_request_uses_task_working_directory(
    dispatch_env: dict[str, Any], tmp_path: Path
) -> None:
    """调度器把 task.working_directory 原样透传给 AgentRequest。"""
    adapter = FakeAdapter()
    dispatch_env["holder"]["adapter"] = adapter
    await dispatch_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    workdir = tmp_path / "repo"
    workdir.mkdir()
    task_id = await _make_task(
        dispatch_env["factory"],
        [_plan("s1", "code_analysis")],
        working_directory=str(workdir),
    )

    await dispatcher.dispatch_orchestrated(task_id)

    assert adapter.calls, "适配器必须被调用"
    assert adapter.calls[0].working_directory == str(workdir)


async def test_allow_writes_follows_capability(
    dispatch_env: dict[str, Any],
) -> None:
    """可写能力 → allow_writes=True；只读能力 → False。"""
    adapter = FakeAdapter()
    dispatch_env["holder"]["adapter"] = adapter
    await dispatch_env["add_agents"](
        [("agent_a", ["code_edit", "code_review"], 1)]
    )
    task_id = await _make_task(
        dispatch_env["factory"],
        [
            _plan("s1", "code_edit"),
            _plan("s2", "code_review", depends_on=["s1"]),
        ],
    )

    await dispatcher.dispatch_orchestrated(task_id)

    flags = {call.capability: call.context["allow_writes"] for call in adapter.calls}
    assert flags == {"code_edit": True, "code_review": False}


async def test_allow_bash_follows_capability(
    dispatch_env: dict[str, Any],
) -> None:
    """code_testing 只给命令权限；code_edit 两者都给；code_review 都不给。"""
    adapter = FakeAdapter()
    dispatch_env["holder"]["adapter"] = adapter
    await dispatch_env["add_agents"](
        [("agent_a", ["code_testing", "code_edit", "code_review"], 1)]
    )
    task_id = await _make_task(
        dispatch_env["factory"],
        [
            _plan("s1", "code_testing"),
            _plan("s2", "code_edit", depends_on=["s1"]),
            _plan("s3", "code_review", depends_on=["s2"]),
        ],
    )

    await dispatcher.dispatch_orchestrated(task_id)

    flags = {
        call.capability: (call.context["allow_writes"], call.context["allow_bash"])
        for call in adapter.calls
    }
    assert flags == {
        "code_testing": (False, True),
        "code_edit": (True, True),
        "code_review": (False, False),
    }


async def test_server_marked_high_risk_subtask_pauses_until_approved(
    dispatch_env: dict[str, Any],
) -> None:
    """服务端标记的高风险子任务必须暂停；批准不扩大能力权限。"""
    adapter = FakeAdapter()
    dispatch_env["holder"]["adapter"] = adapter
    await dispatch_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    task_id = await _make_task(
        dispatch_env["factory"],
        [_plan("s1", "code_analysis", requires_approval=True)],
    )

    await dispatcher.dispatch_orchestrated(task_id)

    task, subtasks = await _read(dispatch_env["factory"], task_id)
    assert task.status == TaskStatus.AWAITING_APPROVAL.value
    assert task.lease_owner is None
    assert task.lease_expires_at is None
    assert subtasks[0].status == "pending"
    assert subtasks[0].requires_approval is True
    assert subtasks[0].approved_at is None
    assert adapter.calls == []

    async with dispatch_env["factory"]() as session:
        service = TaskService(session)
        approved = await service.approve_subtask(subtasks[0].id)
        assert approved is not None
        assert await service.resume_after_subtask_approvals(task_id)

    await dispatcher.dispatch_orchestrated(task_id)

    task, subtasks = await _read(dispatch_env["factory"], task_id)
    assert task.status == "succeeded"
    assert subtasks[0].status == "completed"
    assert subtasks[0].requires_approval is True
    assert subtasks[0].approved_at is not None
    assert len(adapter.calls) == 1
    assert adapter.calls[0].context["allow_writes"] is False
    assert adapter.calls[0].context["allow_bash"] is False

async def test_approval_resume_never_overwrites_concurrent_cancellation(
    dispatch_env: dict[str, Any],
) -> None:
    """批准请求与取消并发时，恢复条件更新不能把 cancelling 改回 approved。"""
    await dispatch_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    task_id = await _make_task(
        dispatch_env["factory"],
        [_plan("s1", "code_analysis", requires_approval=True)],
    )
    await dispatcher.dispatch_orchestrated(task_id)

    async with dispatch_env["factory"]() as session:
        service = TaskService(session)
        subtask = (await service.list_subtasks(task_id))[0]
        approved = await service.approve_subtask(subtask.id)
        assert approved is not None
        task = await service.get_task(task_id)
        assert task is not None
        await service.transition(task, TaskStatus.CANCELLING)

        resumed = await service.resume_after_subtask_approvals(task_id)

        assert resumed is False
        task = await service.get_task(task_id)
        assert task is not None
        assert task.status == TaskStatus.CANCELLING.value





async def test_late_task_approval_cannot_resurrect_cancelled_task(
    dispatch_env: dict[str, Any],
) -> None:
    """审批请求持有旧快照时，取消提交后迟到审批必须输给数据库 CAS。"""
    task_id = await _make_task(
        dispatch_env["factory"],
        [_plan("s1", "code_analysis")],
        approve=False,
    )
    async with dispatch_env["factory"]() as setup_session:
        setup = TaskService(setup_session)
        task = await setup.get_task(task_id)
        assert task is not None
        await setup.transition(task, TaskStatus.AWAITING_APPROVAL)

    async with dispatch_env["factory"]() as stale_session:
        stale_service = TaskService(stale_session)
        stale_task = await stale_service.get_task(task_id)
        assert stale_task is not None
        assert stale_task.status == TaskStatus.AWAITING_APPROVAL.value
        await stale_session.commit()  # release the read transaction; keep the stale ORM snapshot

        async with dispatch_env["factory"]() as cancel_session:
            cancel_service = TaskService(cancel_session)
            cancel_task = await cancel_service.get_task(task_id)
            assert cancel_task is not None
            await cancel_service.transition(cancel_task, TaskStatus.CANCELLING)
            await cancel_service.transition(cancel_task, TaskStatus.CANCELLED)

        with pytest.raises(ValueError, match="已不能审批"):
            await stale_service.record_approval(
                stale_task, ApprovalDecision.APPROVE, comment="迟到批准"
            )

    task, _ = await _read(dispatch_env["factory"], task_id)
    assert task.status == TaskStatus.CANCELLED.value


async def test_stale_automatic_approval_cannot_resurrect_cancelled_planning_task(
    dispatch_env: dict[str, Any],
) -> None:
    """规划阶段的自动批准同样必须 CAS，不能覆盖并发取消。"""
    task_id = await _make_task(
        dispatch_env["factory"],
        [_plan("s1", "code_analysis")],
        approve=False,
    )
    async with dispatch_env["factory"]() as stale_session:
        stale_service = TaskService(stale_session)
        stale_task = await stale_service.get_task(task_id)
        assert stale_task is not None
        assert stale_task.status == TaskStatus.PLANNING.value
        await stale_session.commit()

        async with dispatch_env["factory"]() as cancel_session:
            cancel_service = TaskService(cancel_session)
            cancel_task = await cancel_service.get_task(task_id)
            assert cancel_task is not None
            await cancel_service.transition(cancel_task, TaskStatus.CANCELLING)
            await cancel_service.transition(cancel_task, TaskStatus.CANCELLED)

        with pytest.raises(ValueError, match="已不能审批"):
            await stale_service.record_approval(
                stale_task, ApprovalDecision.APPROVE, comment="迟到的自动批准"
            )

    task, _ = await _read(dispatch_env["factory"], task_id)
    assert task.status == TaskStatus.CANCELLED.value


async def test_approval_pause_cas_cannot_overwrite_concurrent_cancellation(
    dispatch_env: dict[str, Any],
) -> None:
    """调度器持有 RUNNING 快照时，取消先提交则暂停 CAS 必须失败。"""
    task_id = await _make_task(
        dispatch_env["factory"],
        [_plan("s1", "code_analysis")],
    )
    async with dispatch_env["factory"]() as claim_session:
        claim_service = TaskService(claim_session)
        task = await claim_service.get_task(task_id)
        assert task is not None
        assert await claim_service.claim_for_dispatch(task)

    async with dispatch_env["factory"]() as stale_session:
        stale_service = TaskService(stale_session)
        stale_task = await stale_service.get_task(task_id)
        assert stale_task is not None
        assert stale_task.status == TaskStatus.RUNNING.value
        await stale_session.commit()  # release the read transaction; keep the stale ORM snapshot

        async with dispatch_env["factory"]() as cancel_session:
            cancel_service = TaskService(cancel_session)
            cancel_task = await cancel_service.get_task(task_id)
            assert cancel_task is not None
            await cancel_service.transition(cancel_task, TaskStatus.CANCELLING)

        assert await stale_service.pause_for_subtask_approval(stale_task) is False
        assert stale_task.status == TaskStatus.CANCELLING.value

    task, _ = await _read(dispatch_env["factory"], task_id)
    assert task.status == TaskStatus.CANCELLING.value


async def test_start_run_rejects_unapproved_subtask_at_database_boundary(
    dispatch_env: dict[str, Any],
) -> None:
    """即使调用方绕过 ready_subtasks，数据库抢占也不能启动未审批子任务。"""
    task_id = await _make_task(
        dispatch_env["factory"],
        [_plan("s1", "code_edit", requires_approval=True)],
    )

    async with dispatch_env["factory"]() as session:
        service = TaskService(session)
        task = await service.get_task(task_id)
        assert task is not None
        assert await service.claim_for_dispatch(task)
        subtask = (await service.list_subtasks(task_id))[0]
        await service.transition_subtask(subtask.id, SubtaskStatus.READY)
        await service.transition_subtask(subtask.id, SubtaskStatus.ASSIGNED)

        run = await service.start_run(subtask.id, "agent_a", 1)

        assert run is None
        refreshed = await service.get_subtask(subtask.id)
        assert refreshed is not None
        assert refreshed.status == SubtaskStatus.ASSIGNED.value
        assert refreshed.approved_at is None


async def test_start_run_rejects_parent_paused_for_approval(
    dispatch_env: dict[str, Any],
) -> None:
    """父任务进入 awaiting_approval 后，旧调度快照不能再创建 AgentRun。"""
    task_id = await _make_task(
        dispatch_env["factory"],
        [_plan("s1", "code_edit", requires_approval=False)],
    )

    async with dispatch_env["factory"]() as session:
        service = TaskService(session)
        task = await service.get_task(task_id)
        assert task is not None
        assert await service.claim_for_dispatch(task)
        await service.transition(task, TaskStatus.AWAITING_APPROVAL)
        subtask = (await service.list_subtasks(task_id))[0]
        await service.transition_subtask(subtask.id, SubtaskStatus.READY)
        await service.transition_subtask(subtask.id, SubtaskStatus.ASSIGNED)

        run = await service.start_run(subtask.id, "agent_a", 1)

        assert run is None
        refreshed = await service.get_subtask(subtask.id)
        assert refreshed is not None
        assert refreshed.status == SubtaskStatus.ASSIGNED.value


async def test_approve_subtask_rejects_when_parent_is_not_waiting(
    dispatch_env: dict[str, Any],
) -> None:
    """子任务审批不能在父任务仍处于 approved 时提前写入授权。"""
    task_id = await _make_task(
        dispatch_env["factory"],
        [_plan("s1", "code_edit", requires_approval=True)],
    )

    async with dispatch_env["factory"]() as session:
        service = TaskService(session)
        subtask = (await service.list_subtasks(task_id))[0]
        subtask_id = subtask.id

        approved = await service.approve_subtask(subtask_id)

        assert approved is None
        refreshed = await service.get_subtask(subtask_id)
        assert refreshed is not None
        assert refreshed.approved_at is None


async def test_host_agent_without_executor_reports_reason(
    dispatch_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """host Agent 存在但执行器不在线：子任务失败信息给出可操作原因。"""
    from agent.services import registry as device_registry_module

    monkeypatch.setattr(device_registry_module.registry, "list", lambda: [])
    await dispatch_env["add_raw_agents"](
        [
            {
                "id": "mac_host",
                "adapter_type": "host",
                "capabilities": ["file_operations"],
            }
        ]
    )
    task_id = await _make_task(
        dispatch_env["factory"], [_plan("s1", "file_operations")]
    )

    await dispatcher.dispatch_orchestrated(task_id)

    task, subtasks = await _read(dispatch_env["factory"], task_id)
    assert task.status == "failed"
    assert subtasks[0].status == "failed"
    error = subtasks[0].error or ""
    assert "无可用 Agent 能处理 capability=file_operations" in error
    assert "Agent Host 未连接" in error
    assert "xiaoxiao-executor" in error


async def test_serial_dependency_runs_in_order(dispatch_env: dict[str, Any]) -> None:
    """s2 依赖 s1：s1 完成后才派 s2。"""
    adapter = FakeAdapter(delay=0.02)
    dispatch_env["holder"]["adapter"] = adapter
    await dispatch_env["add_agents"]([("agent_a", ["code_analysis", "code_edit"], 1)])
    task_id = await _make_task(
        dispatch_env["factory"],
        [
            _plan("s1", "code_analysis"),
            _plan("s2", "code_edit", depends_on=["s1"]),
        ],
    )

    await dispatcher.dispatch_orchestrated(task_id)

    task, subtasks = await _read(dispatch_env["factory"], task_id)
    assert task.status == "succeeded"
    assert [row.status for row in subtasks] == ["completed", "completed"]
    assert [call.capability for call in adapter.calls] == ["code_analysis", "code_edit"]


async def test_two_ready_subtasks_run_in_parallel(
    dispatch_env: dict[str, Any],
) -> None:
    """两个无依赖子任务在并发上限内同时跑。"""
    adapter = FakeAdapter(delay=0.2)
    dispatch_env["holder"]["adapter"] = adapter
    await dispatch_env["add_agents"]([("agent_a", ["code_analysis"], 2)])
    task_id = await _make_task(
        dispatch_env["factory"],
        [_plan("s1", "code_analysis"), _plan("s2", "code_analysis")],
    )

    await dispatcher.dispatch_orchestrated(task_id)

    task, subtasks = await _read(dispatch_env["factory"], task_id)
    assert task.status == "succeeded"
    assert all(row.status == "completed" for row in subtasks)
    assert adapter.max_active == 2, "两个子任务应该重叠执行"


async def test_dependency_failure_blocks_downstream(
    dispatch_env: dict[str, Any],
) -> None:
    """上游失败 → 下游 blocked，任务 failed。"""
    adapter = FakeAdapter(
        results=[AgentResult(status=AgentRunStatus.FAILED, output="", error="业务失败")]
    )
    dispatch_env["holder"]["adapter"] = adapter
    await dispatch_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    task_id = await _make_task(
        dispatch_env["factory"],
        [
            _plan("s1", "code_analysis"),
            _plan("s2", "code_analysis", depends_on=["s1"]),
        ],
    )

    await dispatcher.dispatch_orchestrated(task_id)

    task, subtasks = await _read(dispatch_env["factory"], task_id)
    assert task.status == "failed"
    assert [row.status for row in subtasks] == ["failed", "blocked"]
    assert subtasks[1].error is not None and "依赖" in subtasks[1].error
    assert len(await _runs(dispatch_env["factory"], task_id)) == 1


async def test_no_available_agent_fails_subtask(
    dispatch_env: dict[str, Any],
) -> None:
    """没有 Agent 支持该能力 → 子任务 failed，错误信息说清楚能力名。"""
    await dispatch_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    task_id = await _make_task(
        dispatch_env["factory"], [_plan("s1", "magic_capability")]
    )

    await dispatcher.dispatch_orchestrated(task_id)

    task, subtasks = await _read(dispatch_env["factory"], task_id)
    assert task.status == "failed"
    assert subtasks[0].status == "failed"
    assert "无可用 Agent 能处理 capability=magic_capability" in (
        subtasks[0].error or ""
    )


async def test_timeout_retries_as_new_run(dispatch_env: dict[str, Any]) -> None:
    """超时 → 按 step_max_retries 生成新 run，第二次成功。"""
    adapter = FakeAdapter(
        results=[
            AgentResult(status=AgentRunStatus.TIMEOUT, output="", error="执行超时"),
            AgentResult(status=AgentRunStatus.COMPLETED, output="第二次成功", exit_code=0),
        ]
    )
    dispatch_env["holder"]["adapter"] = adapter
    await dispatch_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    task_id = await _make_task(
        dispatch_env["factory"], [_plan("s1", "code_analysis")]
    )

    await dispatcher.dispatch_orchestrated(task_id)

    task, subtasks = await _read(dispatch_env["factory"], task_id)
    runs = await _runs(dispatch_env["factory"], task_id)
    assert task.status == "succeeded"
    assert subtasks[0].status == "completed"
    assert [run.attempt for run in runs] == [1, 2]
    assert [run.status for run in runs] == ["timeout", "completed"]


async def test_reroute_when_no_side_effects(dispatch_env: dict[str, Any]) -> None:
    """超时且无产物 → 换一个 Agent 重试。"""
    adapter = FakeAdapter(
        results=[
            AgentResult(status=AgentRunStatus.TIMEOUT, output="", artifacts=[]),
            AgentResult(status=AgentRunStatus.COMPLETED, output="换人成功", exit_code=0),
        ]
    )
    dispatch_env["holder"]["adapter"] = adapter
    await dispatch_env["add_agents"](
        [
            ("agent_a", ["code_analysis"], 1),
            ("agent_b", ["code_analysis"], 1),
        ]
    )
    task_id = await _make_task(
        dispatch_env["factory"], [_plan("s1", "code_analysis")]
    )

    await dispatcher.dispatch_orchestrated(task_id)

    task, subtasks = await _read(dispatch_env["factory"], task_id)
    assert task.status == "succeeded"
    assert subtasks[0].status == "completed"
    assert [call.agent_id for call in adapter.calls] == ["agent_a", "agent_b"]


async def test_ordinary_subtask_without_approval_runs_automatically(
    dispatch_env: dict[str, Any],
) -> None:
    """普通子任务不需要审批，仍保持自动执行。"""
    await dispatch_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    task_id = await _make_task(
        dispatch_env["factory"],
        [_plan("s1", "code_analysis", requires_approval=False)],
    )

    await dispatcher.dispatch_orchestrated(task_id)

    task, subtasks = await _read(dispatch_env["factory"], task_id)
    assert task.status == "succeeded"
    assert subtasks[0].status == "completed"
    assert subtasks[0].requires_approval is False
    assert dispatch_env["holder"]["adapter"].calls


async def test_multiple_high_risk_subtasks_wait_for_each_approval(
    dispatch_env: dict[str, Any],
) -> None:
    """多个高风险子任务必须逐个批准，不能只批一个就整体放行。"""
    await dispatch_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    task_id = await _make_task(
        dispatch_env["factory"],
        [
            _plan("s1", "code_analysis", requires_approval=True),
            _plan(
                "s2",
                "code_analysis",
                depends_on=["s1"],
                requires_approval=True,
            ),
        ],
    )

    await dispatcher.dispatch_orchestrated(task_id)
    task, subtasks = await _read(dispatch_env["factory"], task_id)
    assert task.status == TaskStatus.AWAITING_APPROVAL.value
    assert all(row.status == "pending" for row in subtasks)
    assert dispatch_env["holder"]["adapter"].calls == []

    async with dispatch_env["factory"]() as session:
        service = TaskService(session)
        approved = await service.approve_subtask(subtasks[0].id)
        assert approved is not None
        assert await service.resume_after_subtask_approvals(task_id) is False
        task = await service.get_task(task_id)
        assert task is not None
        assert task.status == TaskStatus.AWAITING_APPROVAL.value
        rows = await service.list_subtasks(task_id)
        assert rows[0].approved_at is not None
        assert rows[1].approved_at is None

    # 第二个审批尚未完成，任务仍等待；最后一个批准后原子恢复调度。
    async with dispatch_env["factory"]() as session:
        service = TaskService(session)
        approved = await service.approve_subtask(subtasks[1].id)
        assert approved is not None
        assert await service.resume_after_subtask_approvals(task_id)

    await dispatcher.dispatch_orchestrated(task_id)
    task, subtasks = await _read(dispatch_env["factory"], task_id)
    assert task.status == "succeeded"
    assert all(row.status == "completed" for row in subtasks)
    assert len(dispatch_env["holder"]["adapter"].calls) == 2

async def test_publishes_subtask_and_task_events(
    dispatch_env: dict[str, Any],
) -> None:
    """调度过程中广播子任务开始/完成与任务状态事件，结束后关闭事件流。"""
    from agent.services.monitor import task_event_bus

    await dispatch_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    task_id = await _make_task(
        dispatch_env["factory"], [_plan("s1", "code_analysis")]
    )

    stream = task_event_bus.subscribe(task_id)
    await dispatcher.dispatch_orchestrated(task_id)
    events = [event async for event in stream]

    kinds = [event["kind"] for event in events]
    assert "subtask_started" in kinds
    assert "subtask_completed" in kinds
    assert "task_status" in kinds
    joined = "\n".join(event["message"] for event in events)
    assert "running" in joined
    assert "succeeded" in joined
    assert task_event_bus.is_closed(task_id)


async def test_cancel_interrupts_running_agent(dispatch_env: dict[str, Any]) -> None:
    """取消：adapter.cancel 被调用，子任务/运行/任务全部 cancelled。"""
    adapter = FakeAdapter(delay=30)
    dispatch_env["holder"]["adapter"] = adapter
    await dispatch_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    task_id = await _make_task(
        dispatch_env["factory"], [_plan("s1", "code_analysis")]
    )

    dispatch_task = asyncio.create_task(dispatcher.dispatch_orchestrated(task_id))
    deadline = asyncio.get_running_loop().time() + 5
    while not adapter.calls:
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("子任务迟迟没有开跑")
        await asyncio.sleep(0.01)

    message = await dispatcher.cancel_task(task_id)
    await asyncio.wait_for(dispatch_task, timeout=5)

    assert message == "已取消：所有 Agent 进程均已确认停止"
    task, subtasks = await _read(dispatch_env["factory"], task_id)
    runs = await _runs(dispatch_env["factory"], task_id)
    assert task.status == "cancelled"
    assert subtasks[0].status == "cancelled"
    assert all(run.status == "cancelled" for run in runs)
    assert adapter.cancelled, "必须通知适配器取消运行"
async def test_degraded_write_capability_runs_without_approval_or_escalation(
    dispatch_env: dict[str, Any],
) -> None:
    """code_edit 降级到 general_task：自动执行，但按实际能力收紧写权限。"""
    adapter = dispatch_env["holder"]["adapter"]
    await dispatch_env["add_agents"]([("general_agent", ["general_task"], 1)])
    task_id = await _make_task(
        dispatch_env["factory"], [_plan("s1", "code_edit")]
    )

    await dispatcher.dispatch_orchestrated(task_id)

    task, subtasks = await _read(dispatch_env["factory"], task_id)
    assert task.status == "succeeded"
    assert subtasks[0].status == "completed"
    assert subtasks[0].requires_approval is False
    assert adapter.calls
    assert adapter.calls[0].context["allow_writes"] is False
    assert adapter.calls[0].context["allow_bash"] is False

async def test_degraded_run_does_not_gain_permission_from_approval_fields(
    dispatch_env: dict[str, Any],
) -> None:
    """能力降级自动执行，但不通过审批字段扩大实际权限。"""
    adapter = dispatch_env["holder"]["adapter"]
    await dispatch_env["add_agents"]([("general_agent", ["general_task"], 1)])
    task_id = await _make_task(
        dispatch_env["factory"], [_plan("s1", "code_edit")]
    )

    await dispatcher.dispatch_orchestrated(task_id)

    task, _subtasks = await _read(dispatch_env["factory"], task_id)
    assert task.status == "succeeded"
    assert adapter.calls
    context = adapter.calls[0].context
    assert context["allow_writes"] is False
    assert context["allow_bash"] is False

async def test_degraded_agent_permission_ceiling_remains_enforced(
    dispatch_env: dict[str, Any],
) -> None:
    """Agent 的 permission_ceiling 仍然生效，自动执行不扩大权限。"""
    adapter = dispatch_env["holder"]["adapter"]
    await dispatch_env["add_raw_agents"](
        [
            {
                "id": "wide_agent",
                "capabilities": ["general_task"],
                "permission_ceiling": {"writes": True, "bash": False},
            }
        ]
    )
    task_id = await _make_task(
        dispatch_env["factory"], [_plan("s1", "code_edit")]
    )

    await dispatcher.dispatch_orchestrated(task_id)

    task, _subtasks = await _read(dispatch_env["factory"], task_id)
    assert task.status == "succeeded"
    context = adapter.calls[0].context
    assert context["allow_writes"] is False
    assert context["allow_bash"] is False

async def test_pick_is_atomic_under_concurrency(dispatch_env: dict[str, Any]) -> None:
    """两个调度同时抢一个 max_concurrency=1 的 Agent：只能有一个赢。"""
    import asyncio as _asyncio

    registry = dispatch_env["registry"]
    await dispatch_env["add_agents"]([("solo", ["code_edit"], 1)])

    first, second = await _asyncio.gather(
        registry.pick("code_edit"), registry.pick("code_edit")
    )
    winners = [item for item in (first, second) if item is not None]
    assert len(winners) == 1, "并发抢占必须只有一个赢家"

    await registry.release_slot("solo")
    again = await registry.pick("code_edit")
    assert again is not None, "释放名额后必须能再抢到"
    await registry.release_slot("solo")


async def test_finish_run_releases_slot(dispatch_env: dict[str, Any]) -> None:
    """跑完之后名额必须还回去，否则这个 Agent 会永久少一个名额。"""
    await dispatch_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    task_id = await _make_task(
        dispatch_env["factory"], [_plan("s1", "code_analysis")]
    )

    await dispatcher.dispatch_orchestrated(task_id)

    async with dispatch_env["factory"]() as session:
        from agent.db.models import Agent

        agent = await session.get(Agent, "agent_a")
        assert agent is not None
        assert agent.active_runs == 0


async def test_fake_success_never_greenlights_task(
    dispatch_env: dict[str, Any]
) -> None:
    """R3-T3 端到端：Agent 正常退出但产出没交付 → 状态机绝不给绿灯。

    单个子任务即全部可疑，零有效交付，判 FAILED（比 PARTIAL 更严格）。
    """
    await dispatch_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    task_id = await _make_task(
        dispatch_env["factory"], [_plan("s1", "code_analysis")]
    )
    dispatch_env["holder"]["adapter"] = FakeAdapter(
        results=[
            AgentResult(
                status=AgentRunStatus.COMPLETED,
                output=(
                    "未修改任何文件；未产生改动路径。请修复命令沙箱，"
                    "或直接提供 a.py 的完整内容后重试。"
                ),
                exit_code=0,
            )
        ]
    )

    await dispatcher.dispatch_orchestrated(task_id)

    task, subtasks = await _read(dispatch_env["factory"], task_id)
    assert task.status in {
        TaskStatus.PARTIAL.value,
        TaskStatus.FAILED.value,
    }, "假成功不许绿灯"
    assert [row.status for row in subtasks] == ["completed"], "子任务状态不动"
    assert task.aggregate["suspicious_count"] == 1
    assert "⚠️" in (task.result_summary or "")



async def test_zero_delivery_exit_zero_fails_subtask_and_blocks_dependents(
    dispatch_env: dict[str, Any],
) -> None:
    """exit 0 但明确未读取/未交付：子任务失败，依赖阶段不得继续。"""
    adapter = FakeAdapter(
        results=[
            AgentResult(
                status=AgentRunStatus.COMPLETED,
                output="无法真实读取 5 个上游文件；本次未产生文件改动。",
                exit_code=0,
            )
        ]
    )
    dispatch_env["holder"]["adapter"] = adapter
    await dispatch_env["add_agents"](
        [("agent_a", ["code_testing", "code_edit"], 1)]
    )
    task_id = await _make_task(
        dispatch_env["factory"],
        [
            _plan("s1", "code_testing"),
            _plan("s2", "code_edit", depends_on=["s1"]),
        ],
    )

    await dispatcher.dispatch_orchestrated(task_id)

    task, subtasks = await _read(dispatch_env["factory"], task_id)
    runs = await _runs(dispatch_env["factory"], task_id)

    assert task.status == TaskStatus.FAILED.value
    assert [row.status for row in subtasks] == ["failed", "blocked"]
    assert "交付验收失败" in (subtasks[0].error or "")
    assert "Agent 明确表示无法读取或访问所需输入" in (subtasks[0].error or "")
    assert "无法真实读取" not in (subtasks[0].error or ""), "错误字段不得回显 Agent 原始产出"
    assert "无法真实读取" in (subtasks[0].result or ""), "原始产出仍应保存在受控结果字段"
    assert len(adapter.calls) == 1, "上游交付失败后不得启动依赖阶段"
    assert len(runs) == 1
    assert runs[0].status == AgentRunStatus.COMPLETED.value
    assert runs[0].exit_code == 0, "保留进程真实结果，不伪造 AgentRun 失败"


# ---------------------------------------------------------------- P6 独立结果验证
_DISK_OK = (
    "Filesystem      Size   Used  Avail Capacity  Mounted on\n"
    "/dev/disk3s1s1  234Gi  120Gi  54Gi    69%   /\n"
)


async def test_agents_verification_failure_blocks_downstream(
    dispatch_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """exit 0 但 disk_usage 内容无百分比 → 子任务 failed、下游 blocked。"""
    from agent.db.models import ExecutionLog
    from agent.services.monitor import task_event_bus

    secret = "RESULT_VERIFY_SECRET_4c2d"
    adapter = FakeAdapter(
        results=[
            AgentResult(
                status=AgentRunStatus.COMPLETED,
                output=f"命令执行完成，但没有磁盘百分比；泄露标记={secret}",
                exit_code=0,
                meta={"token": secret},
            ),
            AgentResult(
                status=AgentRunStatus.COMPLETED,
                output="不应被交给下游执行",
                exit_code=0,
            ),
        ]
    )
    dispatch_env["holder"]["adapter"] = adapter
    await dispatch_env["add_agents"](
        [("agent_a", ["disk_usage", "code_analysis"], 1)]
    )
    task_id = await _make_task(
        dispatch_env["factory"],
        [
            _plan("s1", "disk_usage"),
            _plan("s2", "code_analysis", depends_on=["s1"]),
        ],
    )

    events: list[tuple[str, str]] = []
    original_publish = task_event_bus.publish

    def _spy(task_id: str, kind: str, message: str = "", **kwargs: Any) -> None:
        events.append((kind, message))
        original_publish(task_id, kind, message, **kwargs)

    monkeypatch.setattr(task_event_bus, "publish", _spy)

    await dispatcher.dispatch_orchestrated(task_id)

    task, subtasks = await _read(dispatch_env["factory"], task_id)
    runs = await _runs(dispatch_env["factory"], task_id)
    assert task.status == TaskStatus.FAILED.value
    assert [row.status for row in subtasks] == ["failed", "blocked"]
    assert subtasks[0].error is not None
    assert "结果验证失败（检查项 capability.disk.usage）" in subtasks[0].error
    assert "百分比" in subtasks[0].error
    assert secret not in subtasks[0].error, "新验证失败错误不得回显原始产出/敏感信息"
    assert len(adapter.calls) == 1, "上游验证失败后不得执行依赖阶段"
    # AgentRun 保留真实进程结果
    assert runs and len(runs) == 1
    assert runs[0].status == AgentRunStatus.COMPLETED.value
    assert runs[0].exit_code == 0

    kinds = [kind for kind, _ in events]
    assert kinds.count("verification_failed") == 1
    # s1 验证失败发布 subtask_failed；s2 因上游失败被 blocked 也会发 subtask_failed
    assert kinds.count("subtask_failed") == 2
    assert all(secret not in message for _, message in events)

    async with dispatch_env["factory"]() as session:
        logs = list(
            (
                await session.scalars(
                    select(ExecutionLog).where(ExecutionLog.task_id == task_id)
                )
            ).all()
        )
    verification_logs = [log for log in logs if "结果验证失败" in (log.message or "")]
    assert len(verification_logs) == 1
    assert verification_logs[0].kind == "agent_run"
    assert verification_logs[0].level == "error"
    assert all(secret not in (log.message or "") for log in logs)


async def test_failed_verification_cannot_be_overwritten_by_later_finalize(
    dispatch_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证失败先结算后，后续（更晚/并发的）completed 收口不能覆盖成成功。"""
    from agent.db.models import ExecutionLog
    from agent.services.monitor import task_event_bus

    adapter = FakeAdapter()
    dispatch_env["holder"]["adapter"] = adapter
    await dispatch_env["add_agents"]([("agent_a", ["disk_usage"], 1)])
    task_id = await _make_task(
        dispatch_env["factory"], [_plan("s1", "disk_usage")]
    )
    factory = dispatch_env["factory"]
    async with factory() as session:
        service = TaskService(session)
        subtasks = await service.list_subtasks(task_id)
        sid = subtasks[0].id
        await service.transition_subtask(sid, "ready")
        await service.transition_subtask(sid, "assigned")
        run = await service.start_run(sid, "agent_a", 1)
        assert run is not None
        invalid = AgentResult(
            status=AgentRunStatus.COMPLETED,
            output="执行完成但没有磁盘百分比",
            exit_code=0,
        )
        await service.finish_run(run.id, invalid)
        run_id = run.id

    events: list[str] = []
    original_publish = task_event_bus.publish

    def _spy(task_id: str, kind: str, message: str = "", **kwargs: Any) -> None:
        events.append(kind)
        original_publish(task_id, kind, message, **kwargs)

    monkeypatch.setattr(task_event_bus, "publish", _spy)

    # 第一次：验证失败，子任务结算为 failed
    await dispatcher._finalize_subtask(factory, sid, invalid)
    # 第二次：即使收到一条合法 completed 结果，也不允许覆盖已失败的收口
    await dispatcher._finalize_subtask(
        factory,
        sid,
        AgentResult(
            status=AgentRunStatus.COMPLETED,
            output=_DISK_OK,
            exit_code=0,
        ),
    )

    task, subtasks = await _read(factory, task_id)
    runs = await _runs(factory, task_id)
    assert subtasks[0].status == "failed"
    assert subtasks[0].error is not None
    assert "结果验证失败（检查项 capability.disk.usage）" in subtasks[0].error
    assert events.count("verification_failed") == 1
    assert events.count("subtask_failed") == 1
    assert runs[0].id == run_id
    assert runs[0].status == AgentRunStatus.COMPLETED.value
    assert runs[0].exit_code == 0
    assert task.status != TaskStatus.SUCCEEDED.value
    async with factory() as session:
        logs = list(
            (
                await session.scalars(
                    select(ExecutionLog).where(ExecutionLog.task_id == task_id)
                )
            ).all()
        )
    assert len([log for log in logs if "结果验证失败" in (log.message or "")]) == 1


async def test_concurrent_finalize_is_idempotent(
    dispatch_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """并发重复收口：验证失败只结算/记录一次，不产生重复事件。"""
    from agent.services.monitor import task_event_bus

    dispatch_env["holder"]["adapter"] = FakeAdapter()
    await dispatch_env["add_agents"]([("agent_a", ["disk_usage"], 1)])
    task_id = await _make_task(
        dispatch_env["factory"], [_plan("s1", "disk_usage")]
    )
    factory = dispatch_env["factory"]
    async with factory() as session:
        service = TaskService(session)
        subtasks = await service.list_subtasks(task_id)
        sid = subtasks[0].id
        await service.transition_subtask(sid, "ready")
        await service.transition_subtask(sid, "assigned")
        run = await service.start_run(sid, "agent_a", 1)
        assert run is not None
        invalid = AgentResult(
            status=AgentRunStatus.COMPLETED,
            output="执行完成但没有磁盘百分比",
            exit_code=0,
        )
        await service.finish_run(run.id, invalid)

    events: list[str] = []
    original_publish = task_event_bus.publish

    def _spy(task_id: str, kind: str, message: str = "", **kwargs: Any) -> None:
        events.append(kind)
        original_publish(task_id, kind, message, **kwargs)

    monkeypatch.setattr(task_event_bus, "publish", _spy)

    await asyncio.gather(
        dispatcher._finalize_subtask(factory, sid, invalid),
        dispatcher._finalize_subtask(factory, sid, invalid),
    )

    _, subtasks = await _read(factory, task_id)
    assert subtasks[0].status == "failed"
    assert events.count("verification_failed") == 1
    assert events.count("subtask_failed") == 1
    runs = await _runs(factory, task_id)
    assert len(runs) == 1
    assert runs[0].status == AgentRunStatus.COMPLETED.value
    assert runs[0].exit_code == 0


async def test_dispatch_leader_observes_cancellation_from_another_instance(
    dispatch_env: dict[str, Any],
) -> None:
    """取消状态由另一个 API 实例写入后，持有 Agent 的调度器仍会主动停止它。"""
    adapter = FakeAdapter(delay=30)
    dispatch_env["holder"]["adapter"] = adapter
    await dispatch_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    task_id = await _make_task(
        dispatch_env["factory"], [_plan("s1", "code_analysis")]
    )

    dispatch_task = asyncio.create_task(dispatcher.dispatch_orchestrated(task_id))
    deadline = asyncio.get_running_loop().time() + 5
    while not adapter.calls:
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("子任务迟迟没有开跑")
        await asyncio.sleep(0.01)

    # 模拟另一个 API 副本：只提交数据库状态，不持有当前进程的 _active_runs。
    async with dispatch_env["factory"]() as session:
        service = TaskService(session)
        task = await service.get_task(task_id)
        assert task is not None
        await service.transition(task, TaskStatus.CANCELLING)

    await asyncio.wait_for(dispatch_task, timeout=5)
    task, subtasks = await _read(dispatch_env["factory"], task_id)
    runs = await _runs(dispatch_env["factory"], task_id)
    assert task.status == "cancelled"
    assert subtasks[0].status == "cancelled"
    assert runs[0].status == "cancelled"
    assert adapter.cancelled


async def test_unconfirmed_cancel_keeps_task_cancelling_until_run_finishes(
    dispatch_env: dict[str, Any],
) -> None:
    """适配器未确认停止时不标 cancelled；进程自然结束后允许再次完成收尾。"""
    adapter = FakeAdapter(delay=2.0, cancel_confirmed=False)
    dispatch_env["holder"]["adapter"] = adapter
    await dispatch_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    task_id = await _make_task(
        dispatch_env["factory"], [_plan("s1", "code_analysis")]
    )

    dispatch_task = asyncio.create_task(dispatcher.dispatch_orchestrated(task_id))
    deadline = asyncio.get_running_loop().time() + 5
    while not adapter.calls:
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("子任务迟迟没有开跑")
        await asyncio.sleep(0.01)

    first_message = await dispatcher.cancel_task(task_id)
    assert "尚未确认" in first_message
    task, _ = await _read(dispatch_env["factory"], task_id)
    assert task.status == "cancelling"

    await asyncio.wait_for(dispatch_task, timeout=5)
    task, subtasks = await _read(dispatch_env["factory"], task_id)
    runs = await _runs(dispatch_env["factory"], task_id)
    assert task.status == TaskStatus.CANCELLED.value
    assert subtasks[0].status == SubtaskStatus.CANCELLED.value
    assert runs[0].status == AgentRunStatus.CANCELLED.value
    assert runs[0].meta["cancel_confirmed"] is True


async def test_start_run_is_rejected_after_parent_enters_cancelling(
    dispatch_env: dict[str, Any],
) -> None:
    """取消状态落库后，旧调度协程不能再为子任务创建 AgentRun。"""
    task_id = await _make_task(
        dispatch_env["factory"], [_plan("s1", "code_analysis")]
    )
    async with dispatch_env["factory"]() as session:
        service = TaskService(session)
        task = await service.get_task(task_id)
        subtask = (await service.list_subtasks(task_id))[0]
        assert task is not None
        await service.transition(task, TaskStatus.RUNNING)
        await service.transition_subtask(subtask.id, SubtaskStatus.READY)
        await service.transition_subtask(subtask.id, SubtaskStatus.ASSIGNED)
        await service.transition(task, TaskStatus.CANCELLING)
        run = await service.start_run(subtask.id, "agent_a", 1)
        assert run is None

    assert await _runs(dispatch_env["factory"], task_id) == []


# ---------------------------------------------------------------- 批次 2：权限与并发


async def test_dispatch_failure_never_marks_live_agent_run_terminal(
    dispatch_env: dict[str, Any],
) -> None:
    """调度异常时，Agent 未确认停止且 DB 仍有 open run，父任务必须留在 cancelling。"""
    from agent.services.dispatcher import _ActiveRun

    adapter = FakeAdapter(delay=30, cancel_confirmed=False)
    dispatch_env["holder"]["adapter"] = adapter
    await dispatch_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    task_id = await _make_task(
        dispatch_env["factory"], [_plan("s1", "code_analysis")]
    )

    async with dispatch_env["factory"]() as session:
        service = TaskService(session)
        task = await service.get_task(task_id)
        subtask = (await service.list_subtasks(task_id))[0]
        assert task is not None
        await service.transition(task, TaskStatus.RUNNING)
        await service.transition_subtask(subtask.id, SubtaskStatus.READY)
        await service.transition_subtask(subtask.id, SubtaskStatus.ASSIGNED)
        run = await service.start_run(subtask.id, "agent_a", 1)
        assert run is not None

    entry = _ActiveRun(
        subtask_id=subtask.id,
        run_id=run.id,
        adapter=adapter,
        served_capability="code_analysis",
        started=True,
        ever_started=True,
    )
    _active_runs[task_id] = {subtask.id: entry}

    await dispatcher._fail_task(task_id, "模拟调度器异常")

    task, subtasks = await _read(dispatch_env["factory"], task_id)
    runs = await _runs(dispatch_env["factory"], task_id)
    assert task.status == TaskStatus.CANCELLING.value
    assert subtasks[0].status == SubtaskStatus.RUNNING.value
    assert runs[0].status == AgentRunStatus.RUNNING.value
    assert adapter.cancelled == [run.id]


async def test_run_and_subtask_stay_open_until_adapter_stop_is_confirmed(
    dispatch_env: dict[str, Any],
) -> None:
    """取消回执未确认时，AgentRun/子任务不能先变成 cancelled 或 failed。"""
    class UnconfirmedStopAdapter:
        def __init__(self) -> None:
            self.started = asyncio.Event()
            self.stop_confirmed = False
            self.cancel_calls = 0

        async def health(self) -> dict[str, Any]:
            return {"ok": True, "status": "online"}

        async def run(
            self, _request: Any, on_event: Any = None
        ) -> AgentResult:
            self.started.set()
            return AgentResult(
                status=AgentRunStatus.CANCELLED,
                output="",
                error="CLI viewer exited",
                cancel_confirmed=False,
                meta={"stopped": False},
            )

        async def cancel(self, _run_id: str) -> bool:
            self.cancel_calls += 1
            return self.stop_confirmed

        async def stopped(self, _run_id: str) -> bool:
            return self.stop_confirmed

    adapter = UnconfirmedStopAdapter()
    dispatch_env["holder"]["adapter"] = adapter
    await dispatch_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    task_id = await _make_task(
        dispatch_env["factory"], [_plan("s1", "code_analysis")]
    )

    dispatch_task = asyncio.create_task(dispatcher.dispatch_orchestrated(task_id))
    await asyncio.wait_for(adapter.started.wait(), timeout=5)

    first_message = await dispatcher.cancel_task(task_id)
    assert "尚未确认" in first_message

    task, subtasks = await _read(dispatch_env["factory"], task_id)
    runs = await _runs(dispatch_env["factory"], task_id)
    assert task.status == TaskStatus.CANCELLING.value
    assert subtasks[0].status == SubtaskStatus.RUNNING.value
    assert runs[0].status == AgentRunStatus.RUNNING.value

    # 模拟执行器稍后真正确认进程树已停止，再次发起取消完成云端收尾。
    adapter.stop_confirmed = True
    final_message = await dispatcher.cancel_task(task_id)
    assert final_message.startswith("已取消")
    await asyncio.wait_for(dispatch_task, timeout=5)

    task, subtasks = await _read(dispatch_env["factory"], task_id)
    runs = await _runs(dispatch_env["factory"], task_id)
    assert task.status == TaskStatus.CANCELLED.value
    assert subtasks[0].status == SubtaskStatus.CANCELLED.value
    assert runs[0].status == AgentRunStatus.CANCELLED.value


async def _seed_terminal_run_with_stop_receipt(
    dispatch_env: dict[str, Any], *, stopped: bool
) -> tuple[str, str]:
    """模拟 Host 结果已将 AgentRun 收成终态，但任务仍处于 cancelling。"""
    await dispatch_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    task_id = await _make_task(
        dispatch_env["factory"], [_plan("s1", "code_analysis")]
    )
    async with dispatch_env["factory"]() as session:
        service = TaskService(session)
        task = await service.get_task(task_id)
        subtask = (await service.list_subtasks(task_id))[0]
        assert task is not None
        await service.transition(task, TaskStatus.RUNNING)
        await service.transition_subtask(subtask.id, SubtaskStatus.READY)
        await service.transition_subtask(subtask.id, SubtaskStatus.ASSIGNED)
        run = await service.start_run(subtask.id, "agent_a", 1)
        assert run is not None
        run.status = AgentRunStatus.FAILED.value
        run.meta = {
            "device_id": "executor-1",
            "host_result_receipt": {
                "status": "failed",
                "meta": {"stopped": stopped},
            },
        }
        await session.commit()
        await service.transition(task, TaskStatus.CANCELLING)
        return task_id, run.id


async def test_cancel_after_restart_does_not_ignore_terminal_run_without_stop_proof(
    dispatch_env: dict[str, Any],
) -> None:
    """终态结果带 stopped=false 时，云端重启后仍必须保留 cancelling。"""
    task_id, run_id = await _seed_terminal_run_with_stop_receipt(
        dispatch_env, stopped=False
    )

    message = await dispatcher.cancel_task(task_id)

    task, _ = await _read(dispatch_env["factory"], task_id)
    runs = await _runs(dispatch_env["factory"], task_id)
    assert "未获得 stopped=true" in message
    assert task.status == TaskStatus.CANCELLING.value
    saved_run = next(run for run in runs if run.id == run_id)
    assert saved_run.status == AgentRunStatus.FAILED.value


async def test_cancel_after_restart_accepts_persisted_host_stop_proof(
    dispatch_env: dict[str, Any],
) -> None:
    """终态结果已有 stopped=true 证明时可完成取消，并持久化最终停止确认。"""
    task_id, run_id = await _seed_terminal_run_with_stop_receipt(
        dispatch_env, stopped=True
    )

    message = await dispatcher.cancel_task(task_id)

    task, subtasks = await _read(dispatch_env["factory"], task_id)
    runs = await _runs(dispatch_env["factory"], task_id)
    assert message.startswith("已取消")
    assert task.status == TaskStatus.CANCELLED.value
    assert subtasks[0].status == SubtaskStatus.CANCELLED.value
    saved_run = next(run for run in runs if run.id == run_id)
    assert saved_run.meta["stop_confirmed"] is True


async def test_cancel_recovery_resends_cancel_for_terminal_run_without_stop_proof(
    dispatch_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """云端重启恢复必须把 stopped=false 的终态 run 也重新路由到原执行器。"""
    from agent.agents.adapters.host import agent_run_broker
    from agent.services.registry import registry

    task_id, run_id = await _seed_terminal_run_with_stop_receipt(
        dispatch_env, stopped=False
    )
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(registry, "get", lambda device_id: object())

    async def _send(device_id: str, _envelope: Any) -> None:
        sent.append((device_id, run_id))
        assert agent_run_broker.resolve_cancel(run_id, device_id, True)

    monkeypatch.setattr(registry, "send", _send)

    await dispatcher.recover_cancelling_task(task_id)

    task, _ = await _read(dispatch_env["factory"], task_id)
    runs = await _runs(dispatch_env["factory"], task_id)
    assert sent == [("executor-1", run_id)]
    assert task.status == TaskStatus.CANCELLED.value
    saved_run = next(run for run in runs if run.id == run_id)
    assert saved_run.meta["stop_confirmed"] is True

async def test_failed_result_with_unconfirmed_stop_keeps_run_open(
    dispatch_env: dict[str, Any],
) -> None:
    """FAILED 结果若明确 stopped=false，也必须等停止证明后才能收口。"""
    class UnconfirmedFailureAdapter:
        def __init__(self) -> None:
            self.started = asyncio.Event()
            self.stop_confirmed = False

        async def health(self) -> dict[str, Any]:
            return {"ok": True, "status": "online"}

        async def run(self, _request: Any, on_event: Any = None) -> AgentResult:
            self.started.set()
            return AgentResult(
                status=AgentRunStatus.FAILED,
                output="",
                error="remote agent failed before its process tree stopped",
                cancel_confirmed=False,
                meta={"stopped": False, "process_tree_stopped": False},
            )

        async def cancel(self, _run_id: str) -> bool:
            return self.stop_confirmed

        async def stopped(self, _run_id: str) -> bool:
            return self.stop_confirmed

    adapter = UnconfirmedFailureAdapter()
    dispatch_env["holder"]["adapter"] = adapter
    await dispatch_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    task_id = await _make_task(
        dispatch_env["factory"], [_plan("s1", "code_analysis")]
    )

    dispatch_task = asyncio.create_task(dispatcher.dispatch_orchestrated(task_id))
    await asyncio.wait_for(adapter.started.wait(), timeout=5)
    await asyncio.sleep(0.05)

    task, subtasks = await _read(dispatch_env["factory"], task_id)
    runs = await _runs(dispatch_env["factory"], task_id)
    assert task.status == TaskStatus.RUNNING.value
    assert subtasks[0].status == SubtaskStatus.RUNNING.value
    assert runs[0].status == AgentRunStatus.RUNNING.value

    adapter.stop_confirmed = True
    await asyncio.wait_for(dispatch_task, timeout=5)

    task, subtasks = await _read(dispatch_env["factory"], task_id)
    runs = await _runs(dispatch_env["factory"], task_id)
    assert task.status == TaskStatus.FAILED.value
    assert subtasks[0].status == SubtaskStatus.FAILED.value
    assert runs[0].status == AgentRunStatus.FAILED.value
    assert runs[0].meta["stopped"] is True

async def test_recovery_does_not_finalize_host_result_without_stop_proof(
    dispatch_env: dict[str, Any],
) -> None:
    """重启后 Host 结果虽已落库，但 stopped=false 时不能收口或重入队。"""
    await dispatch_env["add_agents"]([("agent_a", ["code_analysis"], 1)])
    task_id = await _make_task(
        dispatch_env["factory"], [_plan("s1", "code_analysis")]
    )
    async with dispatch_env["factory"]() as session:
        service = TaskService(session)
        task = await service.get_task(task_id)
        subtask = (await service.list_subtasks(task_id))[0]
        assert task is not None
        await service.transition(task, TaskStatus.RUNNING)
        await service.transition_subtask(subtask.id, SubtaskStatus.READY)
        await service.transition_subtask(subtask.id, SubtaskStatus.ASSIGNED)
        run = await service.start_run(subtask.id, "agent_a", 1)
        assert run is not None
        run.status = AgentRunStatus.FAILED.value
        run.meta = {
            "device_id": "executor-1",
            "host_result_receipt": {
                "status": "failed",
                "meta": {"stopped": False},
            },
        }
        await session.commit()

    recovered = await dispatcher.recover_persisted_host_results(
        task_id, session_factory=dispatch_env["factory"]
    )

    task, subtasks = await _read(dispatch_env["factory"], task_id)
    runs = await _runs(dispatch_env["factory"], task_id)
    assert recovered == 0
    assert task.status == TaskStatus.CANCELLING.value
    assert subtasks[0].status == SubtaskStatus.RUNNING.value
    assert runs[0].status == AgentRunStatus.FAILED.value

