"""Agent 注册表选人策略单元测试。

覆盖 pick() 的五条硬规则：
    能力匹配、跳过 disabled、跳过 offline/error、能力不匹配返回 None、最空闲优先；
    另外验证 max_concurrency 已满时不再派活。
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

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


class _FakeSocket:
    """假执行器连接：测试里不接收消息。"""

    async def send_json(self, data: dict[str, Any]) -> None:
        """丢弃消息。"""


@pytest.fixture
def online_executors() -> Iterator[Any]:
    """隔离全局在线执行器表，测试里可以安全地注入/移除执行器。"""
    from agent.services.registry import registry as device_registry

    saved = dict(device_registry._devices)
    device_registry._devices.clear()
    yield device_registry
    device_registry._devices.clear()
    device_registry._devices.update(saved)


async def _connect_executor(device_registry: Any, capabilities: list[str]) -> None:
    """注册一台在线执行器（长连接存在即视为 Agent Host 可用）。"""
    from agent.schemas.messages import CapabilityInfo
    from agent.services.registry import DeviceConnection

    await device_registry.register(
        DeviceConnection(
            device_id="mac_test",
            name="mac",
            hostname="test-mac",
            platform="macOS 14.8",
            websocket=_FakeSocket(),
            capabilities=[
                CapabilityInfo(name=name, description="测试能力", risk_level="low")
                for name in capabilities
            ],
        )
    )


async def _add_agent(
    factory: async_sessionmaker[AsyncSession],
    agent_id: str,
    capabilities: list[str],
    *,
    enabled: bool = True,
    status: str = AgentStatus.ONLINE.value,
    max_concurrency: int = 2,
    adapter_type: str = "cli",
    config: dict[str, Any] | None = None,
) -> None:
    """插入一个 Agent 注册记录。"""
    async with factory() as session:
        session.add(
            Agent(
                id=agent_id,
                name=agent_id,
                adapter_type=adapter_type,
                capabilities=capabilities,
                config=config if config is not None else {"command": ["fake-agent"]},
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


async def test_host_agent_skipped_without_online_executor(
    registry_env: tuple[AgentRegistry, async_sessionmaker[AsyncSession]],
    online_executors: Any,
) -> None:
    """host Agent 再匹配，只要没有在线执行器就不能被选中，并给出中文原因。"""
    registry, factory = registry_env
    await _add_agent(
        factory,
        "mac_host",
        ["file_operations"],
        adapter_type="host",
        config={},
    )
    await registry.load_from_db()

    assert await registry.pick("file_operations") is None
    reason = registry.last_unavailable_reason("file_operations")
    assert reason is not None
    assert "Agent Host 未连接" in reason
    assert "xiaoxiao-executor" in reason


async def test_host_agent_selected_with_online_executor(
    registry_env: tuple[AgentRegistry, async_sessionmaker[AsyncSession]],
    online_executors: Any,
) -> None:
    """注入一台在线执行器后，host Agent 恢复参与选择。"""
    registry, factory = registry_env
    await _add_agent(
        factory,
        "mac_host",
        ["file_operations"],
        adapter_type="host",
        config={},
    )
    await registry.load_from_db()
    await _connect_executor(online_executors, ["file_operations"])

    picked = await registry.pick("file_operations")
    assert picked is not None
    assert picked.id == "mac_host"
    assert registry.last_unavailable_reason("file_operations") is None


async def test_host_health_reflects_online_executor(
    registry_env: tuple[AgentRegistry, async_sessionmaker[AsyncSession]],
    online_executors: Any,
) -> None:
    """健康检查：host 无在线执行器 → offline + 原因；有 → online。"""
    registry, factory = registry_env
    await _add_agent(
        factory,
        "mac_host",
        ["file_operations"],
        adapter_type="host",
        config={},
        status=AgentStatus.UNKNOWN.value,
    )
    await registry.load_from_db()

    before = await registry.health("mac_host")
    assert before is not None
    assert before["ok"] is False
    assert before["status"] == AgentStatus.OFFLINE.value
    assert "Agent Host 未连接" in (before["last_error"] or "")

    await _connect_executor(online_executors, ["file_operations"])
    after = await registry.health("mac_host")
    assert after is not None
    assert after["ok"] is True
    assert after["status"] == AgentStatus.ONLINE.value
    assert after["last_error"] is None
