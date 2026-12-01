"""Agent 注册表 API 集成测试：列表 / 详情 / 健康检查 / 启停 / 幂等播种。"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient

from agent.agents.registry import agent_registry, seed_agents_from_config
from agent.config.settings import get_settings
from agent.db.session import get_session_factory
from agent.schemas.enums import AgentStatus

pytestmark = pytest.mark.anyio


async def test_agents_api_lifecycle(client: AsyncClient, fake_device: Any) -> None:
    """播种 → 列表 → 详情 → 健康 → 禁用 → 重新播种不覆盖 → 启用。"""
    async with get_session_factory()() as session:
        seeded = await seed_agents_from_config(session, get_settings().agent_config_file)
    assert seeded == 4
    await agent_registry.load_from_db()

    rows = (await client.get("/api/agents")).json()
    ids = {row["id"] for row in rows}
    assert {"claude_code", "codex", "hermes", "mac_host"} <= ids

    claude = next(row for row in rows if row["id"] == "claude_code")
    assert "code_edit" in claude["capabilities"]
    assert claude["capability_descriptions"]["code_edit"] == "修改或新增代码，交付改动文件"
    assert claude["enabled"] is True

    detail = (await client.get("/api/agents/claude_code")).json()
    # 配置拆分后云端视角一律 host：真正拉起 claude CLI 的是 Mac 上的执行器
    assert detail["adapter_type"] == "host"
    assert detail["load"] == {"running": 0, "max_concurrency": 1, "slots": 0}

    health = await client.post("/api/agents/claude_code/health")
    assert health.status_code == 200, health.text
    assert health.json()["ok"] is True
    assert health.json()["status"] == AgentStatus.ONLINE.value

    disabled = (await client.post("/api/agents/codex/disable")).json()
    assert disabled["enabled"] is False
    assert disabled["message"] == "Agent codex 已禁用"

    # 重新播种不能把用户禁用的 Agent 重新打开
    async with get_session_factory()() as session:
        await seed_agents_from_config(session, get_settings().agent_config_file)
    rows = (await client.get("/api/agents")).json()
    codex = next(row for row in rows if row["id"] == "codex")
    assert codex["enabled"] is False

    # 禁用后健康检查应判为不可用
    after = (await client.post("/api/agents/codex/health")).json()
    assert after["ok"] is False
    assert after["status"] == AgentStatus.OFFLINE.value

    enabled = (await client.post("/api/agents/codex/enable")).json()
    assert enabled["enabled"] is True

    missing = await client.get("/api/agents/not_exists")
    assert missing.status_code == 404
