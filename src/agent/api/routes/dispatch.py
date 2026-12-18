"""调度台接口：登记任务卡、抢卡、交卡。

为什么要有这一组接口：
    调度流程原先只活在文档和聊天记录里（谁在做哪张卡、做到哪了、交了什么），
    换个人接手就得靠翻聊天记录。落到 tasks + subtasks 之后，
    `xiaoxiao dispatch list` 就是唯一的真实状态。
"""

from __future__ import annotations

import hmac
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from agent.api.deps import require_token
from agent.config.settings import get_settings
from agent.db.session import session_dep
from agent.schemas.dispatch import CardCreate, ClaimIn, ReleaseIn, ReportIn
from agent.services.dispatch_board import CardNotClaimable, CardSpec, DispatchBoard

router = APIRouter(prefix="/api/dispatch", tags=["dispatch"])


@router.get("/cards")
async def list_cards(
    round: str | None = Query(default=None, description="只看某一轮，例如 R1"),
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> list[dict[str, Any]]:
    """当前所有任务卡（按登记顺序）。"""
    return await DispatchBoard(session).list_cards(round)


@router.get("/cards/{card_ref}")
async def get_card(
    card_ref: str,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> dict[str, Any]:
    """单张卡：卡号（R1-T1）、任务 ID、幂等键都能查。"""
    view = await DispatchBoard(session).get_card(card_ref)
    if view is None:
        raise HTTPException(status_code=404, detail=f"卡不存在：{card_ref}")
    return view


@router.post("/cards", status_code=status.HTTP_201_CREATED)
async def create_card(
    payload: CardCreate,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> dict[str, Any]:
    """登记一张卡。重复登记返回已有那张（created=False），不会产生第二行。"""
    spec = CardSpec(
        round_name=payload.round,
        card_id=payload.card_id,
        title=payload.title,
        why=payload.why,
        acceptance=list(payload.acceptance),
        timebox_min=payload.timebox_min,
        branch=payload.branch,
        role=payload.role,
        handle=payload.handle,
    )
    view, created = await DispatchBoard(session).create_card(spec)
    return {**view, "created": created}


@router.post("/cards/{card_ref}/claim")
async def claim_card(
    card_ref: str,
    payload: ClaimIn,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> dict[str, Any]:
    """抢卡。抢到返回 claimed=True；被抢走返回 409 并带上当前领取人。"""
    try:
        won, view = await DispatchBoard(session).claim(card_ref, payload.agent)
    except CardNotClaimable as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if not won:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"这张卡已经被 {view.get('owner') or '别人'} 抢走了",
        )
    return {**view, "claimed": True, "agent": payload.agent}


@router.post("/cards/{card_ref}/release")
async def release_card(
    card_ref: str,
    payload: ReleaseIn,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
    x_admin_token: str | None = Header(default=None, alias="X-Dispatch-Admin-Token"),
) -> dict[str, Any]:
    """释放卡；force 只能由独立管理员令牌授权。"""
    if payload.force:
        expected = get_settings().dispatch_admin_token.get_secret_value()
        if not expected or not x_admin_token or not hmac.compare_digest(x_admin_token, expected):
            raise HTTPException(status_code=403, detail="强制释放需要有效的 X-Dispatch-Admin-Token")
        if not payload.reason.strip():
            raise HTTPException(status_code=422, detail="强制释放必须填写 reason")
    try:
        view = await DispatchBoard(session).release(
            card_ref,
            agent_id=payload.agent,
            force=payload.force,
            reason=payload.reason,
        )
    except CardNotClaimable as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return {**view, "released": True, "by": payload.agent}


@router.post("/cards/{card_ref}/report")
async def report_card(
    card_ref: str,
    payload: ReportIn,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> dict[str, Any]:
    """交卡：分支 / 改动文件 / 门禁三行 / 未解问题，四项齐了才算完成。"""
    try:
        view = await DispatchBoard(session).report(
            card_ref,
            agent_id=payload.agent,
            branch=payload.branch,
            files=list(payload.files),
            gates=list(payload.gates),
            problems=list(payload.problems),
        )
    except CardNotClaimable as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return view
