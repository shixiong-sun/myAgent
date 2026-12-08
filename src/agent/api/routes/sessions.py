"""Agent 会话接口：/api/sessions（阶段 2）。

让 Agent 会话可创建、可暂停/恢复、可人工接管、可回溯历史。
所有写操作都要令牌；状态迁移由 SessionManager 的状态机把关。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from agent.api.deps import require_token
from agent.db.models import AgentSession
from agent.db.session import session_dep
from agent.schemas.enums import StateTransitionError
from agent.schemas.runtime import (
    ContextPatch,
    SessionCreate,
    SessionEventItem,
    SessionItem,
)
from agent.services.session_manager import SessionManager, SessionNotFoundError

router = APIRouter(prefix="/api/sessions", tags=["runtime-sessions"])


def _manager(session: AsyncSession) -> SessionManager:
    """构造会话管理器。"""
    return SessionManager(session)


@router.post("", response_model=SessionItem)
async def create_session(
    request: SessionCreate,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> SessionItem:
    """创建一个 Agent 会话。"""
    manager = _manager(session)
    try:
        record = await manager.create(
            request.id,
            request.agent_id,
            task_id=request.task_id,
            subtask_id=request.subtask_id,
            external_session_id=request.external_session_id,
            context=request.context,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await session.commit()
    return SessionItem.from_model(record)


@router.get("", response_model=list[SessionItem])
async def list_sessions(
    task_id: str | None = Query(default=None),
    agent_id: str | None = Query(default=None),
    status: str | None = Query(default=None),
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> list[SessionItem]:
    """按条件列会话。"""
    records = await _manager(session).list_sessions(
        task_id=task_id, agent_id=agent_id, status=status
    )
    return [SessionItem.from_model(row) for row in records]


@router.get("/{session_id}", response_model=SessionItem)
async def get_session(
    session_id: str,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> SessionItem:
    """取一个会话详情。"""
    record = await _manager(session).find(session_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"会话不存在：{session_id}")
    return SessionItem.from_model(record)


@router.post("/{session_id}/context", response_model=SessionItem)
async def add_context(
    session_id: str,
    request: ContextPatch,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> SessionItem:
    """追加上下文。"""
    try:
        record = await _manager(session).save_context(session_id, request.patch)
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    await session.commit()
    return SessionItem.from_model(record)


@router.post("/{session_id}/{action}", response_model=SessionItem)
async def session_action(
    session_id: str,
    action: str,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> SessionItem:
    """会话状态动作：pause / resume / interrupt / end / handoff / takeback。"""
    manager = _manager(session)
    handlers: dict[str, Callable[[str], Awaitable[AgentSession]]] = {
        "pause": manager.pause,
        "resume": manager.resume,
        "interrupt": manager.interrupt,
        "end": manager.end,
        "handoff": manager.hand_off,
        "takeback": manager.take_back,
    }
    handler = handlers.get(action)
    if handler is None:
        raise HTTPException(status_code=400, detail=f"未知会话动作：{action}")
    try:
        record = await handler(session_id)
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except StateTransitionError as exc:
        # 状态机拒绝是「你现在不能这么做」，不是服务端故障。
        # StateTransitionError 继承 RuntimeError（不是 ValueError），漏接就会变成 500，
        # 客户端只能看到一句 internal server error，完全不知道自己点错了什么。
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await session.commit()
    return SessionItem.from_model(record)


@router.get("/{session_id}/history", response_model=list[SessionEventItem])
async def session_history(
    session_id: str,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> list[SessionEventItem]:
    """会话事件历史。"""
    manager = _manager(session)
    if await manager.find(session_id) is None:
        raise HTTPException(status_code=404, detail=f"会话不存在：{session_id}")
    events = await manager.history(session_id)
    return [
        SessionEventItem(
            id=event.id,
            kind=event.kind,
            payload=dict(event.payload or {}),
            created_at=event.created_at.isoformat() if event.created_at else "",
        )
        for event in events
    ]
