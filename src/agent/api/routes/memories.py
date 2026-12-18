"""长期记忆接口：/api/memories。

为什么要有这组接口：
    记忆只有「能写、能读、能删」才叫记忆。之前表建了但没人用，
    等于每次对话都从零开始 —— 模型不知道用户的仓库在哪、偏好什么口径。

设计约束：
    - 记忆是「事实」，不是「指令」：写入后只注入规划提示词，不影响权限；
    - 值长度上限 4000，键必须单行（会被拼进提示词）；
    - 删除是真删（用户有权让系统忘掉）。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from agent.api.deps import require_token
from agent.db.session import session_dep
from agent.schemas.extras import MemoryCreate, MemoryDetail, MemoryItem
from agent.services.memory_manager import (
    MemoryConflictError,
    MemoryManager,
    SensitiveMemoryError,
)
from agent.services.task_service import TaskService

router = APIRouter(prefix="/api/memories", tags=["memories"])


@router.get("", response_model=list[MemoryItem])
async def list_memories(
    scope: str = Query("global", max_length=32),
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> list[MemoryItem]:
    """列出记忆（按更新时间倒序）。"""
    service = TaskService(session)
    rows = await service.list_memories(scope=scope)
    return [MemoryItem(key=row.key, value=row.value, scope=row.scope) for row in rows]


@router.post("", response_model=MemoryItem)
async def upsert_memory(
    request: MemoryCreate,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> MemoryItem:
    """写一条记忆（同 key 覆盖，带来源/置信度/TTL，敏感信息拒绝）。"""
    manager = MemoryManager(session)
    try:
        await manager.remember(
            request.key,
            request.value,
            scope=request.scope,
            source=request.source,
            confidence=request.confidence,
            ttl_days=request.ttl_days,
        )
    except SensitiveMemoryError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except MemoryConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await session.commit()
    return MemoryItem(key=request.key, value=request.value, scope=request.scope)


@router.get("/detail", response_model=list[MemoryDetail])
async def list_memory_details(
    scope: str = Query("global", max_length=32),
    include_expired: bool = Query(False),
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> list[MemoryDetail]:
    """列出记忆完整信息（来源/置信度/遗忘时间），用户查看管理用。"""
    rows = await MemoryManager(session).recall(
        scope=scope, min_confidence=0.0, include_expired=include_expired
    )
    return [MemoryDetail.from_model(row) for row in rows]


@router.get("/scopes", response_model=list[str])
async def list_memory_scopes(
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> list[str]:
    """列出所有记忆作用域。"""
    return await MemoryManager(session).all_scopes()


@router.post("/confirm")
async def confirm_memory(
    key: str = Query(min_length=1),
    scope: str = Query("global", max_length=32),
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> dict[str, object]:
    """用户确认一条记忆：置信度升到 1.0。"""
    row = await MemoryManager(session).confirm(key, scope=scope)
    if row is None:
        raise HTTPException(status_code=404, detail=f"没有这条记忆：{key}")
    await session.commit()
    return {"confirmed": True, "key": key, "confidence": row.confidence}


@router.post("/forget-expired")
async def forget_expired_memories(
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> dict[str, object]:
    """清理所有过期记忆（遗忘机制），返回删除条数。"""
    deleted = await MemoryManager(session).forget_expired()
    await session.commit()
    return {"deleted": deleted}


@router.delete("/{key}")
async def delete_memory(
    key: str,
    scope: str = Query("global", max_length=32),
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> dict[str, object]:
    """删一条记忆。"""
    service = TaskService(session)
    deleted = await service.delete_memory(key, scope=scope)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"没有这条记忆：{key}")
    return {"deleted": True, "key": key}
