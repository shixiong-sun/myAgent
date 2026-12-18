"""B11：调度器走真实 CLIAdapter（不 monkeypatch 适配器）。

只替换数据库/注册表这些「运行环境」，适配器工厂与子进程执行全部是真的：
    PATH 前置 tmp/bin/claude（fake_agent 的副本）→ shutil.which 命中
    → asyncio.create_subprocess_exec 拉起真进程 → 输出/退出码落库。
真实模型仍被禁用（汇总走代码兜底），避免测试联网。
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agent.agents.registry import AgentRegistry, seed_agents_from_config
from agent.config.settings import get_settings
from agent.db.models import AgentRun, Base
from agent.schemas.enums import ApprovalDecision
from agent.schemas.task import SubtaskPlan
from agent.services.dispatcher import _active_runs, dispatcher
from agent.services.task_service import TaskService
from tests.integration_tests.real_process_helpers import install_fake_claude

pytestmark = pytest.mark.anyio


@pytest.fixture
async def real_dispatch_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[dict[str, Any]]:
    """独立 SQLite + 真实注册表/真实适配器；PATH 指向假 claude 可执行文件。"""
    monkeypatch.setenv("ORCHESTRATOR_MODE", "agents")
    monkeypatch.setenv("NOTIFY_CHANNEL", "log")
    monkeypatch.setenv("ALLOWED_ROOTS", str(tmp_path))
    # 这个测试进程自己就是「执行机」：必须用 cli 版配置，否则 claude_code 会被路由成 host
    from tests.conftest import write_cli_agents_config

    monkeypatch.setenv(
        "AGENT_CONFIG_PATH", str(write_cli_agents_config(tmp_path))
    )
    bin_dir = install_fake_claude(tmp_path)
    monkeypatch.setenv(
        "PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
    )

    get_settings.cache_clear()

    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'dispatch_real.db'}"
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    # 用仓库里真实的 config/agents.yaml 播种（claude_code 等四条）
    async with factory() as session:
        seeded = await seed_agents_from_config(session)
    assert seeded == 4, "真实 agents.yaml 应播种四条 Agent"
    registry = AgentRegistry(session_factory=factory)
    await registry.load_from_db()

    # 只改「用哪个库」：适配器工厂 build_adapter 一行都没动
    monkeypatch.setattr(
        "agent.services.dispatcher.get_session_factory", lambda: factory
    )
    monkeypatch.setattr(
        "agent.services.result_service.get_session_factory", lambda: factory
    )
    monkeypatch.setattr(
        "agent.services.monitor.get_session_factory", lambda: factory
    )
    monkeypatch.setattr("agent.services.dispatcher.agent_registry", registry)

    def _no_real_llm(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("测试禁用真实模型调用")

    monkeypatch.setattr("agent.workflow.aggregator.build_llm", _no_real_llm)

    from agent.services.monitor import task_event_bus

    task_event_bus.reset()
    _active_runs.clear()
    yield {"factory": factory, "registry": registry, "bin_dir": bin_dir}

    _active_runs.clear()
    registry._agents.clear()
    task_event_bus.reset()
    await engine.dispose()
    get_settings.cache_clear()


async def _make_approved_task(
    factory: async_sessionmaker[AsyncSession],
) -> str:
    """建任务 + 一个 code_review 子任务 + 计划级审批。"""
    async with factory() as session:
        service = TaskService(session)
        conversation = await service.create_conversation("真实适配器")
        task = await service.create_task("审查代码改动", conversation.id)
        await service.mark_planning(task)
        await service.store_subtasks(
            task.id,
            [
                SubtaskPlan(
                    id="s1",
                    title="审查代码",
                    description="阅读改动并给出审查结论",
                    capability="code_review",
                )
            ],
        )
        await service.record_approval(
            task, ApprovalDecision.APPROVE, plan_hash=task.plan_hash
        )
        return task.id


async def test_dispatch_orchestrated_runs_real_cli_subprocess(
    real_dispatch_env: dict[str, Any],
) -> None:
    """完整调度：真 CLIAdapter 拉起 tmp/bin/claude，输出与退出码真实落库。"""
    factory: async_sessionmaker[AsyncSession] = real_dispatch_env["factory"]
    task_id = await _make_approved_task(factory)

    await dispatcher.dispatch_orchestrated(task_id)

    async with factory() as session:
        service = TaskService(session)
        task = await service.get_task(task_id)
        subtasks = await service.list_subtasks(task_id)
        runs = list(
            (
                await session.scalars(
                    select(AgentRun)
                    .where(AgentRun.task_id == task_id)
                    .order_by(AgentRun.attempt)
                )
            ).all()
        )

    assert task is not None
    assert task.status == "succeeded"
    assert [row.status for row in subtasks] == ["completed"]
    assert len(runs) == 1
    run = runs[0]

    # 真子进程的痕迹：完成状态、退出码 0、输出与 claude JSON 解析字段都在
    assert run.status == "completed"
    assert run.exit_code == 0
    assert run.agent_id == "claude_code"
    assert "claude 假结果" in (run.output or "")
    assert run.external_run_id == "sess_fake_001"
    assert run.meta["session_id"] == "sess_fake_001"
    # 适配器把具体可执行文件解析成绝对路径写进审计 meta：证明走的是真实 CLIAdapter
    assert str(run.meta["binary"]).endswith("/bin/claude")
    assert "全部成功" in (task.result_summary or "")
