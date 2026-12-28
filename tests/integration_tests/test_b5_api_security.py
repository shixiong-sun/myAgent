"""B5 权限：管理接口与子任务审批必须走同一套 X-API-Token 校验。

无令牌 / 错令牌 → 401，带正确令牌 → 200。
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient

from agent.agents.registry import agent_registry, seed_agents_from_config
from agent.config.settings import get_settings
from agent.db.session import get_session_factory
from agent.schemas.enums import SubtaskStatus, TaskStatus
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


async def test_subtask_approval_requires_token(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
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
        # 构造真实的等待审批状态；审批后只验证鉴权与状态返回，不启动后台调度。
        await service.transition(task, TaskStatus.AWAITING_APPROVAL)
        # 未批准子任务保持 pending；BLOCKED 专用于依赖失败。
        assert rows[0].status == SubtaskStatus.PENDING.value
        task_id = task.id

    from agent.services.dispatcher import dispatcher

    monkeypatch.setattr(dispatcher, "spawn_orchestrated", lambda task_id: None)
    url = f"/api/tasks/{task_id}/subtasks/{subtask_id}/approve"

    denied = await client.post(url, headers=_DENIED_HEADERS)
    assert denied.status_code in {401, 403}
    missing = await client.post(url, headers=_EMPTY_HEADERS)
    assert missing.status_code in {401, 403}

    allowed = await client.post(url)
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["status"] == SubtaskStatus.PENDING.value

async def test_dependency_blocked_subtask_cannot_be_approved(
    client: AsyncClient,
) -> None:
    """依赖失败导致的 BLOCKED 是终态，不能被审批接口改回 READY。"""
    async with get_session_factory()() as session:
        service = TaskService(session)
        conversation = await service.create_conversation("阻塞状态审批隔离")
        task = await service.create_task("阻塞状态审批隔离", conversation.id)
        await service.mark_planning(task)
        rows = await service.store_subtasks(
            task.id,
            [
                SubtaskPlan(
                    id="blocked",
                    title="清理旧日志",
                    description="依赖上游任务",
                    capability="file_operations",
                    requires_approval=True,
                )
            ],
        )
        subtask_id = rows[0].id
        await service.transition(task, TaskStatus.AWAITING_APPROVAL)
        await service.transition_subtask(
            subtask_id, SubtaskStatus.BLOCKED, error="上游依赖失败"
        )
        task_id = task.id

    response = await client.post(
        f"/api/tasks/{task_id}/subtasks/{subtask_id}/approve"
    )
    assert response.status_code == 409, response.text

    async with get_session_factory()() as session:
        subtask = await TaskService(session).get_subtask(subtask_id)
        assert subtask is not None
        assert subtask.status == SubtaskStatus.BLOCKED.value
        assert subtask.approved_at is None
        assert subtask.error == "上游依赖失败"


async def test_direct_tool_api_cannot_self_grant_write_or_bash(
    client: AsyncClient, tmp_path
) -> None:
    """/api/tools/invoke 忽略调用方提交的权限字段，直接 API 只读。"""
    target = tmp_path / "must-not-exist.txt"
    response = await client.post(
        "/api/tools/invoke",
        json={
            "name": "file_write",
            "params": {"path": str(target), "content": "unauthorized"},
            "allow_writes": True,
            "allow_bash": True,
            "allow_high_risk": True,
            "options": {"allowed_hosts": ["*"]},
        },
    )

    assert response.status_code == 200, response.text
    assert response.json()["ok"] is False
    assert not target.exists()

