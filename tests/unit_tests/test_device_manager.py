"""统一设备管理单元测试（阶段 3）。

覆盖：设备视图（DB 资料 + 在线态 + 能力 + Agent + 工作区）、权限取交、
任务→设备追踪、upsert_device 新字段落库。用独立临时 SQLite，register 用假连接。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agent.db.models import Agent, AgentRun, Base, Device, Workspace
from agent.services.device_manager import DeviceManager
from agent.services.registry import DeviceConnection, registry
from agent.services.task_service import TaskService
from tests.conftest import FakeWebSocket

pytestmark = pytest.mark.anyio


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """独立临时库。"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'devices.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


@pytest.fixture
def isolated_registry() -> Any:
    """清空在线设备表，测试后恢复。"""
    saved = dict(registry._devices)
    registry._devices.clear()
    yield registry
    registry._devices.clear()
    registry._devices.update(saved)


async def test_device_view_merges_db_and_online(
    db: async_sessionmaker[AsyncSession], isolated_registry: Any
) -> None:
    """视图合并 DB 资料 + 在线连接 + 能力 + Agent + 工作区。"""
    async with db() as session:
        service = TaskService(session)
        await service.upsert_device(
            "mac_1", "My Mac", "mac.local", "macOS 14",
            [{"name": "disk.usage", "description": "磁盘", "risk_level": "low"}],
            agent_ids=["claude_code"], active_runs=["run_1"],
            system_info={"cpu": "arm64", "mem_gb": 8},
            permission_ceiling={"writes": True, "bash": False},
            supports_workspaces=True,
        )
        session.add(Workspace(id="ws_1", kind="worktree", path="/tmp/wt", agent_id="claude_code"))
        await session.commit()

        # 注册一台在线连接（带一个能力）
        from agent.schemas.messages import CapabilityInfo

        await registry.register(
            DeviceConnection(
                device_id="mac_1", name="My Mac", hostname="mac.local", platform="macOS 14",
                websocket=FakeWebSocket(),
                capabilities=[CapabilityInfo(name="disk.usage", description="磁盘", risk_level="low")],
                agent_ids=["claude_code"], active_runs=["run_2"],
            )
        )

        view = await DeviceManager(session).view("mac_1")
        assert view is not None
        assert view["online"] is True
        assert view["system_info"]["cpu"] == "arm64"
        assert view["agent_ids"] == ["claude_code"]
        assert view["permission_ceiling"] == {"writes": True, "bash": False}
        assert view["supports_workspaces"] is True
        assert view["active_runs"] == ["run_2"]  # 在线连接优先
        assert [cap["name"] for cap in view["capabilities"]] == ["disk.usage"]
        assert [ws["id"] for ws in view["workspaces"]] == ["ws_1"]


async def test_effective_permissions_intersection(
    db: async_sessionmaker[AsyncSession],
) -> None:
    """权限取交：设备 ceiling 说不行就是不行。"""
    async with db() as session:
        await TaskService(session).upsert_device(
            "mac_2", "Mac", "", "", [],
            permission_ceiling={"writes": True, "bash": False},
        )
        manager = DeviceManager(session)
        result = await manager.effective_permissions(
            "mac_2", {"writes": True, "bash": True}
        )
        assert result == {"writes": True, "bash": False}


async def test_tasks_on_device(db: async_sessionmaker[AsyncSession]) -> None:
    """任务→设备追踪：只返回 config.device_id 指向该设备的 AgentRun。"""
    async with db() as session:
        session.add_all([
            Agent(id="a_mac", name="Mac Agent", config={"device_id": "mac_3"}),
            Agent(id="a_other", name="Other Agent", config={"device_id": "other"}),
        ])
        await session.flush()
        session.add_all([
            AgentRun(id="r1", task_id="t1", subtask_id="s1", agent_id="a_mac", attempt=1, status="completed"),
            AgentRun(id="r2", task_id="t2", subtask_id="s2", agent_id="a_other", attempt=1, status="completed"),
        ])
        await session.commit()

        runs = await DeviceManager(session).tasks_on("mac_3")
        assert [run["run_id"] for run in runs] == ["r1"]


async def test_upsert_device_preserves_fields_on_empty_report(
    db: async_sessionmaker[AsyncSession],
) -> None:
    """老执行器不上报新字段时，已有值不被清空（兼容）。"""
    async with db() as session:
        service = TaskService(session)
        await service.upsert_device("mac_4", "M", "", "", [], agent_ids=["claude_code"])
        await service.upsert_device("mac_5", "M", "", "", [])  # 另一个设备
        await service.upsert_device("mac_4", "M", "", "", [])  # 老执行器重报，不带新字段
        device = await session.get(Device, "mac_4")
        assert device is not None
        assert device.agent_ids == ["claude_code"]
