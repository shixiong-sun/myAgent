"""跨会话检索接口：/api/search。

用途：
    1. 终端里 `xiaoxiao search 仓库` 或会话内 `/search 仓库` —— 手动找「以前聊过什么」；
    2. 闲聊时云端自动调用同一个函数检索相关片段并注入提示词（见 services/retrieval.py）。

检索不带索引：几千条消息按关键词打分扫描是毫秒级，比维护 FTS5 索引省事且中文更准。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from agent.api.deps import require_token
from agent.db.session import session_dep
from agent.schemas.extras import SearchHit
from agent.services.retrieval import search_messages

router = APIRouter(prefix="/api/search", tags=["search"])


@router.get("", response_model=list[SearchHit])
async def search(
    q: str = Query(..., min_length=1, max_length=200, description="关键词或一句话"),
    limit: int = Query(5, ge=1, le=20, description="最多返回几条"),
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> list[SearchHit]:
    """在所有会话的历史消息里检索（按相关度排序）。"""
    rows = await search_messages(session, q, limit=limit)
    return [SearchHit(**row) for row in rows]
