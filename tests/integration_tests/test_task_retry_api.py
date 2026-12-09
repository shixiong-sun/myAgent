"""阶段 6：任务重跑接口（POST /api/tasks/{id}/retry）。

守的不变量：
    1. 失败/部分完成的 agents 任务能重新入队，未完成子任务回到 pending；
    2. 已完成的子任务保留（不重复副作用）；
    3. 进行中 / 已成功 / 不存在的任务被正确拒绝（409 / 404）；
    4. 重跑会重置预算（retry_count 归零），上次超时不会把这次卡死。
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient

from agent.schemas.enums import (
    ApprovalDecision,
    SubtaskStatus,
    TaskStatus,
)
from agent.schemas.task import SubtaskPlan

pytestmark = pytest.mark.anyio


async def _seed_failed_task(
    session: Any, *, finish_one: bool = True
) -> dict[str, str]:
    """造一个 agents 任务：s1 完成、s2 失败，任务被收成 partial。"""
    from agent.services.task_service import TaskService

    service = TaskService(session)
    conversation = await service.create_conversation("重跑测试")
    task = await service.create_task("重跑测试任务", conversation.id)
    task.orchestrator_mode = "agents"
    await service.mark_planning(task)
    rows = await service.store_subtasks(
        task.id,
        [
            SubtaskPlan(
                id="s1", title="第一步", description="", capability="code_analysis"
            ),
            SubtaskPlan(
                id="s2",
                title="第二步",
                description="",
                capability="code_analysis",
                depends_on=["s1"],
            ),
        ],
    )
    await service.record_approval(task, ApprovalDecision.APPROVE)
    await service.transition(task, TaskStatus.RUNNING)
    s1, s2 = rows[0].id, rows[1].id

    if finish_one:
        await service.transition_subtask(s1, SubtaskStatus.READY)
        await service.transition_subtask(s1, SubtaskStatus.ASSIGNED)
        await service.transition_subtask(s1, SubtaskStatus.RUNNING)
        await service.transition_subtask(s1, SubtaskStatus.COMPLETED)

    await service.transition_subtask(s2, SubtaskStatus.READY)
    await service.transition_subtask(s2, SubtaskStatus.ASSIGNED)
    await service.transition_subtask(s2, SubtaskStatus.RUNNING)
    await service.transition_subtask(s2, SubtaskStatus.FAILED, error="编译失败")
    await service.transition(task, TaskStatus.PARTIAL)
    task.retry_count = 3
    await session.commit()
    return {"task_id": task.id, "s1": s1, "s2": s2}


async def test_retry_failed_task_requeues_only_unfinished(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """失败任务重跑：未完成回 pending，已完成保留，任务回 approved。"""
    from agent.db.session import get_session_factory
    from agent.services import dispatcher as dispatcher_module
    from agent.services.task_service import TaskService

    spawned: list[str] = []
    monkeypatch.setattr(
        dispatcher_module.dispatcher,
        "spawn_orchestrated",
        lambda task_id: spawned.append(task_id),
    )

    async with get_session_factory()() as session:
        ids = await _seed_failed_task(session)

    response = await client.post(f"/api/tasks/{ids['task_id']}/retry")
    assert response.status_code == 200, response.text
    assert spawned == [ids["task_id"]]

    async with get_session_factory()() as session:
        service = TaskService(session)
        task = await service.get_task(ids["task_id"])
        assert task is not None
        assert task.status == TaskStatus.APPROVED.value
        assert task.retry_count == 0, "重跑必须重置预算，否则上次超时会卡死这次"

        done = await service.get_subtask(ids["s1"])
        assert done is not None
        assert done.status == SubtaskStatus.COMPLETED.value, "已完成不重跑"

        again = await service.get_subtask(ids["s2"])
        assert again is not None
        assert again.status == SubtaskStatus.PENDING.value
        assert again.error is None


async def test_retry_rejects_succeeded_task(client: AsyncClient) -> None:
    """已成功的任务不允许重跑。"""
    from agent.db.session import get_session_factory
    from agent.services.task_service import TaskService

    async with get_session_factory()() as session:
        service = TaskService(session)
        conversation = await service.create_conversation("成功任务")
        task = await service.create_task("成功任务", conversation.id)
        task.orchestrator_mode = "agents"
        await service.mark_planning(task)
        await service.record_approval(task, ApprovalDecision.APPROVE)
        await service.transition(task, TaskStatus.RUNNING)
        await service.transition(task, TaskStatus.AGGREGATING)
        await service.transition(task, TaskStatus.SUCCEEDED)
        task_id = task.id

    response = await client.post(f"/api/tasks/{task_id}/retry")
    assert response.status_code == 409
    assert "已成功" in response.json()["detail"]


async def test_retry_rejects_running_task(client: AsyncClient) -> None:
    """进行中的任务不允许重跑（应先取消）。"""
    from agent.db.session import get_session_factory
    from agent.services.task_service import TaskService

    async with get_session_factory()() as session:
        service = TaskService(session)
        conversation = await service.create_conversation("进行中")
        task = await service.create_task("进行中任务", conversation.id)
        task.orchestrator_mode = "agents"
        await service.mark_planning(task)
        await service.record_approval(task, ApprovalDecision.APPROVE)
        await service.transition(task, TaskStatus.RUNNING)
        task_id = task.id

    response = await client.post(f"/api/tasks/{task_id}/retry")
    assert response.status_code == 409
    assert "进行中" in response.json()["detail"]


async def test_retry_unknown_task_404(client: AsyncClient) -> None:
    """不存在的任务返回 404。"""
    response = await client.post("/api/tasks/task_does_not_exist/retry")
    assert response.status_code == 404
