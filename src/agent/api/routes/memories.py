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
from agent.schemas.extras import MemoryCreate, MemoryItem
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
    """写一条记忆（同 key 覆盖）。"""
    service = TaskService(session)
    await service.set_memory(request.key, request.value, scope=request.scope)
    return MemoryItem(key=request.key, value=request.value, scope=request.scope)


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
