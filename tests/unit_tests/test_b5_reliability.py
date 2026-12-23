"""B5 可靠性：并发幂等、重启恢复、AgentRun 审计、生产校验。

全部用临时 SQLite **文件库**（不是内存库）：并发与重启语义必须和真实部署一致，
内存库会把锁竞争、事务隔离这些最要紧的行为测掉。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from agent.agents.base import AgentResult
from agent.config.settings import PROJECT_ROOT, Settings
from agent.db.models import Agent, AgentRun, Base, ExecutionLog
from agent.schemas.enums import (
    AgentRunStatus,
    AgentStatus,
    ApprovalDecision,
    SubtaskStatus,
    TaskStatus,
)
from agent.schemas.task import SubtaskPlan
from agent.services.task_service import TaskService

pytestmark = pytest.mark.anyio


async def _make_factory(
    tmp_path: Path, name: str
) -> tuple[AsyncEngine, async_sessionmaker[AsyncSession]]:
    """建一个独立的 SQLite 文件库并建表。"""
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / name}",
        # 并发写时等锁，而不是立刻抛 database is locked
        connect_args={"timeout": 30},
    )
    async with engine.begin() as conn:
        await conn.exec_driver_sql("PRAGMA journal_mode=WAL")
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


def _plan(sid: str, *, requires_approval: bool = False) -> SubtaskPlan:
    """构造一个测试用子任务计划。"""
    return SubtaskPlan(
        id=sid,
        title=f"子任务 {sid}",
        description=f"执行 {sid}",
        capability="code_analysis",
        requires_approval=requires_approval,
    )


async def _seed_started_subtask(
    factory: async_sessionmaker[AsyncSession],
) -> tuple[str, str, str]:
    """建任务 + 一个已开跑的子任务，返回 (task_id, subtask_id, run_id)。"""
    async with factory() as session:
        session.add(
            Agent(
                id="agent_a",
                name="agent_a",
                adapter_type="cli",
                capabilities=["code_analysis"],
                config={},
                enabled=True,
                status=AgentStatus.ONLINE.value,
                max_concurrency=1,
                timeout_seconds=60,
            )
        )
        service = TaskService(session)
        conversation = await service.create_conversation("B5 可靠性")
        task = await service.create_task("B5 可靠性", conversation.id)
        task.orchestrator_mode = "agents"
        await service.mark_planning(task)
        rows = await service.store_subtasks(task.id, [_plan("s1")])
        subtask_id = rows[0].id
        await service.record_approval(task, ApprovalDecision.APPROVE)
        await service.transition(task, TaskStatus.RUNNING)
        await service.transition_subtask(subtask_id, SubtaskStatus.READY)
        await service.transition_subtask(subtask_id, SubtaskStatus.ASSIGNED)
        run = await service.start_run(subtask_id, "agent_a", 1)
        assert run is not None
        return task.id, subtask_id, run.id


# ---------------------------------------------------------------- 3. 幂等并发
async def test_start_run_only_one_winner_under_concurrency(tmp_path: Path) -> None:
    """同一 (subtask, attempt) 并发 8 个协程：只有 1 个拿到 run。"""
    engine, factory = await _make_factory(tmp_path, "idempotency.db")
    try:
        async with factory() as session:
            session.add(
                Agent(
                    id="agent_a",
                    name="agent_a",
                    adapter_type="cli",
                    capabilities=["code_analysis"],
                    config={},
                    enabled=True,
                    status=AgentStatus.ONLINE.value,
                    max_concurrency=1,
                    timeout_seconds=60,
                )
            )
            service = TaskService(session)
            conversation = await service.create_conversation("并发幂等")
            task = await service.create_task("并发幂等", conversation.id)
            task.orchestrator_mode = "agents"
            await service.mark_planning(task)
            rows = await service.store_subtasks(task.id, [_plan("s1")])
            subtask_id = rows[0].id
            await service.transition_subtask(subtask_id, SubtaskStatus.READY)
            await service.transition_subtask(subtask_id, SubtaskStatus.ASSIGNED)

        async def attempt() -> AgentRun | None:
            """每个协程用自己的 session，真实模拟多调度路径同时抢。"""
            async with factory() as session:
                return await TaskService(session).start_run(
                    subtask_id, "agent_a", 1
                )

        results = await asyncio.gather(*(attempt() for _ in range(8)))
        winners = [row for row in results if row is not None]
        assert len(winners) == 1, f"只能有 1 个赢家，实际 {len(winners)} 个"

        async with factory() as session:
            runs = (
                await session.scalars(
                    select(AgentRun).where(AgentRun.subtask_id == subtask_id)
                )
            ).all()
            assert len(runs) == 1
            assert runs[0].id == winners[0].id
            assert runs[0].idempotency_key == f"{subtask_id}:1"

            subtask = await TaskService(session).get_subtask(subtask_id)
            assert subtask is not None
            assert subtask.status == SubtaskStatus.RUNNING.value
    finally:
        await engine.dispose()


# ---------------------------------------------------------------- 4. 重启恢复
async def test_startup_recovery_preserves_agents_task_for_reconciler(tmp_path: Path) -> None:
    """启动对账保留 agents 活跃任务，由租约恢复器在确认失联后接管。"""
    engine, factory = await _make_factory(tmp_path, "recover.db")
    try:
        async with factory() as session:
            session.add(
                Agent(
                    id="agent_a",
                    name="agent_a",
                    adapter_type="cli",
                    capabilities=["code_analysis"],
                    config={},
                    enabled=True,
                    status=AgentStatus.ONLINE.value,
                    max_concurrency=1,
                    timeout_seconds=60,
                )
            )
            service = TaskService(session)
            conversation = await service.create_conversation("重启恢复")
            task = await service.create_task("重启恢复", conversation.id)
            task.orchestrator_mode = "agents"
            await service.mark_planning(task)
            rows = await service.store_subtasks(
                task.id, [_plan("s1"), _plan("s2", requires_approval=True)]
            )
            running_subtask, blocked_subtask = rows
            await service.record_approval(task, ApprovalDecision.APPROVE)
            await service.transition(task, TaskStatus.RUNNING)

            await service.transition_subtask(running_subtask.id, SubtaskStatus.READY)
            await service.transition_subtask(running_subtask.id, SubtaskStatus.ASSIGNED)
            run = await service.start_run(running_subtask.id, "agent_a", 1)
            assert run is not None
            await service.transition_subtask(
                blocked_subtask.id,
                SubtaskStatus.BLOCKED,
                error="等待子任务级审批",
            )
            task_id = task.id
            running_id = running_subtask.id
            blocked_id = blocked_subtask.id
            run_id = run.id

        async with factory() as session:
            recovered = await TaskService(session).recover_interrupted()
            assert recovered == []

        async with factory() as session:
            service = TaskService(session)
            task = await service.get_task(task_id)
            assert task is not None
            assert task.status == TaskStatus.RUNNING.value

            running = await service.get_subtask(running_id)
            assert running is not None
            assert running.status == SubtaskStatus.RUNNING.value

            blocked = await service.get_subtask(blocked_id)
            assert blocked is not None
            assert blocked.status == SubtaskStatus.BLOCKED.value
            assert blocked.error == "等待子任务级审批"

            run = await session.get(AgentRun, run_id, populate_existing=True)
            assert run is not None
            assert run.status == AgentRunStatus.RUNNING.value
    finally:
        await engine.dispose()


async def test_startup_recovery_preserves_aggregating_agents_task(tmp_path: Path) -> None:
    """aggregating 的 agents 任务也交给恢复器，不能启动时直接收成 partial。"""
    engine, factory = await _make_factory(tmp_path, "recover_agg.db")
    try:
        async with factory() as session:
            service = TaskService(session)
            conversation = await service.create_conversation("聚合恢复")
            task = await service.create_task("聚合恢复", conversation.id)
            task.orchestrator_mode = "agents"
            await service.mark_planning(task)
            await service.store_subtasks(task.id, [_plan("s1")])
            await service.record_approval(task, ApprovalDecision.APPROVE)
            await service.transition(task, TaskStatus.RUNNING)
            await service.transition(task, TaskStatus.AGGREGATING)
            task_id = task.id

        async with factory() as session:
            recovered = await TaskService(session).recover_interrupted()
            assert recovered == []

        async with factory() as session:
            task = await TaskService(session).get_task(task_id)
            assert task is not None
            assert task.status == TaskStatus.AGGREGATING.value
    finally:
        await engine.dispose()


# ---------------------------------------------------------------- 7. 审计
async def test_finish_run_writes_agent_run_audit_once(tmp_path: Path) -> None:
    """每次 run 结束写一条 kind=agent_run 日志；已终态的 run 不重复写。"""
    engine, factory = await _make_factory(tmp_path, "audit.db")
    try:
        task_id, _subtask_id, run_id = await _seed_started_subtask(factory)

        async with factory() as session:
            service = TaskService(session)
            await service.finish_run(
                run_id,
                AgentResult(
                    status=AgentRunStatus.COMPLETED,
                    output="完成",
                    exit_code=0,
                ),
            )
            # 重复结算不能产生第二条审计
            await service.finish_run(
                run_id,
                AgentResult(
                    status=AgentRunStatus.FAILED,
                    output="重复",
                    error="重复结算",
                ),
            )

        async with factory() as session:
            logs = (
                await session.scalars(
                    select(ExecutionLog).where(
                        ExecutionLog.task_id == task_id,
                        ExecutionLog.kind == "agent_run",
                    )
                )
            ).all()
            assert len(logs) == 1
            message = logs[0].message
            assert "agent=agent_a" in message
            assert "attempt=1" in message
            assert "status=completed" in message
            assert "耗时=" in message
            assert "退出码=0" in message
            assert "exit_code=0" in message

            run = await session.get(AgentRun, run_id, populate_existing=True)
            assert run is not None
            assert run.status == AgentRunStatus.COMPLETED.value
    finally:
        await engine.dispose()


async def test_cancel_open_runs_writes_audit_once(tmp_path: Path) -> None:
    """批量取消开着的 run 时，也要补一条 agent_run 审计。"""
    engine, factory = await _make_factory(tmp_path, "cancel_audit.db")
    try:
        task_id, _subtask_id, run_id = await _seed_started_subtask(factory)

        async with factory() as session:
            service = TaskService(session)
            assert await service.cancel_open_runs(task_id, error="用户取消") == 1

        async with factory() as session:
            run = await session.get(AgentRun, run_id, populate_existing=True)
            assert run is not None
            assert run.status == AgentRunStatus.CANCELLED.value

            logs = (
                await session.scalars(
                    select(ExecutionLog).where(
                        ExecutionLog.task_id == task_id,
                        ExecutionLog.kind == "agent_run",
                    )
                )
            ).all()
            assert len(logs) == 1
            assert "status=cancelled" in logs[0].message
            assert "退出码=无" in logs[0].message
    finally:
        await engine.dispose()


# ---------------------------------------------------------------- 5. 生产校验
def test_production_agents_mode_requires_enabled_agent() -> None:
    """生产 + agents 模式：一个启用的 Agent 都没有时启动失败，并给修复提示。"""
    base: dict[str, Any] = {
        "app_env": "production",
        "api_token": "a" * 32,
        "device_token": "b" * 32,
        "notify_channel": "webhook",
        "host": "127.0.0.1",
        "orchestrator_mode": "agents",
    }
    settings = Settings(**base)
    with pytest.raises(RuntimeError) as excinfo:
        settings.validate_for_production(enabled_agent_count=0)

    message = str(excinfo.value)
    assert "启用的 Agent" in message
    assert "config/agents.yaml" in message
    assert "xiaoxiao agents enable" in message

    # 有启用的 Agent 就通过
    settings.validate_for_production(enabled_agent_count=1)

    # local 模式不要求 Agent
    local = Settings(**{**base, "orchestrator_mode": "local"})
    local.validate_for_production(enabled_agent_count=0)




@pytest.mark.anyio
async def test_alembic_upgrade_does_not_disable_existing_loggers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """测试进程内执行 Alembic 迁移，不得禁用项目已有 logger。"""
    import logging

    from agent.config.settings import get_settings

    database_path = tmp_path / "logger_regression.db"
    monkeypatch.setenv(
        "DATABASE_URL", f"sqlite+aiosqlite:///{database_path}"
    )
    get_settings.cache_clear()

    logger = logging.getLogger("agent.tests.alembic_logger_regression")
    previous_disabled = logger.disabled
    logger.disabled = False
    existing_loggers = {
        name: item.disabled
        for name, item in logging.root.manager.loggerDict.items()
        if isinstance(item, logging.Logger)
    }
    try:
        config = Config(str(PROJECT_ROOT / "alembic.ini"))
        await asyncio.to_thread(command.upgrade, config, "head")
        current_loggers = {
            name: item.disabled
            for name, item in logging.root.manager.loggerDict.items()
            if isinstance(item, logging.Logger)
        }
        assert all(
            current_loggers.get(name) == disabled
            for name, disabled in existing_loggers.items()
        )
    finally:
        logger.disabled = previous_disabled
        get_settings.cache_clear()


async def test_startup_fails_in_production_without_enabled_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实启动路径：生产 + agents + 库/配置里都没有 Agent → lifespan 直接抛错。"""
    config = tmp_path / "agents.yaml"
    config.write_text("agents: []\n", encoding="utf-8")

    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("API_TOKEN", "a" * 32)
    monkeypatch.setenv("DEVICE_TOKEN", "b" * 32)
    monkeypatch.setenv("NOTIFY_CHANNEL", "webhook")
    monkeypatch.setenv("HOST", "127.0.0.1")
    monkeypatch.setenv("ORCHESTRATOR_MODE", "agents")
    monkeypatch.setenv("AGENT_CONFIG_PATH", str(config))
    monkeypatch.setenv(
        "DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'prod_empty.db'}"
    )

    from agent.config.settings import get_settings

    get_settings.cache_clear()

    # 生产启动门禁要求 Alembic 已到 head；先迁移这项测试自己的临时库，
    # 避免该测试只验证到新门禁，而永远走不到「没有启用 Agent」的原始断言。
    alembic_config = Config(str(PROJECT_ROOT / "alembic.ini"))
    await asyncio.to_thread(command.upgrade, alembic_config, "head")

    from agent.db import session as db

    await db.close_db()
    db._engine = None
    db._session_factory = None

    from agent.api.main import create_app, lifespan

    app = create_app()
    try:
        with pytest.raises(RuntimeError, match="启用的 Agent"):
            async with lifespan(app):
                pass
    finally:
        await db.close_db()
        db._engine = None
        db._session_factory = None
        get_settings.cache_clear()
