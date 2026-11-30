"""提醒接口：/api/reminders。

轮询器（services/reminder_scheduler.py）每 15 秒扫一次数据库，
到点就用配置的通知通道推出去。这里只负责增删查。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from agent.api.deps import require_token
from agent.core.utils import utcnow
from agent.db.session import session_dep
from agent.schemas.extras import ReminderCreate, ReminderItem
from agent.services.task_service import TaskService

router = APIRouter(prefix="/api/reminders", tags=["reminders"])


def _resolve_due(request: ReminderCreate) -> datetime:
    """把 due_in_minutes / due_at 统一成一个带时区的 UTC 时间。"""
    if request.due_in_minutes is not None:
        return utcnow() + timedelta(minutes=request.due_in_minutes)
    due = request.due_at
    if due is None:  # 理论上校验器已经拦住，这里只是兜底
        raise HTTPException(status_code=422, detail="必须给出 due_in_minutes 或 due_at")
    # 客户端可能给「无时区」的时间：按 UTC 解释（文档里写清楚，避免本地/UTC 混乱）
    return due.replace(tzinfo=timezone.utc) if due.tzinfo is None else due


@router.get("", response_model=list[ReminderItem])
async def list_reminders(
    include_done: bool = Query(False, description="是否包含已推送/已取消的提醒"),
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> list[ReminderItem]:
    """列出提醒（默认只看还没推的）。"""
    service = TaskService(session)
    rows = await service.list_reminders(include_done=include_done)
    return [ReminderItem.from_row(row) for row in rows]


@router.post("", response_model=ReminderItem)
async def create_reminder(
    request: ReminderCreate,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> ReminderItem:
    """建一条提醒。"""
    service = TaskService(session)
    reminder = await service.add_reminder(
        text=request.text, due_at=_resolve_due(request), channel=request.channel or ""
    )
    return ReminderItem.from_row(reminder)


@router.delete("/{reminder_id}")
async def cancel_reminder(
    reminder_id: str,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> dict[str, object]:
    """取消一条还没推的提醒。"""
    service = TaskService(session)
    if not await service.cancel_reminder(reminder_id):
        raise HTTPException(status_code=404, detail="提醒不存在或已经推送过了")
    return {"cancelled": True, "id": reminder_id}
