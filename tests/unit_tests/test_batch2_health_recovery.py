"""批次 2：健康检查真正探适配器、名额计数对账、重启后清理孤儿运行。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agent.agents.registry import AgentRegistry
from agent.db.models import Agent, AgentRun, Base
from agent.schemas.enums import AgentRunStatus, AgentStatus
from agent.services.health_scheduler import HealthScheduler

pytestmark = pytest.mark.anyio


class _FakeWS:
    """只记录 sent 的假 WebSocket。"""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_json(self, data: dict[str, Any]) -> None:
        self.sent.append(data)


@pytest.fixture
async def env(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[dict[str, Any]]:
    """独立库 + 独立注册表 + 独立设备表。"""
    from agent.config.settings import get_settings

    monkeypatch.setenv("HEALTH_CHECK_INTERVAL_SECONDS", "0")
    monkeypatch.setenv("ALLOWED_ROOTS", str(tmp_path))
    get_settings.cache_clear()

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'health.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory: async_sessionmaker[AsyncSession] = async_sessionmaker(engine, expire_on_commit=False)
    registry = AgentRegistry(session_factory=factory)

    # 设备表与 ws 路由里的 session 工厂都指向测试库
    from agent.api.routes import ws as ws_routes
    from agent.services.registry import registry as device_registry

    monkeypatch.setattr(ws_routes, "get_session_factory", lambda: factory)

    async def add_agent(row: dict[str, Any]) -> None:
        async with factory() as session:
            session.add(
                Agent(
                    id=str(row["id"]),
                    name=str(row["id"]),
                    adapter_type=str(row.get("adapter_type", "cli")),
                    capabilities=list(row.get("capabilities") or []),
                    config=dict(row.get("config") or {}),
                    enabled=bool(row.get("enabled", True)),
                    status=str(row.get("status", AgentStatus.UNKNOWN.value)),
                    max_concurrency=int(row.get("max_concurrency", 1)),
                    timeout_seconds=int(row.get("timeout_seconds", 60)),
                    permission_ceiling=dict(row.get("permission_ceiling") or {}),
                    active_runs=int(row.get("active_runs", 0)),
                )
            )
            await session.commit()
        await registry.load_from_db()

    yield {"factory": factory, "registry": registry, "add_agent": add_agent}

    for device in device_registry.list():
        device_registry.unregister(device.device_id)
    await engine.dispose()
    get_settings.cache_clear()


async def test_cli_health_reports_missing_binary(env: dict[str, Any]) -> None:
    """命令配着但可执行文件不存在：必须是 error，而不是「注册信息完整」。"""
    await env["add_agent"](
        {
            "id": "ghost",
            "adapter_type": "cli",
            "capabilities": ["code_edit"],
            "config": {"command": ["definitely-not-installed-xyz", "{prompt}"]},
        }
    )

    result = await env["registry"].health("ghost")

    assert result is not None
    assert result["ok"] is False
    assert result["status"] == AgentStatus.ERROR.value
    assert "definitely-not-installed-xyz" in (result["last_error"] or "")


async def test_host_health_follows_executor(env: dict[str, Any]) -> None:
    """host 型 Agent 的可用性跟着执行器走，并且尊重执行器上报的 agent_ids。"""
    from agent.services.registry import DeviceConnection
    from agent.services.registry import registry as device_registry

    await env["add_agent"](
        {
            "id": "claude_code",
            "adapter_type": "host",
            "capabilities": ["code_edit"],
            "config": {"device_id": ""},
        }
    )

    before = await env["registry"].health("claude_code")
    assert before is not None
    assert before["status"] == AgentStatus.OFFLINE.value

    websocket = _FakeWS()
    connection = DeviceConnection(
        device_id="mac_health",
        name="mac",
        hostname="host",
        platform="macOS",
        websocket=websocket,
        agent_ids=["claude_code"],
    )
    await device_registry.register(connection)
    try:
        assert (await env["registry"].health("claude_code"))["status"] == AgentStatus.ONLINE.value
    finally:
        device_registry.unregister("mac_health")

    # 执行器在线，但本机没配这个 Agent → 仍然不可用
    websocket2 = _FakeWS()
    await device_registry.register(
        DeviceConnection(
            device_id="mac_no_agent",
            name="mac",
            hostname="host",
            platform="macOS",
            websocket=websocket2,
            agent_ids=["hermes"],
        )
    )
    try:
        after = await env["registry"].health("claude_code")
        assert after is not None
        assert after["status"] == AgentStatus.OFFLINE.value
        assert "未配置 Agent claude_code" in (after["last_error"] or "")
    finally:
        device_registry.unregister("mac_no_agent")


async def test_health_busy_when_slots_full(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """名额占满：可达但 busy，前端不该显示「空闲可派」。"""
    # 用 /bin/sh 当"可执行文件"，并把它加进白名单（真实存在的二进制）
    monkeypatch.setenv("AGENT_ALLOWED_BINARIES", "sh")
    from agent.config.settings import get_settings

    get_settings.cache_clear()
    await env["add_agent"](
        {
            "id": "solo",
            "adapter_type": "cli",
            "capabilities": ["code_edit"],
            "config": {"command": ["sh"]},
            "max_concurrency": 1,
            "active_runs": 1,
        }
    )

    result = await env["registry"].health("solo")

    assert result is not None
    assert result["ok"] is True
    assert result["status"] == AgentStatus.BUSY.value


async def test_health_scheduler_run_once_checks_every_agent(env: dict[str, Any]) -> None:
    """巡检一次覆盖全部 Agent，结论写回库（内存快照同步更新）。"""
    await env["add_agent"](
        {
            "id": "solo",
            "adapter_type": "cli",
            "capabilities": ["code_edit"],
            "config": {"command": ["definitely-not-installed-xyz"]},
        }
    )

    results = await HealthScheduler.run_once(env["registry"])

    assert results["solo"] == AgentStatus.ERROR.value
    record = env["registry"].get("solo")
    assert record is not None and record.last_error


async def test_sync_active_runs_recomputes_from_running_runs(env: dict[str, Any]) -> None:
    """进程被杀留下的僵尸名额：启动对账按 running run 重算。"""
    await env["add_agent"](
        {
            "id": "solo",
            "adapter_type": "cli",
            "capabilities": ["code_edit"],
            "config": {"command": ["sh"]},
            "active_runs": 3,  # 漂移：实际一个都没在跑
        }
    )
    async with env["factory"]() as session:
        session.add(
            AgentRun(
                id="run_stale",
                task_id="task_x",
                subtask_id="sub_x",
                agent_id="solo",
                attempt=1,
                idempotency_key="sub_x:1",
                status=AgentRunStatus.RUNNING.value,
            )
        )
        await session.commit()

    fixed = await env["registry"].sync_active_runs()

    assert fixed == 1
    async with env["factory"]() as session:
        agent = await session.get(Agent, "solo")
        assert agent is not None
        assert agent.active_runs == 1


async def test_orphan_runs_cancelled_on_register(env: dict[str, Any]) -> None:
    """云端重启后本机还在跑的 run：注册时下发 agent.cancel；仍在跑的 run 不动。"""
    from agent.api.routes.ws import _cancel_orphan_runs
    from agent.services.registry import DeviceConnection
    from agent.services.registry import registry as device_registry

    async with env["factory"]() as session:
        session.add_all(
            [
                AgentRun(
                    id="run_finished",
                    task_id="task_x",
                    subtask_id="sub_x",
                    agent_id="solo",
                    attempt=1,
                    idempotency_key="sub_x:1",
                    status=AgentRunStatus.FAILED.value,
                ),
                AgentRun(
                    id="run_alive",
                    task_id="task_x",
                    subtask_id="sub_y",
                    agent_id="solo",
                    attempt=1,
                    idempotency_key="sub_y:1",
                    status=AgentRunStatus.RUNNING.value,
                ),
            ]
        )
        await session.commit()

    websocket = _FakeWS()
    await device_registry.register(
        DeviceConnection(
            device_id="mac_orphan",
            name="mac",
            hostname="host",
            platform="macOS",
            websocket=websocket,
        )
    )
    try:
        await _cancel_orphan_runs("mac_orphan", ["run_finished", "run_alive", "run_unknown"])
    finally:
        device_registry.unregister("mac_orphan")

    cancelled = {
        (item.get("payload") or {}).get("run_id")
        for item in websocket.sent
        if item.get("type") == "agent.cancel"
    }
    assert cancelled == {"run_finished", "run_unknown"}
    assert "run_alive" not in cancelled
