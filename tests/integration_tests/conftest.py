"""集成测试公共夹具：独立 SQLite + 独立应用实例 + 假执行器。

每个测试一份库、一份应用，互不干扰；令牌与允许目录都指向临时目录，
所以测试永远不会碰到用户真实的 data/jarvis.db 或主目录。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from tests.conftest import FakeWebSocket


@pytest.fixture
async def client(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncClient]:
    """每个测试一份独立的 SQLite 库 + 独立的应用实例。"""
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'jarvis_test.db'}")
    monkeypatch.setenv("API_TOKEN", "test_token")
    monkeypatch.setenv("ALLOWED_ROOTS", str(tmp_path))
    # 通知只写日志：测试时不要弹系统通知
    monkeypatch.setenv("NOTIFY_CHANNEL", "log")

    from agent.config.settings import get_settings

    get_settings.cache_clear()

    from agent.db import session as db

    await db.close_db()
    db._engine = None
    db._session_factory = None
    await db.init_db()

    from agent.api.main import create_app

    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(
        transport=transport,
        base_url="http://test",
        headers={"X-API-Token": "test_token"},
        timeout=30.0,
    ) as http_client:
        yield http_client

    await db.close_db()
    db._engine = None
    db._session_factory = None
    get_settings.cache_clear()


@pytest.fixture
async def fake_device() -> AsyncIterator[FakeWebSocket]:
    """注册一台假执行器（支持 system.info / disk.usage）。"""
    from agent.schemas.messages import CapabilityInfo
    from agent.services.registry import DeviceConnection, registry

    websocket = FakeWebSocket()
    connection = DeviceConnection(
        device_id="mac_test",
        name="mac",
        hostname="test-mac",
        platform="macOS 14.8",
        websocket=websocket,
        capabilities=[
            CapabilityInfo(name="system.info", description="系统信息", risk_level="low"),
            CapabilityInfo(name="disk.usage", description="磁盘使用率", risk_level="low"),
        ],
    )
    await registry.register(connection)
    yield websocket
    registry.unregister("mac_test")


@pytest.fixture
def chat_llm(monkeypatch: pytest.MonkeyPatch) -> Any:
    """把闲聊/记忆提取都接到「只聊天」的假模型上（可改 llm.memories 控制提取结果）。"""
    from tests.conftest import ChatOnlyLLM

    llm = ChatOnlyLLM()
    monkeypatch.setattr("agent.workflow.nodes.build_llm", lambda *a, **k: llm)
    monkeypatch.setattr("agent.workflow.report.build_llm", lambda *a, **k: llm)
    return llm
