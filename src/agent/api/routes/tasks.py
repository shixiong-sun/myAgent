"""任务查询接口：列表、详情、日志、证据、取消。

注意路由声明顺序：/recent 必须写在 /{task_id} 之前，
否则 FastAPI 会把 "recent" 当成 task_id 去查库。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from agent.api.deps import require_token
from agent.api.serializers import task_to_read, task_to_summary
from agent.db.session import session_dep
from agent.schemas.enums import TaskStatus
from agent.schemas.task import TaskRead, TaskSummary
from agent.services.dispatcher import dispatcher
from agent.services.task_service import TaskService

router = APIRouter(prefix="/api/tasks", tags=["tasks"])


@router.get("/recent", response_model=list[TaskSummary])
async def recent_tasks(
    limit: int = Query(default=10, ge=1, le=100),
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> list[TaskSummary]:
    """最近的任务列表。"""
    service = TaskService(session)
    return [task_to_summary(task) for task in await service.list_tasks(limit=limit)]


@router.get("", response_model=list[TaskSummary])
async def list_tasks(
    limit: int = Query(default=20, ge=1, le=200),
    status_filter: str | None = Query(default=None, alias="status"),
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> list[TaskSummary]:
    """任务列表，可按状态过滤。"""
    service = TaskService(session)
    rows = await service.list_tasks(limit=limit, status=status_filter)
    return [task_to_summary(task) for task in rows]


@router.get("/{task_id}", response_model=TaskRead)
async def get_task(
    task_id: str,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> TaskRead:
    """任务详情（含方案、每步结果）。"""
    service = TaskService(session)
    task = await service.get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return task_to_read(task)


@router.get("/{task_id}/logs")
async def get_logs(
    task_id: str,
    limit: int = Query(default=200, ge=1, le=1000),
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> list[dict[str, Any]]:
    """任务执行日志。"""
    service = TaskService(session)
    if await service.get_task(task_id) is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    logs = await service.logs_of(task_id, limit=limit)
    return [
        {
            "time": log.created_at.isoformat() if log.created_at else None,
            "level": log.level,
            "seq": log.step_seq,
            "device": log.device_id,
            "message": log.message,
        }
        for log in logs
    ]


@router.get("/{task_id}/evidence")
async def get_evidence(
    task_id: str,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> list[dict[str, Any]]:
    """执行证据（任务真的做完的凭据）。"""
    service = TaskService(session)
    if await service.get_task(task_id) is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    rows = await service.evidence_of(task_id)
    return [
        {
            "seq": row.step_seq,
            "kind": row.kind,
            "sha256": row.sha256,
            "content": row.content,
            "time": row.created_at.isoformat() if row.created_at else None,
        }
        for row in rows
    ]


@router.post("/{task_id}/cancel")
async def cancel_task(
    task_id: str,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> dict[str, str]:
    """取消任务。"""
    service = TaskService(session)
    task = await service.get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task.status in {
        TaskStatus.SUCCEEDED.value,
        TaskStatus.FAILED.value,
        TaskStatus.REJECTED.value,
        TaskStatus.CANCELLED.value,
    }:
        raise HTTPException(status_code=409, detail=f"任务已是终态（{task.status}），无法取消")
    if task.orchestrator_mode == "agents":
        message = await dispatcher.cancel_task(task_id)
    else:
        message = await dispatcher.cancel(task_id)
    return {"task_id": task_id, "message": message}
