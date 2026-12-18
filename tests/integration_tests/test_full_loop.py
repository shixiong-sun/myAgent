"""集成测试：从「一句话」到「验证通过」的完整闭环。

这个测试是 小小 的核心验收：只用假模型 + 假执行器，不花钱、不联网，
但走过的代码路径和真机一模一样（HTTP → 图 → 数据库 → 下发 → 结果 → 验证 → 汇报）。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from tests.conftest import FakeWebSocket

pytestmark = pytest.mark.anyio

TERMINAL = {"succeeded", "partial", "failed", "rejected", "cancelled"}


@pytest.fixture
async def client(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncClient]:
    """每个测试一份独立的 SQLite 库 + 独立的应用实例。"""
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'jarvis_test.db'}")
    monkeypatch.setenv("API_TOKEN", "test_token")
    monkeypatch.setenv("ALLOWED_ROOTS", str(tmp_path))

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


async def _wait_terminal(client: AsyncClient, task_id: str, timeout: float = 15.0) -> dict[str, Any]:
    """轮询到任务进入终态。"""
    deadline = asyncio.get_running_loop().time() + timeout
    last: dict[str, Any] = {}
    while asyncio.get_running_loop().time() < deadline:
        response = await client.get(f"/api/tasks/{task_id}")
        assert response.status_code == 200
        last = response.json()
        if last.get("status") in TERMINAL:
            return last
        await asyncio.sleep(0.05)
    raise AssertionError(f"任务 {task_id} 在 {timeout}s 内没有进入终态，最后状态：{last.get('status')}")


async def test_full_loop_ask_approve_execute_verify(
    client: AsyncClient, fake_llm: Any, fake_device: FakeWebSocket
) -> None:
    """完整闭环：提需求 → 出方案 → 批准 → 执行 → 验证 → 汇报。"""
    response = await client.post("/api/chat", json={"message": "检查一下我的 Mac 系统状态"})
    assert response.status_code == 200, response.text
    data = response.json()

    assert data["intent"] == "execute_task"
    assert data["status"] == "awaiting_approval"
    assert data["task_id"], "必须返回任务 ID"
    assert len(data["plan"]["steps"]) == 2, "假模型的方案是两步"
    task_id = data["task_id"]

    # 审批之前不允许有任何下发
    assert fake_device.sent == [], "未批准前绝不能下发任务"

    detail = await client.get(f"/api/tasks/{task_id}")
    plan_hash = detail.json()["plan_hash"]
    approved = await client.post(
        f"/api/tasks/{task_id}/approve",
        json={"comment": "可以", "plan_hash": plan_hash},
    )
    assert approved.status_code == 200, approved.text

    final = await _wait_terminal(client, task_id)
    assert final["status"] == "succeeded", final
    assert "系统检查完成" in final["report"]
    assert all(step["status"] == "done" for step in final["steps"])

    # 执行证据必须落库
    evidence = await client.get(f"/api/tasks/{task_id}/evidence")
    assert evidence.status_code == 200
    assert len(evidence.json()) >= 2

    # 日志里要能看到下发记录
    logs = await client.get(f"/api/tasks/{task_id}/logs")
    messages = " ".join(row["message"] for row in logs.json())
    assert "已下发到设备" in messages


async def test_reject_prevents_execution(
    client: AsyncClient, fake_llm: Any, fake_device: FakeWebSocket
) -> None:
    """拒绝后任务终止，且有审批记录。"""
    response = await client.post("/api/chat", json={"message": "看看磁盘还剩多少"})
    task_id = response.json()["task_id"]

    rejected = await client.post(f"/api/tasks/{task_id}/reject", json={"comment": "先不动"})
    assert rejected.status_code == 200

    detail = await client.get(f"/api/tasks/{task_id}")
    assert detail.json()["status"] == "rejected"
    assert fake_device.sent == []


async def test_approve_twice_conflicts(client: AsyncClient, fake_llm: Any, fake_device: FakeWebSocket) -> None:
    """重复批准要被拒绝（409），不能重复执行。"""
    response = await client.post("/api/chat", json={"message": "检查系统状态"})
    task_id = response.json()["task_id"]

    detail = await client.get(f"/api/tasks/{task_id}")
    plan_hash = detail.json()["plan_hash"]
    first = await client.post(
        f"/api/tasks/{task_id}/approve", json={"plan_hash": plan_hash}
    )
    assert first.status_code == 200
    await _wait_terminal(client, task_id)

    second = await client.post(f"/api/tasks/{task_id}/approve", json={})
    assert second.status_code == 409


async def test_plan_hash_mismatch_blocked(
    client: AsyncClient, fake_llm: Any, fake_device: FakeWebSocket
) -> None:
    """拿旧方案指纹去批准，必须被拒绝。"""
    response = await client.post("/api/chat", json={"message": "检查系统状态"})
    task_id = response.json()["task_id"]

    bad = await client.post(
        f"/api/tasks/{task_id}/approve", json={"plan_hash": "deadbeef" * 8}
    )
    assert bad.status_code == 409
    assert "指纹" in bad.json()["detail"]


async def test_chat_intent_creates_no_task(
    client: AsyncClient, chat_only_llm: Any, fake_device: FakeWebSocket
) -> None:
    """闲聊不产生任务。"""
    response = await client.post("/api/chat", json={"message": "你好，你是谁？"})
    data = response.json()
    assert data["intent"] == "chat"
    assert data["task_id"] is None
    assert data["plan"] is None

    tasks = await client.get("/api/tasks")
    assert tasks.json() == []


async def test_no_device_online_gives_hint(client: AsyncClient, fake_llm: Any) -> None:
    """没有在线执行器时，不能硬规划出一个执行不了的方案。"""
    response = await client.post("/api/chat", json={"message": "检查系统状态"})
    data = response.json()
    assert data["task_id"] is None
    assert "执行器" in data["reply"]


async def test_unauthorized_token_rejected(client: AsyncClient, fake_llm: Any) -> None:
    """令牌错误返回 401。"""
    response = await client.post(
        "/api/chat", json={"message": "你好"}, headers={"X-API-Token": "wrong"}
    )
    assert response.status_code == 401


async def test_conversation_create_list_messages(
    client: AsyncClient, chat_only_llm: Any, fake_device: FakeWebSocket
) -> None:
    """会话能创建、能列出、能取历史（终端 `xiaoxiao chat` 依赖这三个接口）。"""
    created = await client.post("/api/conversations", json={"title": "测试会话"})
    assert created.status_code == 200, created.text
    conversation_id = created.json()["id"]

    # 在这个会话里聊一句
    chatted = await client.post(
        "/api/chat", json={"message": "你好", "conversation_id": conversation_id}
    )
    assert chatted.status_code == 200

    # 列表里能看到它，且消息数 >= 2（用户 + 助手）
    rows = (await client.get("/api/conversations")).json()
    target = [row for row in rows if row["id"] == conversation_id]
    assert target, "新建的会话必须在列表里"
    assert target[0]["message_count"] >= 2

    # 历史里一问一答
    msgs = (await client.get(f"/api/conversations/{conversation_id}/messages")).json()
    assert [row["role"] for row in msgs] == ["user", "assistant"]


async def test_conversation_not_found(client: AsyncClient) -> None:
    """不存在的会话返回 404（CLI 切会话时会提示）。"""
    response = await client.get("/api/conversations/conv_nope/messages")
    assert response.status_code == 404


async def test_dispatch_without_approval_fails(
    client: AsyncClient, fake_llm: Any, fake_device: FakeWebSocket
) -> None:
    """即使有人绕过 API 直接触发下发，没有授权也必须失败。"""
    response = await client.post("/api/chat", json={"message": "检查系统状态"})
    task_id = response.json()["task_id"]

    from agent.services.dispatcher import dispatcher

    await dispatcher.dispatch(task_id)  # 任务还在 awaiting_approval

    detail = await client.get(f"/api/tasks/{task_id}")
    body = detail.json()
    # 状态机不允许 awaiting_approval → running，调度器会直接返回；
    # 无论走哪条分支，任务都不能变成 running/succeeded，也不能下发
    assert body["status"] != "succeeded"
    assert fake_device.sent == []
