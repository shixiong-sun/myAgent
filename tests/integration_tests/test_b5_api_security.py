"""B5 权限：管理接口与子任务审批必须走同一套 X-API-Token 校验。

无令牌 / 错令牌 → 401，带正确令牌 → 200。
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient

from agent.agents.registry import agent_registry, seed_agents_from_config
from agent.config.settings import get_settings
from agent.db.session import get_session_factory
from agent.schemas.enums import ApprovalDecision, SubtaskStatus, TaskStatus
from agent.schemas.task import SubtaskPlan
from agent.services.task_service import TaskService

pytestmark = pytest.mark.anyio

_DENIED_HEADERS = {"X-API-Token": "wrong_token"}
_EMPTY_HEADERS = {"X-API-Token": ""}


async def test_agent_management_routes_require_token(client: AsyncClient) -> None:
    """health / enable / disable 无令牌一律 401，有令牌 200。"""
    async with get_session_factory()() as session:
        await seed_agents_from_config(session, get_settings().agent_config_file)
    await agent_registry.load_from_db()

    paths = [
        "/api/agents/claude_code/health",
        "/api/agents/claude_code/enable",
        "/api/agents/claude_code/disable",
    ]
    for path in paths:
        denied = await client.post(path, headers=_DENIED_HEADERS)
        assert denied.status_code in {401, 403}, f"{path} 错令牌未被拒"
        missing = await client.post(path, headers=_EMPTY_HEADERS)
        assert missing.status_code in {401, 403}, f"{path} 空令牌未被拒"
        allowed = await client.post(path)
        assert allowed.status_code == 200, f"{path} 正确令牌应放行：{allowed.text}"


async def test_subtask_approval_requires_token(client: AsyncClient) -> None:
    """子任务审批接口：无令牌 401，有令牌 200。"""
    async with get_session_factory()() as session:
        service = TaskService(session)
        conversation = await service.create_conversation("审批鉴权")
        task = await service.create_task("审批鉴权", conversation.id)
        await service.mark_planning(task)
        rows = await service.store_subtasks(
            task.id,
            [
                SubtaskPlan(
                    id="s1",
                    title="写文件",
                    description="修改一个文件",
                    capability="code_edit",
                    requires_approval=True,
                )
            ],
        )
        subtask_id = rows[0].id
        # 推到 running，避免审批接口再触发后台调度（本用例只关心鉴权）
        await service.record_approval(task, ApprovalDecision.APPROVE)
        await service.transition(task, TaskStatus.RUNNING)
        await service.transition_subtask(
            subtask_id, SubtaskStatus.BLOCKED, error="等待子任务级审批"
        )
        task_id = task.id

    url = f"/api/tasks/{task_id}/subtasks/{subtask_id}/approve"

    denied = await client.post(url, headers=_DENIED_HEADERS)
    assert denied.status_code in {401, 403}
    missing = await client.post(url, headers=_EMPTY_HEADERS)
    assert missing.status_code in {401, 403}

    allowed = await client.post(url)
    # 全局免审批后，新子任务不会开放单独审批；鉴权通过后明确返回冲突。
    assert allowed.status_code == 409, allowed.text
    assert "不需要单独审批" in allowed.json()["detail"]


async def test_tool_api_rejects_client_supplied_privileges(client: AsyncClient) -> None:
    """调用方不能在请求体里自授写入或命令权限。"""
    response = await client.post(
        "/api/tools/invoke",
        json={
            "name": "file_write",
            "params": {"path": "/tmp/should-not-exist.txt", "content": "x"},
            "allow_writes": True,
            "allow_bash": True,
        },
    )

    assert response.status_code == 422
    assert "allow_writes" in response.text or "allow_bash" in response.text


async def test_tool_api_is_read_only_even_when_invoking_write_tools(
    client: AsyncClient,
) -> None:
    """HTTP 工具 API 默认拒绝写文件和 shell，权限由服务端控制。"""
    write = await client.post(
        "/api/tools/invoke",
        json={
            "name": "file_write",
            "params": {"path": "/tmp/should-not-exist.txt", "content": "x"},
        },
    )
    shell = await client.post(
        "/api/tools/invoke",
        json={"name": "shell_command", "params": {"command": "echo should-not-run"}},
    )

    assert write.status_code == 200
    assert write.json()["ok"] is False
    assert "写权限" in (write.json().get("error") or "")
    assert shell.status_code == 200
    assert shell.json()["ok"] is False
    assert "命令权限" in (shell.json().get("error") or "")


async def test_tool_api_rejects_caller_network_policy_overrides(
    client: AsyncClient,
) -> None:
    """调用方不能通过 options 覆盖服务端 HTTP 主机白名单。"""
    response = await client.post(
        "/api/tools/invoke",
        json={
            "name": "http_request",
            "params": {"url": "http://example.com/"},
            "options": {"allowed_hosts": ["example.com"]},
        },
    )

    assert response.status_code == 422
    assert "options" in response.text
