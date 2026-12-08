"""控制中心概览单元测试（阶段 7）。

覆盖聚合口径：任务状态计数、待审批清单、Agent/设备/自动化/记忆统计、
在线设备取进程内连接而非库里 status、运行时长换算。
用独立临时 SQLite + 真实注册表替换（不发真实网络）。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agent.core.utils import utcnow
from agent.db.models import Agent, Automation, Base, Device, Memory, Task
from agent.services.overview import build_overview
from agent.services.registry import DeviceConnection, registry
from tests.conftest import FakeWebSocket

pytestmark = pytest.mark.anyio


@pytest.fixture(autouse=True)
def isolated_event_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """单测不碰全局 event_store。

    它内部缓存了绑定事件循环的引擎；单元测试跑在独立临时循环里，
    一旦真去 replay，这个引擎会活到循环结束之后，把后续用例的 teardown 拖红
    （RuntimeError: Event loop is closed）。事件聚合本身由集成测试覆盖。
    """

    async def _empty() -> list[Any]:
        return []

    monkeypatch.setattr("agent.services.overview._recent_events", _empty)


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """独立临时库。"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'overview.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


@pytest.fixture
def isolated_registry() -> Any:
    """清空在线设备表，测试后恢复（概览的在线口径来自它）。"""
    saved = dict(registry._devices)
    registry._devices.clear()
    yield registry
    registry._devices.clear()
    registry._devices.update(saved)


def _task(task_id: str, status: str, minutes_ago: int = 0) -> Task:
    """造一条任务（created_at 越早越靠前，用来验证审批排序）。"""
    return Task(
        id=task_id,
        title=f"任务 {task_id}",
        user_input=f"做点事 {task_id}",
        conversation_id="conv_1",
        user_id="u",
        status=status,
        created_at=utcnow() - timedelta(minutes=minutes_ago),
    )


async def test_overview_counts_tasks_by_status(
    db: async_sessionmaker[AsyncSession], isolated_registry: Any
) -> None:
    """任务按状态计数，active/bad 是派生口径。"""
    async with db() as session:
        for task_id, status in (
            ("t_run", "running"),
            ("t_plan", "planning"),
            ("t_ok", "succeeded"),
            ("t_fail", "failed"),
            ("t_partial", "partial"),
        ):
            session.add(_task(task_id, status))
        await session.commit()

        data = await build_overview(session)

    assert data["tasks"]["total"] == 5
    assert data["tasks"]["by_status"]["running"] == 1
    assert data["tasks"]["by_status"]["succeeded"] == 1
    # 未出现的状态补 0（前端不用判空）
    assert data["tasks"]["by_status"]["cancelled"] == 0
    assert data["tasks"]["active"] == 2  # running + planning
    assert data["tasks"]["bad"] == 2  # failed + partial


async def test_overview_approvals_sorted_oldest_first(
    db: async_sessionmaker[AsyncSession], isolated_registry: Any
) -> None:
    """待审批只列 awaiting_approval，且等最久的排前面。"""
    async with db() as session:
        session.add(_task("t_new", "awaiting_approval", minutes_ago=1))
        session.add(_task("t_old", "awaiting_approval", minutes_ago=90))
        session.add(_task("t_other", "succeeded"))
        await session.commit()

        data = await build_overview(session)

    assert [item["task_id"] for item in data["approvals"]] == ["t_old", "t_new"]
    assert data["approvals"][0]["user_input"].startswith("做点事")


async def test_overview_agent_and_device_stats(
    db: async_sessionmaker[AsyncSession], isolated_registry: Any
) -> None:
    """Agent 启用/异常计数；设备在线以进程内连接为准，不看库里 status。"""
    async with db() as session:
        session.add(Agent(id="a_on", name="on", enabled=True, status="online"))
        session.add(Agent(id="a_off", name="off", enabled=False, status="unknown"))
        session.add(Agent(id="a_err", name="err", enabled=True, status="error"))
        # 库里写着 online，但没有连接 -> 概览必须报离线（残值不能当在线）
        session.add(Device(id="mac_stale", name="stale", status="online"))
        session.add(Device(id="mac_live", name="live", status="offline"))
        await session.commit()

    await isolated_registry.register(
        DeviceConnection(
            device_id="mac_live",
            name="live",
            hostname="live.local",
            platform="macOS",
            websocket=FakeWebSocket(),
        )
    )

    async with db() as session:
        data = await build_overview(session)

    assert data["agents"]["total"] == 3
    assert data["agents"]["enabled"] == 2
    assert data["agents"]["error"] == 1
    assert data["devices"]["total"] == 2
    assert data["devices"]["online"] == 1
    online = [item for item in data["devices"]["items"] if item["online"]]
    assert online[0]["id"] == "mac_live"


async def test_overview_automation_and_memory_stats(
    db: async_sessionmaker[AsyncSession], isolated_registry: Any
) -> None:
    """自动化启用计数；记忆只统计未过期的，并按作用域分组。"""
    async with db() as session:
        session.add(Automation(id="auto_on", name="on", trigger_type="interval", action="create_task", enabled=True))
        session.add(Automation(id="auto_off", name="off", trigger_type="interval", action="create_task", enabled=False))
        session.add(Memory(id="m1", user_id="u", scope="global", key="k1", value="v1"))
        session.add(Memory(id="m2", user_id="u", scope="project", key="k2", value="v2"))
        session.add(
            Memory(
                id="m3", user_id="u", scope="global", key="k3", value="v3",
                expires_at=utcnow() - timedelta(days=1),
            )
        )
        await session.commit()

        data = await build_overview(session)

    assert data["automations"] == {"total": 2, "enabled": 1}
    assert data["memories"]["total"] == 2
    assert data["memories"]["scopes"] == {"global": 1, "project": 1}


async def test_overview_runtime_uptime(
    db: async_sessionmaker[AsyncSession], isolated_registry: Any
) -> None:
    """运行时长按启动时间换算；没启动时间给 None（不猜）。"""
    async with db() as session:
        started = utcnow() - timedelta(seconds=125)
        data = await build_overview(session, started_at=started, is_leader=True)
        no_start = await build_overview(session)

    assert 120 <= (data["runtime"]["uptime_seconds"] or 0) <= 200
    assert data["runtime"]["leader"] is True
    assert no_start["runtime"]["uptime_seconds"] is None
    assert no_start["runtime"]["leader"] is False


async def test_overview_counts_tools(
    db: async_sessionmaker[AsyncSession], isolated_registry: Any
) -> None:
    """工具数量来自统一注册表（阶段 6 的内置工具已注册）。"""
    from agent.tools.builtins import register_builtins
    from agent.tools.registry import tool_registry

    register_builtins(tool_registry)

    async with db() as session:
        data = await build_overview(session)

    assert data["tools"]["total"] >= 4
