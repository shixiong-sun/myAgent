"""会话接口：/api/conversations

终端里「创建会话 / 切回旧会话」靠这三个接口：
    GET  /api/conversations              列出会话（带消息条数）
    POST /api/conversations              新建会话
    GET  /api/conversations/{id}/messages 取历史对话

为什么会话要显式存在：
    聊天记录只有挂在会话上才能回看；`/api/chat` 不传 conversation_id 时会自动新建一个，
    但终端里想「接着上次聊」就需要能列出并指定会话。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from agent.api.deps import require_token
from agent.core.utils import truncate
from agent.db.session import session_dep
from agent.services.task_service import TaskService

router = APIRouter(prefix="/api/conversations", tags=["conversations"])


class ConversationCreate(BaseModel):
    """新建会话的请求体。"""

    title: str = Field(default="终端会话", description="会话标题")


class ConversationRead(BaseModel):
    """会话列表行。"""

    id: str
    title: str
    message_count: int = 0
    created_at: datetime | None = None


class MessageRead(BaseModel):
    """一条历史消息。"""

    role: str
    content: str
    created_at: datetime | None = None
    meta: dict[str, Any] = Field(default_factory=dict)


@router.get("", response_model=list[ConversationRead])
async def list_conversations(
    limit: int = Query(default=20, ge=1, le=100),
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> list[ConversationRead]:
    """会话列表，新的在前。"""
    service = TaskService(session)
    rows = await service.list_conversations(limit=limit)
    return [
        ConversationRead(
            id=conversation.id,
            title=conversation.title,
            message_count=count,
            created_at=conversation.created_at,
        )
        for conversation, count in rows
    ]


@router.post("", response_model=ConversationRead)
async def create_conversation(
    request: ConversationCreate,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> ConversationRead:
    """新建会话。"""
    service = TaskService(session)
    conversation = await service.create_conversation(title=truncate(request.title, 60))
    return ConversationRead(
        id=conversation.id,
        title=conversation.title,
        message_count=0,
        created_at=conversation.created_at,
    )


@router.get("/{conversation_id}/messages", response_model=list[MessageRead])
async def get_messages(
    conversation_id: str,
    limit: int = Query(default=50, ge=1, le=200),
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> list[MessageRead]:
    """会话历史消息，时间正序。"""
    service = TaskService(session)
    if await service.get_conversation(conversation_id) is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    rows = await service.messages_of(conversation_id, limit=limit)
    return [
        MessageRead(role=row.role, content=row.content, created_at=row.created_at, meta=row.meta or {})
        for row in rows
    ]
