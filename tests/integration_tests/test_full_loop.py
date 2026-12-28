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


async def test_full_loop_auto_run_without_approval(
    client: AsyncClient, fake_llm: Any, fake_device: FakeWebSocket
) -> None:
    """完整闭环：提需求 → 自动规划 → 自动执行 → 验证 → 汇报。"""
    response = await client.post("/api/chat", json={"message": "检查一下我的 Mac 系统状态"})
    assert response.status_code == 200, response.text
    data = response.json()

    assert data["intent"] == "execute_task"
    assert data["status"] in {"approved", "running", "succeeded"}
    assert data["task_id"], "必须返回任务 ID"
    assert len(data["plan"]["steps"]) == 2, "假模型的方案是两步"
    task_id = data["task_id"]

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


async def test_high_risk_legacy_plan_waits_for_approval(
    client: AsyncClient, fake_llm: Any, fake_device: FakeWebSocket
) -> None:
    """用户目标涉及删除时，即使模型低报风险也必须先审批。"""
    fake_llm.plan_json = {
        "title": "旧日志处理",
        "summary": "处理用户指定的旧日志文件",
        "steps": [
            {
                "seq": 1,
                "title": "读取磁盘状态",
                "capability": "disk.usage",
                "parameters": {"path": "/"},
                "expected_output": "磁盘使用情况",
                "risk": "low",
            }
        ],
        "estimated_seconds": 10,
        "risk": "low",
        "risk_notes": [],
    }

    response = await client.post("/api/chat", json={"message": "请删除旧日志文件"})
    assert response.status_code == 200, response.text
    data = response.json()
    task_id = data["task_id"]
    assert data["status"] == "awaiting_approval"
    assert "高风险" in data["reply"]
    assert fake_device.sent == []

    approved = await client.post(
        f"/api/tasks/{task_id}/approve", json={"comment": "确认执行"}
    )
    assert approved.status_code == 200, approved.text
    final = await _wait_terminal(client, task_id)
    assert final["status"] == "succeeded", final
    assert fake_device.sent

async def test_new_tasks_cannot_be_rejected_after_auto_approval(
    client: AsyncClient, fake_llm: Any, fake_device: FakeWebSocket
) -> None:
    """新任务创建后立即自动批准，旧拒绝接口不能拦截自动执行链路。"""
    response = await client.post("/api/chat", json={"message": "看看磁盘还剩多少"})
    task_id = response.json()["task_id"]

    rejected = await client.post(f"/api/tasks/{task_id}/reject", json={"comment": "先不动"})
    assert rejected.status_code == 409

    final = await _wait_terminal(client, task_id)
    assert final["status"] == "succeeded"
    assert fake_device.sent


async def test_new_task_is_already_auto_approved(client: AsyncClient, fake_llm: Any, fake_device: FakeWebSocket) -> None:
    """新任务创建后已经自动批准，重复调用审批接口返回 409。"""
    response = await client.post("/api/chat", json={"message": "检查系统状态"})
    task_id = response.json()["task_id"]

    first = await client.post(f"/api/tasks/{task_id}/approve", json={})
    assert first.status_code == 409
    await _wait_terminal(client, task_id)

    second = await client.post(f"/api/tasks/{task_id}/approve", json={})
    assert second.status_code == 409


async def test_auto_approved_task_rejects_stale_plan_approval(
    client: AsyncClient, fake_llm: Any, fake_device: FakeWebSocket
) -> None:
    """自动批准后的任务不再接受第二份（包括旧指纹）审批请求。"""
    response = await client.post("/api/chat", json={"message": "检查系统状态"})
    task_id = response.json()["task_id"]

    bad = await client.post(
        f"/api/tasks/{task_id}/approve", json={"plan_hash": "deadbeef" * 8}
    )
    assert bad.status_code == 409
    assert "当前状态" in bad.json()["detail"]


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


async def test_auto_approved_task_dispatch_is_idempotent(
    client: AsyncClient,
    fake_llm: Any,
    fake_device: FakeWebSocket,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """重复调度入口不得清理真正执行者持有的结果等待器。

    人为固定竞态顺序：API 后台调度已下发第一步、并持有结果 Future；
    此时再调用旧 dispatch 入口，确保重复调用在执行器返回结果前退出。
    """
    send_started = asyncio.Event()
    allow_send = asyncio.Event()
    original_send_json = fake_device.send_json

    async def gated_send_json(data: dict[str, Any]) -> None:
        if data.get("type") == "task.execute":
            send_started.set()
            await allow_send.wait()
        await original_send_json(data)

    monkeypatch.setattr(fake_device, "send_json", gated_send_json)

    response = await client.post("/api/chat", json={"message": "检查系统状态"})
    task_id = response.json()["task_id"]

    from agent.services.dispatcher import dispatcher

    try:
        # 等到后台调度已注册 Future 并进入 WebSocket 发送阶段。
        await asyncio.wait_for(send_started.wait(), timeout=5.0)
        # 此调用应识别 RUNNING 并退出，不能清除后台执行者的 Future。
        await dispatcher.dispatch(task_id)
    finally:
        # 无论重复入口是否抛错，都放行真实执行链，避免测试遗留后台任务。
        allow_send.set()

    final = await _wait_terminal(client, task_id)
    assert final["status"] == "succeeded", final
    execute_messages = [
        message for message in fake_device.sent
        if message.get("type") == "task.execute"
    ]
    assert len(execute_messages) == 2, "两个步骤各执行一次，不得重复下发"
