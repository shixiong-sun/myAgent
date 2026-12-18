"""主动自动化接口：/api/automations 与 /api/webhooks/{name}（阶段 5）。

规则默认禁用，启用后才生效；入站 webhook 走 HMAC 验签（GitHub 同款），
验签失败返回 401，不触发任何动作。失败重规划只给建议，绝不自动执行。
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from agent.api.deps import require_token
from agent.db.models import AgentRun, Subtask, Task
from agent.db.session import session_dep
from agent.services.automation_manager import (
    AutomationManager,
    WebhookRejected,
    analyze_failure,
)

router = APIRouter(prefix="/api/automations", tags=["automations"])


MAX_WEBHOOK_BODY_BYTES = 1_048_576


async def _read_bounded_webhook_body(request: Request) -> bytes:
    """有界读取入站 webhook，避免无 Content-Length 的超大请求耗尽内存。"""
    raw_length = request.headers.get("content-length")
    if raw_length is not None:
        try:
            content_length = int(raw_length)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Content-Length 不合法") from exc
        if content_length < 0:
            raise HTTPException(status_code=400, detail="Content-Length 不合法")
        if content_length > MAX_WEBHOOK_BODY_BYTES:
            raise HTTPException(status_code=413, detail="Webhook 请求体超过 1 MiB 上限")

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_WEBHOOK_BODY_BYTES:
            raise HTTPException(status_code=413, detail="Webhook 请求体超过 1 MiB 上限")
        chunks.append(chunk)
    return b"".join(chunks)


class AutomationCreate(BaseModel):
    """创建一条自动化规则。"""

    name: str = Field(min_length=1, max_length=128)
    trigger_type: str = Field(description="interval / webhook / failure")
    action: str = Field(description="create_task / notify")
    action_prompt: str = Field(default="", max_length=4000)
    interval_seconds: int | None = Field(default=None, ge=1)
    webhook_secret: str | None = Field(default=None, max_length=256)
    event_filter: str = Field(default="", max_length=256)
    enabled: bool = False


class AutomationItem(BaseModel):
    """规则摘要。"""

    id: str
    name: str
    trigger_type: str
    action: str
    enabled: bool
    interval_seconds: int | None
    event_filter: str
    next_run_at: str | None

    @classmethod
    def from_model(cls, row: Any) -> AutomationItem:
        """从 ORM 构造。"""
        return cls(
            id=row.id,
            name=row.name,
            trigger_type=row.trigger_type,
            action=row.action,
            enabled=bool(row.enabled),
            interval_seconds=row.interval_seconds,
            event_filter=row.event_filter,
            next_run_at=row.next_run_at.isoformat() if row.next_run_at else None,
        )


@router.post("", response_model=AutomationItem)
async def create_automation(
    request: AutomationCreate,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> AutomationItem:
    """创建规则（默认禁用）。"""
    manager = AutomationManager(session)
    try:
        record = await manager.create(
            request.name,
            request.trigger_type,
            request.action,
            request.action_prompt,
            interval_seconds=request.interval_seconds,
            webhook_secret=request.webhook_secret,
            event_filter=request.event_filter,
            enabled=request.enabled,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await session.commit()
    return AutomationItem.from_model(record)


@router.get("", response_model=list[AutomationItem])
async def list_automations(
    enabled_only: bool = Query(False),
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> list[AutomationItem]:
    """列出规则。"""
    rows = await AutomationManager(session).list_rules(enabled_only=enabled_only)
    return [AutomationItem.from_model(row) for row in rows]


@router.post("/{automation_id}/enable", response_model=AutomationItem)
async def enable_automation(
    automation_id: str,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> AutomationItem:
    """启用规则。"""
    try:
        record = await AutomationManager(session).set_enabled(automation_id, True)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if record is None:
        raise HTTPException(status_code=404, detail=f"规则不存在：{automation_id}")
    await session.commit()
    return AutomationItem.from_model(record)


@router.post("/{automation_id}/disable", response_model=AutomationItem)
async def disable_automation(
    automation_id: str,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> AutomationItem:
    """禁用规则。"""
    record = await AutomationManager(session).set_enabled(automation_id, False)
    if record is None:
        raise HTTPException(status_code=404, detail=f"规则不存在：{automation_id}")
    await session.commit()
    return AutomationItem.from_model(record)


@router.delete("/{automation_id}")
async def delete_automation(
    automation_id: str,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> dict[str, object]:
    """删除规则及其触发记录。"""
    deleted = await AutomationManager(session).delete(automation_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"规则不存在：{automation_id}")
    await session.commit()
    return {"deleted": True}


@router.post("/{automation_id}/trigger")
async def trigger_automation(
    automation_id: str,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> dict[str, Any]:
    """手动触发一次（排障用）。"""
    manager = AutomationManager(session)
    record = await manager.get(automation_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"规则不存在：{automation_id}")
    run = await manager.trigger(record, trigger="manual")
    await session.commit()
    return {"run_id": run.id, "status": run.status, "result": run.result, "error": run.error}


@router.get("/runs/recent")
async def recent_automation_runs(
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> list[dict[str, Any]]:
    """最近的触发记录。"""
    runs = await AutomationManager(session).recent_runs()
    return [
        {
            "id": run.id,
            "automation_id": run.automation_id,
            "trigger": run.trigger,
            "event": run.event,
            "status": run.status,
            "result": run.result,
            "error": run.error,
            "created_at": run.created_at.isoformat() if run.created_at else "",
        }
        for run in runs
    ]


@router.get("/replan/{task_id}")
async def replan_failed_task(
    task_id: str,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> dict[str, Any]:
    """失败后重规划建议（只建议不执行，需用户审批）。"""
    task = await session.get(Task, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail=f"任务不存在：{task_id}")
    from sqlalchemy import select

    subtasks = (await session.scalars(select(Subtask).where(Subtask.task_id == task_id))).all()
    runs = (await session.scalars(select(AgentRun).where(AgentRun.task_id == task_id))).all()
    return analyze_failure(task, subtasks, runs)


# ---------------------------------------------------------------- 入站 Webhook
webhook_router = APIRouter(prefix="/api/webhooks", tags=["webhooks"])


@webhook_router.post("/{name}")
async def inbound_webhook(
    name: str,
    request: Request,
    session: AsyncSession = Depends(session_dep),
) -> dict[str, Any]:
    """接收外部 webhook（GitHub / 监控 / 自定义），验签后触发规则。

    不挂 require_token：外部服务没有 myAgent 令牌，用 HMAC 签名鉴权。
    所有请求体先执行 1 MiB 有界读取，再进行 HMAC 验签。
    """
    body = await _read_bounded_webhook_body(request)
    event = request.headers.get("X-GitHub-Event") or request.headers.get("X-Event") or ""
    signature = request.headers.get("X-Hub-Signature-256") or request.headers.get("X-Signature")
    manager = AutomationManager(session)
    try:
        record = await manager.verify_webhook(name, event, body, signature)
    except WebhookRejected as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc

    try:
        payload = json.loads(body or b"{}")
    except json.JSONDecodeError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    # 带上投递 ID 做幂等（GitHub 重投同一 delivery 不会建两个任务）
    delivery_id = request.headers.get("X-GitHub-Delivery") or ""
    payload["delivery_id"] = delivery_id

    run = await manager.trigger(record, trigger="webhook", event=event, payload=payload)
    await session.commit()
    return {
        "accepted": True,
        "run_id": run.id,
        "status": run.status,
        "task_id": run.created_task_id,
    }
