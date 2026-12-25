"""阶段 3：无人值守调度 —— 任务恢复轮询器与重新入队。

守的不变量：
    1. approved 但没被派发的任务，恢复轮询器会把它重新入队（不依赖用户再发消息）；
    2. running 但心跳陈旧（进程已死）的任务，会被接管：遗留 run 收尾、未完成子任务
       重置 pending、已完成子任务保留；
    3. 心跳新鲜 / 租约被别的副本持有 → 不接管（多副本不重复执行）；
    4. 终态任务永不被重新入队。

用真实 SQLite 文件库（并发/租约语义必须和部署一致），dispatcher 用假实现挡住，
只验证「轮询器做了正确判断并把任务交给 dispatcher」，不真的拉起 Agent。
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from agent.core.utils import utcnow
from agent.db.models import AgentRun, Base, ExecutionLog, Task
from agent.schemas.enums import (
    AgentRunStatus,
    ApprovalDecision,
    SubtaskStatus,
    TaskStatus,
)
from agent.schemas.task import SubtaskPlan
from agent.services.task_reconciler import TaskReconciler
from agent.services.task_service import TaskService

pytestmark = pytest.mark.anyio


async def _make_factory(
    tmp_path: Path, name: str
) -> tuple[AsyncEngine, async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / name}",
        connect_args={"timeout": 30},
    )
    async with engine.begin() as conn:
        await conn.exec_driver_sql("PRAGMA journal_mode=WAL")
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


def _plan(sid: str) -> SubtaskPlan:
    return SubtaskPlan(
        id=sid,
        title=f"子任务 {sid}",
        description=f"执行 {sid}",
        capability="code_analysis",
        requires_approval=False,
    )


async def _seed_agents_task(
    factory: async_sessionmaker[AsyncSession],
    *,
    status: TaskStatus,
    with_running_subtask: bool,
    heartbeat_age_seconds: int | None = None,
    lease_owner: str | None = None,
    lease_future: bool = False,
) -> dict[str, Any]:
    """造一个 agents 任务，返回关键 id。"""
    async with factory() as session:
        service = TaskService(session)
        conversation = await service.create_conversation("恢复轮询")
        task = await service.create_task("恢复轮询任务", conversation.id)
        task.orchestrator_mode = "agents"
        await service.mark_planning(task)
        rows = await service.store_subtasks(task.id, [_plan("s1"), _plan("s2")])
        await service.record_approval(task, ApprovalDecision.APPROVE)
        # 先把任务推到目标状态
        if status is TaskStatus.RUNNING:
            await service.transition(task, TaskStatus.RUNNING)
        elif status is TaskStatus.AGGREGATING:
            await service.transition(task, TaskStatus.RUNNING)
            await service.transition(task, TaskStatus.AGGREGATING)

        run_id = None
        running_subtask_id = rows[0].id
        if with_running_subtask:
            await service.transition_subtask(running_subtask_id, SubtaskStatus.READY)
            await service.transition_subtask(running_subtask_id, SubtaskStatus.ASSIGNED)
            run = await service.start_run(running_subtask_id, "agent_x", 1)
            assert run is not None
            run_id = run.id

        # 手动设置心跳 / 租约（模拟上一任进程留下的痕迹）
        now = utcnow()
        fields: dict[str, Any] = {}
        if heartbeat_age_seconds is not None:
            fields["heartbeat_at"] = now - timedelta(seconds=heartbeat_age_seconds)
            fields["updated_at"] = now - timedelta(seconds=heartbeat_age_seconds)
        if lease_owner is not None:
            fields["lease_owner"] = lease_owner
            fields["lease_expires_at"] = (
                now + timedelta(seconds=300) if lease_future else now - timedelta(seconds=5)
            )
        if fields:
            from sqlalchemy import update

            await session.execute(update(Task).where(Task.id == task.id).values(**fields))
            await session.commit()

        return {
            "task_id": task.id,
            "running_subtask_id": running_subtask_id,
            "completed_subtask_id": rows[1].id,
            "run_id": run_id,
        }


@pytest.fixture()
def patched_dispatcher(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """挡掉真正的后台调度，只记录「谁被重新入队了」。"""
    from agent.services.dispatcher import dispatcher

    spawned: list[str] = []
    monkeypatch.setattr(
        dispatcher,
        "spawn_orchestrated",
        lambda task_id: spawned.append(task_id),
    )
    return spawned


async def test_reconciler_requeues_approved_task(
    tmp_path: Path, patched_dispatcher: list[str]
) -> None:
    """approved 但从未派发的任务会被重新入队。"""
    engine, factory = await _make_factory(tmp_path, "recon_approved.db")
    try:
        info = await _seed_agents_task(
            factory, status=TaskStatus.APPROVED, with_running_subtask=False
        )
        reconciler = TaskReconciler(session_factory=factory)
        recovered = await reconciler.run_once()
        assert info["task_id"] in recovered
        assert patched_dispatcher == [info["task_id"]]
        # 租约被本实例拿下
        async with factory() as session:
            task = await session.get(Task, info["task_id"], populate_existing=True)
            assert task is not None
            assert task.lease_owner is not None
    finally:
        await engine.dispose()


async def test_reconciler_resumes_stale_running_task(
    tmp_path: Path, patched_dispatcher: list[str]
) -> None:
    """心跳陈旧（进程已死）的 running 任务：收尾遗留 run、重置子任务、保留已完成。"""
    engine, factory = await _make_factory(tmp_path, "recon_running.db")
    try:
        info = await _seed_agents_task(
            factory,
            status=TaskStatus.RUNNING,
            with_running_subtask=True,
            heartbeat_age_seconds=600,
        )
        # 第二个子任务标记完成，验证「已完成不重跑」
        async with factory() as session:
            service = TaskService(session)
            await service.transition_subtask(
                info["completed_subtask_id"], SubtaskStatus.READY
            )
            await service.transition_subtask(
                info["completed_subtask_id"], SubtaskStatus.ASSIGNED
            )
            await service.transition_subtask(
                info["completed_subtask_id"], SubtaskStatus.RUNNING
            )
            await service.transition_subtask(
                info["completed_subtask_id"], SubtaskStatus.COMPLETED
            )
            await session.commit()

        reconciler = TaskReconciler(session_factory=factory)
        recovered = await reconciler.run_once()
        assert info["task_id"] in recovered

        async with factory() as session:
            service = TaskService(session)
            task = await service.get_task(info["task_id"])
            assert task is not None
            # 重新入队回到 approved（等待再次原子抢占）
            assert task.status == TaskStatus.APPROVED.value

            left = await service.get_subtask(info["running_subtask_id"])
            assert left is not None
            assert left.status == SubtaskStatus.PENDING.value
            assert left.assigned_agent_id is None

            done = await service.get_subtask(info["completed_subtask_id"])
            assert done is not None
            assert done.status == SubtaskStatus.COMPLETED.value, "已完成的不重跑"

            run = await session.get(AgentRun, info["run_id"], populate_existing=True)
            assert run is not None
            assert run.status == AgentRunStatus.FAILED.value
            assert "重新入队" in (run.error or "")

            logs = (
                await session.scalars(
                    select(ExecutionLog).where(
                        ExecutionLog.task_id == info["task_id"],
                        ExecutionLog.kind == "agent_run",
                    )
                )
            ).all()
            assert any("status=failed" in log.message for log in logs)
    finally:
        await engine.dispose()


async def test_reconciler_skips_fresh_heartbeat(
    tmp_path: Path, patched_dispatcher: list[str]
) -> None:
    """心跳新鲜（有人正在推进）→ 不接管，避免和活跃调度器抢活。"""
    engine, factory = await _make_factory(tmp_path, "recon_fresh.db")
    try:
        info = await _seed_agents_task(
            factory,
            status=TaskStatus.RUNNING,
            with_running_subtask=True,
            heartbeat_age_seconds=2,  # 刚更新过
        )
        reconciler = TaskReconciler(session_factory=factory)
        recovered = await reconciler.run_once()
        assert info["task_id"] not in recovered
        assert patched_dispatcher == []
    finally:
        await engine.dispose()


async def test_reconciler_skips_task_leased_by_other_instance(
    tmp_path: Path, patched_dispatcher: list[str]
) -> None:
    """租约被别的副本持有且未过期 → 不接管（多副本不重复执行）。"""
    engine, factory = await _make_factory(tmp_path, "recon_leased.db")
    try:
        info = await _seed_agents_task(
            factory,
            status=TaskStatus.RUNNING,
            with_running_subtask=True,
            heartbeat_age_seconds=600,
            lease_owner="other-instance",
            lease_future=True,
        )
        reconciler = TaskReconciler(session_factory=factory)
        recovered = await reconciler.run_once()
        assert info["task_id"] not in recovered
        assert patched_dispatcher == []
    finally:
        await engine.dispose()


async def test_reconciler_ignores_terminal_and_bad_state(
    tmp_path: Path, patched_dispatcher: list[str]
) -> None:
    """终态任务永不被重新入队。"""
    engine, factory = await _make_factory(tmp_path, "recon_terminal.db")
    try:
        async with factory() as session:
            service = TaskService(session)
            conversation = await service.create_conversation("终态")
            task = await service.create_task("终态任务", conversation.id)
            task.orchestrator_mode = "agents"
            await service.mark_planning(task)
            await service.record_approval(task, ApprovalDecision.APPROVE)
            # record_approval 已把 planning → approved，无需再 transition(APPROVED)
            await service.transition(task, TaskStatus.RUNNING)
            await service.transition(task, TaskStatus.AGGREGATING)
            await service.transition(task, TaskStatus.SUCCEEDED)
            task_id = task.id

        reconciler = TaskReconciler(session_factory=factory)
        recovered = await reconciler.run_once()
        assert task_id not in recovered
        assert patched_dispatcher == []
    finally:
        await engine.dispose()


async def test_requeue_interrupted_keeps_terminal_task_untouched(
    tmp_path: Path,
) -> None:
    """requeue_interrupted 对终态任务是 no-op，不会把成功的任务打回重跑。"""
    engine, factory = await _make_factory(tmp_path, "requeue_terminal.db")
    try:
        async with factory() as session:
            service = TaskService(session)
            conversation = await service.create_conversation("终态")
            task = await service.create_task("终态任务", conversation.id)
            task.orchestrator_mode = "agents"
            await service.mark_planning(task)
            await service.record_approval(task, ApprovalDecision.APPROVE)
            # record_approval 已把 planning → approved，无需再 transition(APPROVED)
            await service.transition(task, TaskStatus.RUNNING)
            await service.transition(task, TaskStatus.AGGREGATING)
            await service.transition(task, TaskStatus.SUCCEEDED)
            task_id = task.id

        async with factory() as session:
            service = TaskService(session)
            task = await service.get_task(task_id)
            assert task is not None
            await service.requeue_interrupted(task)

        async with factory() as session:
            task = await TaskService(session).get_task(task_id)
            assert task is not None
            assert task.status == TaskStatus.SUCCEEDED.value
    finally:
        await engine.dispose()

async def test_reconciler_does_not_reclaim_same_instance_with_live_lease(
    tmp_path: Path, patched_dispatcher: list[str]
) -> None:
    """同一实例的有效租约也必须阻止接管，不能重置仍在执行的 Agent。"""
    from agent.config.settings import get_settings

    engine, factory = await _make_factory(tmp_path, "recon_same_instance_lease.db")
    try:
        instance_id = get_settings().resolved_instance_id
        info = await _seed_agents_task(
            factory,
            status=TaskStatus.RUNNING,
            with_running_subtask=True,
            heartbeat_age_seconds=600,
            lease_owner=instance_id,
            lease_future=True,
        )
        reconciler = TaskReconciler(session_factory=factory)
        recovered = await reconciler.run_once()
        assert info["task_id"] not in recovered
        assert patched_dispatcher == []
    finally:
        await engine.dispose()


async def test_startup_recovery_leaves_agents_tasks_for_reconciler(
    tmp_path: Path,
) -> None:
    """启动对账不能先把 agents 任务收成终态，否则恢复器将永远看不到它们。"""
    engine, factory = await _make_factory(tmp_path, "startup_agents_recovery.db")
    try:
        running = await _seed_agents_task(
            factory, status=TaskStatus.RUNNING, with_running_subtask=True
        )
        approved = await _seed_agents_task(
            factory, status=TaskStatus.APPROVED, with_running_subtask=False
        )
        aggregating = await _seed_agents_task(
            factory, status=TaskStatus.AGGREGATING, with_running_subtask=True
        )

        async with factory() as session:
            recovered = await TaskService(session).recover_interrupted()
            assert recovered == []

        async with factory() as session:
            service = TaskService(session)
            for info, expected in (
                (running, TaskStatus.RUNNING.value),
                (approved, TaskStatus.APPROVED.value),
                (aggregating, TaskStatus.AGGREGATING.value),
            ):
                task = await service.get_task(info["task_id"])
                assert task is not None
                assert task.status == expected
    finally:
        await engine.dispose()


async def test_reconciler_recovers_stale_aggregating_task(
    tmp_path: Path, patched_dispatcher: list[str]
) -> None:
    """aggregating 也是可恢复状态；租约过期且心跳陈旧后应重新入队。"""
    engine, factory = await _make_factory(tmp_path, "recon_aggregating.db")
    try:
        info = await _seed_agents_task(
            factory,
            status=TaskStatus.AGGREGATING,
            with_running_subtask=True,
            heartbeat_age_seconds=600,
        )
        reconciler = TaskReconciler(session_factory=factory)
        recovered = await reconciler.run_once()
        assert info["task_id"] in recovered
        assert patched_dispatcher == [info["task_id"]]
        async with factory() as session:
            task = await TaskService(session).get_task(info["task_id"])
            assert task is not None
            assert task.status == TaskStatus.APPROVED.value
    finally:
        await engine.dispose()


async def test_reconciler_finalizes_persisted_host_result_before_requeue(
    tmp_path: Path, patched_dispatcher: list[str]
) -> None:
    """Host 结果已持久化但子任务仍 running 时，恢复器先验收结果，不重复执行。"""
    engine, factory = await _make_factory(tmp_path, "recon_persisted_host_result.db")
    output = "已完成代码检查，未发现阻断问题。"
    try:
        info = await _seed_agents_task(
            factory,
            status=TaskStatus.RUNNING,
            with_running_subtask=True,
            heartbeat_age_seconds=600,
        )
        async with factory() as session:
            run = await session.get(AgentRun, info["run_id"])
            assert run is not None
            run.status = AgentRunStatus.COMPLETED.value
            run.output = output
            run.exit_code = 0
            run.meta = {
                "device_id": "executor-1",
                "host_result_receipt": {
                    "status": AgentRunStatus.COMPLETED.value,
                    "output": output,
                    "error": None,
                    "exit_code": 0,
                    "external_run_id": None,
                    "artifacts": [],
                    "meta": {"stopped": True},
                },
            }
            await session.commit()

        reconciler = TaskReconciler(session_factory=factory)
        recovered = await reconciler.run_once()
        assert info["task_id"] in recovered
        assert patched_dispatcher == [info["task_id"]]

        async with factory() as session:
            service = TaskService(session)
            task = await service.get_task(info["task_id"])
            subtask = await service.get_subtask(info["running_subtask_id"])
            runs = list(
                (
                    await session.scalars(
                        select(AgentRun).where(AgentRun.task_id == info["task_id"])
                    )
                ).all()
            )
            assert task is not None
            assert task.status == TaskStatus.APPROVED.value
            assert subtask is not None
            assert subtask.status == SubtaskStatus.COMPLETED.value
            assert subtask.result == output
            assert len(runs) == 1
            assert runs[0].status == AgentRunStatus.COMPLETED.value
    finally:
        await engine.dispose()


async def test_reconciler_never_retries_timeout_without_remote_stop_proof(
    tmp_path: Path,
    patched_dispatcher: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """恢复 TIMEOUT 时必须保留 stopped=false，禁止与仍存活的远端进程并行重跑。"""
    engine, factory = await _make_factory(tmp_path, "recon_timeout_without_stop_proof.db")
    try:
        info = await _seed_agents_task(
            factory,
            status=TaskStatus.RUNNING,
            with_running_subtask=True,
            heartbeat_age_seconds=600,
        )
        async with factory() as session:
            run = await session.get(AgentRun, info["run_id"])
            assert run is not None
            run.status = AgentRunStatus.TIMEOUT.value
            run.error = "Host 等待停止确认超时"
            run.meta = {
                "device_id": "executor-1",
                "host_result_receipt": {
                    "status": AgentRunStatus.TIMEOUT.value,
                    "output": "",
                    "error": "Host 等待停止确认超时",
                    "exit_code": None,
                    "external_run_id": None,
                    "artifacts": [],
                    "meta": {"stopped": False, "cancel_confirmed": False},
                },
            }
            await session.commit()

        from agent.services.dispatcher import dispatcher

        cancel_spawned: list[str] = []
        monkeypatch.setattr(
            dispatcher,
            "spawn_cancel_recovery",
            lambda task_id: cancel_spawned.append(task_id),
        )
        reconciler = TaskReconciler(session_factory=factory)
        recovered = await reconciler.run_once()
        assert info["task_id"] in recovered
        assert patched_dispatcher == []
        assert cancel_spawned == [info["task_id"]]

        async with factory() as session:
            service = TaskService(session)
            task = await service.get_task(info["task_id"])
            subtask = await service.get_subtask(info["running_subtask_id"])
            runs = list(
                (
                    await session.scalars(
                        select(AgentRun).where(AgentRun.task_id == info["task_id"])
                    )
                ).all()
            )
            assert task is not None
            assert subtask is not None
            assert task.status == TaskStatus.CANCELLING.value
            assert subtask.status == SubtaskStatus.RUNNING.value
            assert len(runs) == 1
            assert runs[0].attempt == 1
            assert runs[0].status == AgentRunStatus.TIMEOUT.value
    finally:
        await engine.dispose()


async def test_reconciler_resumes_cancelling_without_requeueing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """云端重启后接管过期 cancelling 任务，只恢复取消流程，不重置/重跑子任务。"""
    engine, factory = await _make_factory(tmp_path, "recon_cancelling.db")
    spawned: list[str] = []
    try:
        info = await _seed_agents_task(
            factory,
            status=TaskStatus.RUNNING,
            with_running_subtask=True,
            heartbeat_age_seconds=600,
        )
        async with factory() as session:
            task = await TaskService(session).get_task(info["task_id"])
            assert task is not None
            await TaskService(session).transition(task, TaskStatus.CANCELLING)

        from agent.services import dispatcher as dispatcher_module

        monkeypatch.setattr(
            dispatcher_module.dispatcher,
            "spawn_cancel_recovery",
            lambda task_id: spawned.append(task_id),
        )
        reconciler = TaskReconciler(session_factory=factory)
        recovered = await reconciler.run_once()
        assert recovered == [info["task_id"]]
        assert spawned == [info["task_id"]]

        async with factory() as session:
            service = TaskService(session)
            task = await service.get_task(info["task_id"])
            assert task is not None
            assert task.status == TaskStatus.CANCELLING.value
            subtask = await service.get_subtask(info["running_subtask_id"])
            assert subtask is not None
            assert subtask.status == SubtaskStatus.RUNNING.value
            assert subtask.assigned_agent_id is not None
    finally:
        await engine.dispose()


async def test_heartbeat_renews_owned_lease_and_rejects_foreign_owner(
    tmp_path: Path,
) -> None:
    """心跳只续自己持有的租约；不能覆盖其它实例已取得的任务租约。"""
    from agent.config.settings import get_settings

    engine, factory = await _make_factory(tmp_path, "task_heartbeat_lease.db")
    try:
        info = await _seed_agents_task(
            factory, status=TaskStatus.RUNNING, with_running_subtask=False
        )
        instance_id = get_settings().resolved_instance_id
        async with factory() as session:
            service = TaskService(session)
            assert await service.heartbeat(info["task_id"]) is True

        async with factory() as session:
            task = await TaskService(session).get_task(info["task_id"])
            assert task is not None
            assert task.lease_owner == instance_id
            assert task.lease_expires_at is not None
            assert task.heartbeat_at is not None

        async with factory() as session:
            from sqlalchemy import update

            await session.execute(
                update(Task)
                .where(Task.id == info["task_id"])
                .values(lease_owner="foreign-instance")
            )
            await session.commit()

        async with factory() as session:
            service = TaskService(session)
            assert await service.heartbeat(info["task_id"]) is False
    finally:
        await engine.dispose()


async def test_persisted_cancel_confirmed_is_stop_proof_after_cloud_restart(
    tmp_path: Path,
) -> None:
    """云端超时路径保存的 cancel_confirmed=true 也是可恢复的停止证明。"""
    engine, factory = await _make_factory(
        tmp_path, "persisted_cancel_confirmed_stop_proof.db"
    )
    try:
        info = await _seed_agents_task(
            factory, status=TaskStatus.RUNNING, with_running_subtask=True
        )
        async with factory() as session:
            run = await session.get(AgentRun, info["run_id"])
            assert run is not None
            run.status = AgentRunStatus.TIMEOUT.value
            run.meta = {"cancel_confirmed": False}
            await session.commit()

            service = TaskService(session)
            unresolved = await service.runs_requiring_stop_confirmation(
                info["task_id"]
            )
            assert [item.id for item in unresolved] == [info["run_id"]]

            run.meta = {"cancel_confirmed": True, "stopped": False}
            await session.commit()
            unresolved = await service.runs_requiring_stop_confirmation(
                info["task_id"]
            )
            assert [item.id for item in unresolved] == [info["run_id"]]

            run.meta = {"cancel_confirmed": True}
            await session.commit()
            unresolved = await service.runs_requiring_stop_confirmation(
                info["task_id"]
            )
            assert unresolved == []

            run.meta = {
                "host_result_receipt": {
                    "status": "timeout",
                    "meta": {"cancel_confirmed": True},
                }
            }
            await session.commit()
            unresolved = await service.runs_requiring_stop_confirmation(
                info["task_id"]
            )
            assert unresolved == []

            run.meta = {
                "host_result_receipt": {
                    "status": "timeout",
                    "meta": {"stopped": False, "cancel_confirmed": True},
                }
            }
            await session.commit()
            unresolved = await service.runs_requiring_stop_confirmation(
                info["task_id"]
            )
            assert [item.id for item in unresolved] == [info["run_id"]]
    finally:
        await engine.dispose()

async def test_reconciler_restores_cancel_when_host_result_lacks_stop_proof(
    tmp_path: Path,
    patched_dispatcher: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Host 终态结果没有停止证明时，恢复器必须走取消对账而非重新入队。"""
    from agent.services import dispatcher as dispatcher_module

    engine, factory = await _make_factory(tmp_path, "recon_host_stop_unproven.db")
    cancel_spawned: list[str] = []
    monkeypatch.setattr(
        dispatcher_module.dispatcher,
        "spawn_cancel_recovery",
        lambda task_id: cancel_spawned.append(task_id),
    )
    try:
        info = await _seed_agents_task(
            factory,
            status=TaskStatus.RUNNING,
            with_running_subtask=True,
            heartbeat_age_seconds=600,
        )
        async with factory() as session:
            run = await session.get(AgentRun, info["run_id"])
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

        reconciler = TaskReconciler(session_factory=factory)
        recovered = await reconciler.run_once()

        assert info["task_id"] in recovered
        assert cancel_spawned == [info["task_id"]]
        assert patched_dispatcher == []

        async with factory() as session:
            service = TaskService(session)
            task = await service.get_task(info["task_id"])
            subtask = await service.get_subtask(info["running_subtask_id"])
            assert task is not None
            assert subtask is not None
            assert task.status == TaskStatus.CANCELLING.value
            assert subtask.status == SubtaskStatus.RUNNING.value
    finally:
        await engine.dispose()

