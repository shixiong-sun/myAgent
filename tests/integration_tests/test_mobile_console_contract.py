"""手机控制台契约：第九阶段七个新页面依赖的端点，各调一次并锁字段名。

为什么单独成文件：`test_mobile_api_contract.py` 锁的是「任务执行链路」的九个接口
（agent/子任务/审批/报告/SSE），而控制台管理面（概览/设备/会话/自动化/工具/自维护）
是另一套只读聚合接口，混在一起会让那份测试的意图变模糊。

断言方式：字段集合精确比对，而不是 `in`。App 端 `_maps()` 只做宽松解析，
字段改名不会抛错、只会白屏 —— 所以必须由契约测试兜住。
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient

pytestmark = pytest.mark.anyio

# 概览快照的顶层键：App 的「控制台」首页逐块渲染，缺一块就空一块。
OVERVIEW_KEYS = {
    "at",
    "runtime",
    "tasks",
    "approvals",
    "agents",
    "devices",
    "automations",
    "memories",
    "tools",
    "events",
}

DEVICE_FIELDS = {
    "device_id",
    "name",
    "hostname",
    "platform",
    "online",
    "last_seen_at",
    "capabilities",
}

TOOL_FIELDS = {
    "name",
    "description",
    "kind",
    "parameters",
    "risk_level",
    "requires_write",
    "requires_bash",
}

PLAN_FIELDS = {"id", "status", "title", "branch", "risk_level", "actions", "created_at"}


async def test_overview_contract(client: AsyncClient) -> None:
    """GET /api/overview：控制台首页一次拿全，顶层键不可增删。"""
    response = await client.get("/api/overview")
    assert response.status_code == 200
    data: dict[str, Any] = response.json()
    assert set(data) == OVERVIEW_KEYS

    assert set(data["runtime"]) == {"uptime_seconds", "leader"}
    # 测试用 client 不走 lifespan，所以这里没有 leader 租约 → False。
    # 断言的是「一定是 bool，不是 None/字符串」，不是「一定是主节点」。
    assert isinstance(data["runtime"]["leader"], bool)

    tasks = data["tasks"]
    assert set(tasks) == {"total", "by_status", "active", "bad"}
    assert isinstance(tasks["by_status"], dict)
    assert tasks["total"] >= 0

    assert isinstance(data["approvals"], list)
    for item in data["approvals"]:
        assert set(item) == {"task_id", "user_input", "created_at"}

    for key in ("agents", "devices"):
        block = data[key]
        assert {"total", "items"} <= set(block)
        assert isinstance(block["items"], list)
    assert {"total", "online"} <= set(data["devices"])
    assert {"total", "enabled", "error"} <= set(data["agents"])

    # 自动化/记忆/工具是计数块：页面只显示「几条」
    assert set(data["automations"]) == {"total", "enabled"}
    assert {"total", "scopes"} == set(data["memories"])
    assert set(data["tools"]) == {"total"}
    assert isinstance(data["events"], list)


async def test_devices_contract(client: AsyncClient) -> None:
    """GET /api/devices：列表口径（DB 资料 + 在线状态合并）。空库也必须是 list。"""
    response = await client.get("/api/devices")
    assert response.status_code == 200
    rows = response.json()
    assert isinstance(rows, list)
    for row in rows:
        assert set(row) == DEVICE_FIELDS
        assert isinstance(row["capabilities"], list)


async def test_sessions_contract(client: AsyncClient) -> None:
    """GET/POST /api/sessions：先造一条真会话，再断言字段精确等于 SessionItem。

    为什么必须先造：空库时 list 为空，for 循环体不执行 —— 断言看着通过，
    实际什么都没验证（这个文件的第一版就踩了这个坑：写成了 `state`，
    服务端字段其实是 `status`，空库下一路绿）。
    """
    from agent.schemas.runtime import SessionItem

    created = await client.post(
        "/api/sessions",
        json={
            "id": "sess_contract_probe",
            "agent_id": "contract_agent",
            "context": {"purpose": "contract"},
        },
    )
    assert created.status_code == 200, created.text
    row = created.json()
    assert set(row) == set(SessionItem.model_fields)
    assert isinstance(row["status"], str)

    # 状态机动作名必须存在，且合法序列能走通：active → paused → active → ended
    for action in ("pause", "resume", "end"):
        response = await client.post(f"/api/sessions/sess_contract_probe/{action}")
        assert response.status_code == 200, (action, response.text)

    # 终态之后再做动作：必须 409（StateTransitionError 继承 RuntimeError，
    # 路由漏接就会变成 500 —— 这条断言就是为那个缺陷设的）
    rejected = await client.post("/api/sessions/sess_contract_probe/pause")
    assert rejected.status_code == 409, rejected.text

    # 不存在的动作：400（不是 500）
    unknown = await client.post("/api/sessions/sess_contract_probe/explode")
    assert unknown.status_code == 400, unknown.text

    listed = await client.get("/api/sessions")
    assert listed.status_code == 200
    rows = listed.json()
    assert isinstance(rows, list) and rows, "刚建的会话必须出现在列表里"
    for item in rows:
        assert set(item) == set(SessionItem.model_fields)


async def test_automations_contract(client: AsyncClient) -> None:
    """GET/POST /api/automations：造一条规则再断言字段，运行记录同口径。"""
    from agent.api.routes.automations import AutomationItem

    created = await client.post(
        "/api/automations",
        json={
            "name": "contract-auto",
            "trigger_type": "interval",
            "action": "notify",
            "interval_seconds": 3600,
            "enabled": False,
        },
    )
    assert created.status_code == 200, created.text
    assert set(created.json()) == set(AutomationItem.model_fields)

    rows = (await client.get("/api/automations")).json()
    assert rows, "刚建的规则必须出现在列表里"
    for row in rows:
        assert set(row) == set(AutomationItem.model_fields)
        assert {"id", "name", "enabled"} <= set(row)

    runs = await client.get("/api/automations/runs/recent")
    assert runs.status_code == 200
    assert isinstance(runs.json(), list)


async def test_tools_contract(client: AsyncClient) -> None:
    """GET /api/tools：统一说明书，字段是模型和 App 共用的。"""
    response = await client.get("/api/tools")
    assert response.status_code == 200
    rows = response.json()
    assert isinstance(rows, list)
    assert rows, "内置工具至少应有 http_request / shell_command / file_read / file_write"
    for row in rows:
        assert set(row) == TOOL_FIELDS

    logs = await client.get("/api/tools/logs")
    assert logs.status_code == 200
    assert isinstance(logs.json(), list)


async def test_maintenance_contract(client: AsyncClient) -> None:
    """GET /api/maintenance/plans：自维护页面的提案列表。"""
    response = await client.get("/api/maintenance/plans")
    assert response.status_code == 200
    rows = response.json()
    assert isinstance(rows, list)
    for row in rows:
        assert set(row) == PLAN_FIELDS


async def test_maintenance_scan_contract(client: AsyncClient) -> None:
    """GET /api/maintenance/scan：只读体检，返回 scan + git 两块。"""
    response = await client.get("/api/maintenance/scan")
    assert response.status_code == 200
    data = response.json()
    assert set(data) == {"scan", "git"}
    assert isinstance(data["scan"], dict)
    assert isinstance(data["git"], dict)
