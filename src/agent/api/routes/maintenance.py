"""自我维护接口（阶段 8）：体检 / 提案 / 批准 / 驳回。

边界：
    - 体检与提案都是只读（提案本身只写一张提案表）；
    - 批准只建「分支引用」（`git branch`，不切工作区），且要显式打开开关；
    - 没有任何接口会自动改代码、合并或发布。
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from agent.api.deps import require_token
from agent.db.models import MaintenancePlan
from agent.db.session import session_dep
from agent.services.self_maintenance import (
    MaintenanceService,
    git_snapshot,
    repo_root,
    run_gates,
    scan_repository,
)

router = APIRouter(prefix="/api/maintenance", tags=["maintenance"])

# 门禁互斥锁：一次 /gates 会起三个子进程（pytest 约 40 s）。并发调用会叠出多份
# pytest 把整机压满——本项目多次「负载敏感假红」就是这么来的，所以在入口就拦住。
_GATES_LOCK = asyncio.Lock()


class ProposeRequest(BaseModel):
    """发起一次体检提案。"""

    run_gates: bool = Field(default=True, description="是否连门禁一起跑（会起子进程，较慢）")


class DecisionRequest(BaseModel):
    """批准 / 驳回时的说明。"""

    comment: str = Field(default="", max_length=2000)


def _summary(row: MaintenancePlan) -> dict[str, Any]:
    """提案摘要（列表用）。"""
    return {
        "id": row.id,
        "status": row.status,
        "title": row.title,
        "branch": row.branch,
        "risk_level": row.risk_level,
        "actions": len((row.plan or {}).get("actions") or []),
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


@router.get("/scan")
async def scan(_: None = Depends(require_token)) -> dict[str, Any]:
    """只读体检：规模、待办标记、大文件 + git 快照（不跑门禁）。"""
    root = repo_root()
    return {"scan": scan_repository(root), "git": await git_snapshot(root)}


@router.get("/gates")
async def gates(_: None = Depends(require_token)) -> dict[str, Any]:
    """跑一遍质量门禁（ruff / mypy / pytest），返回逐项结果。

    互斥：拿不到锁直接 429，而不是排队——排队会让调用方以为「慢但能成」，
    然后继续调，最后还是叠出一堆子进程。
    """
    if _GATES_LOCK.locked():
        raise HTTPException(
            status_code=429,
            detail="门禁正在运行（一次起三个子进程，pytest 约 40 秒），请稍后再试",
        )
    async with _GATES_LOCK:
        return await run_gates(repo_root())


@router.post("/plans")
async def propose(
    request: ProposeRequest,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> dict[str, Any]:
    """体检并落一条提案（状态 proposed，等你决定）。"""
    if request.run_gates and _GATES_LOCK.locked():
        raise HTTPException(
            status_code=429,
            detail="门禁正在运行，等这一轮结束再发起体检（要跳过门禁可传 run_gates=false）",
        )
    if request.run_gates:
        async with _GATES_LOCK:
            record = await MaintenanceService(session).propose(run_quality_gates=True)
    else:
        record = await MaintenanceService(session).propose(run_quality_gates=False)
    await session.commit()
    return {**_summary(record), "report": record.report, "plan": record.plan}


@router.get("/plans")
async def list_plans(
    limit: int = Query(default=20, ge=1, le=100),
    status: str | None = Query(default=None, max_length=16),
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> list[dict[str, Any]]:
    """提案列表（新→旧）。"""
    rows = await MaintenanceService(session).list_plans(limit=limit, status=status)
    return [_summary(row) for row in rows]


@router.get("/plans/{plan_id}")
async def get_plan(
    plan_id: str,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> dict[str, Any]:
    """提案详情（含完整报告与证据）。"""
    row = await MaintenanceService(session).get(plan_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"提案不存在：{plan_id}")
    return {
        **_summary(row),
        "report": row.report,
        "plan": row.plan,
        "findings": row.findings,
    }


@router.post("/plans/{plan_id}/approve")
async def approve_plan(
    plan_id: str,
    request: DecisionRequest,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> dict[str, Any]:
    """批准提案：标记 approved，并按开关决定是否建分支引用（不改代码）。"""
    try:
        result = await MaintenanceService(session).approve(plan_id, comment=request.comment)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await session.commit()
    return result


@router.post("/plans/{plan_id}/reject")
async def reject_plan(
    plan_id: str,
    request: DecisionRequest,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> dict[str, Any]:
    """驳回提案（只有 proposed 状态可以驳回）。"""
    try:
        row = await MaintenanceService(session).reject(plan_id, comment=request.comment)
    except ValueError as exc:
        detail = str(exc)
        raise HTTPException(
            status_code=404 if "不存在" in detail else 409, detail=detail
        ) from exc
    await session.commit()
    return _summary(row)
