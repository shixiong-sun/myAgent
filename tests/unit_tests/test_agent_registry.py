"""Agent 注册表选人策略单元测试。

覆盖 pick() 的五条硬规则：
    能力匹配、跳过 disabled、跳过 offline/error、能力不匹配返回 None、最空闲优先；
    另外验证 max_concurrency 已满时不再派活。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agent.agents.registry import AgentRegistry
from agent.db.models import Agent, AgentRun, Base
from agent.schemas.enums import AgentRunStatus, AgentStatus

pytestmark = pytest.mark.anyio


@pytest.fixture
async def registry_env(
    tmp_path: Path,
) -> AsyncIterator[tuple[AgentRegistry, async_sessionmaker[AsyncSession]]]:
    """独立的临时 SQLite 库 + 注册表实例。"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'agents_test.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield AgentRegistry(session_factory=factory), factory
    await engine.dispose()


async def _add_agent(
    factory: async_sessionmaker[AsyncSession],
    agent_id: str,
    capabilities: list[str],
    *,
    enabled: bool = True,
    status: str = AgentStatus.ONLINE.value,
    max_concurrency: int = 2,
) -> None:
    """插入一个 Agent 注册记录。"""
    async with factory() as session:
        session.add(
            Agent(
                id=agent_id,
                name=agent_id,
                adapter_type="cli",
                capabilities=capabilities,
                config={"command": ["fake-agent"]},
                enabled=enabled,
                status=status,
                max_concurrency=max_concurrency,
                timeout_seconds=60,
            )
        )
        await session.commit()


async def _add_running(
    factory: async_sessionmaker[AsyncSession], agent_id: str, run_id: str
) -> None:
    """给某 Agent 记一条 running 的 AgentRun（只用于计算负载）。"""
    async with factory() as session:
        session.add(
            AgentRun(
                id=run_id,
                task_id="task_1",
                subtask_id=f"sub_{run_id}",
                agent_id=agent_id,
                attempt=1,
                status=AgentRunStatus.RUNNING.value,
                idempotency_key=run_id,
            )
        )
        await session.commit()


async def test_pick_hit(
    registry_env: tuple[AgentRegistry, async_sessionmaker[AsyncSession]],
) -> None:
    """能力匹配且状态在线：命中该 Agent。"""
    registry, factory = registry_env
    await _add_agent(factory, "claude_code", ["code_edit", "code_analysis"])
    await registry.load_from_db()

    picked = await registry.pick("code_edit")
    assert picked is not None
    assert picked.id == "claude_code"


async def test_pick_skips_disabled(
    registry_env: tuple[AgentRegistry, async_sessionmaker[AsyncSession]],
) -> None:
    """disabled 的 Agent 再匹配也不能被选中。"""
    registry, factory = registry_env
    await _add_agent(factory, "a_disabled", ["code_edit"], enabled=False)
    await _add_agent(factory, "b_enabled", ["code_edit"], enabled=True)
    await registry.load_from_db()

    picked = await registry.pick("code_edit")
    assert picked is not None
    assert picked.id == "b_enabled"


async def test_pick_skips_offline(
    registry_env: tuple[AgentRegistry, async_sessionmaker[AsyncSession]],
) -> None:
    """offline 的 Agent 不能接活，应该选在线的那个。"""
    registry, factory = registry_env
    await _add_agent(factory, "a_offline", ["code_edit"], status=AgentStatus.OFFLINE.value)
    await _add_agent(factory, "b_online", ["code_edit"], status=AgentStatus.ONLINE.value)
    await registry.load_from_db()

    picked = await registry.pick("code_edit")
    assert picked is not None
    assert picked.id == "b_online"


async def test_pick_capability_mismatch_returns_none(
    registry_env: tuple[AgentRegistry, async_sessionmaker[AsyncSession]],
) -> None:
    """没有任何 Agent 支持该能力时返回 None（调度器据此把子任务判 failed）。"""
    registry, factory = registry_env
    await _add_agent(factory, "claude_code", ["code_edit"])
    await registry.load_from_db()

    assert await registry.pick("research") is None


async def test_pick_least_busy_first(
    registry_env: tuple[AgentRegistry, async_sessionmaker[AsyncSession]],
) -> None:
    """两个都可用时，running run 数少的优先（不受 ID 排序干扰）。"""
    registry, factory = registry_env
    # ID 升序时 aaa 在前；故意让 aaa 更忙，验证不是按 ID 选
    await _add_agent(factory, "agent_aaa", ["code_edit"], max_concurrency=3)
    await _add_agent(factory, "agent_zzz", ["code_edit"], max_concurrency=3)
    await _add_running(factory, "agent_aaa", "run_1")
    await registry.load_from_db()

    picked = await registry.pick("code_edit")
    assert picked is not None
    assert picked.id == "agent_zzz"


async def test_pick_respects_max_concurrency(
    registry_env: tuple[AgentRegistry, async_sessionmaker[AsyncSession]],
) -> None:
    """已跑满 max_concurrency 的 Agent 不再接新活。"""
    registry, factory = registry_env
    await _add_agent(factory, "solo", ["code_edit"], max_concurrency=1)
    await _add_running(factory, "solo", "run_full")
    await registry.load_from_db()

    assert await registry.pick("code_edit") is None
