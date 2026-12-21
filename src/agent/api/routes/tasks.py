"""任务查询接口：列表、详情、日志、证据、取消。

注意路由声明顺序：/recent 必须写在 /{task_id} 之前，
否则 FastAPI 会把 "recent" 当成 task_id 去查库。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agent.api.deps import require_token
from agent.api.serializers import task_to_read, task_to_summary
from agent.api.sse import ReplayWatermark, format_event, resolve_after
from agent.core.utils import elapsed_seconds, format_duration, truncate
from agent.db.models import AgentRun
from agent.db.session import session_dep
from agent.schemas.enums import TaskStatus
from agent.schemas.task import TaskRead, TaskSummary
from agent.services.dispatcher import dispatcher
from agent.services.monitor import task_event_bus
from agent.services.task_service import TaskService

router = APIRouter(prefix="/api/tasks", tags=["tasks"])

# SSE 心跳间隔（秒）：15 秒一条注释，代理/手机端不会误判连接已死
SSE_HEARTBEAT_SECONDS = 15.0
# 子任务/运行列表里结果摘要的长度
_LIST_RESULT_LIMIT = 500
# run 输出尾部的长度
_RUN_OUTPUT_TAIL = 500


@router.get("/recent", response_model=list[TaskSummary])
async def recent_tasks(
    limit: int = Query(default=10, ge=1, le=100),
    include_cards: bool = Query(default=False, description="把调度卡也算进任务列表"),
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> list[TaskSummary]:
    """最近的任务列表（默认不含调度卡）。"""
    service = TaskService(session)
    return [
        task_to_summary(task)
        for task in await service.list_tasks(limit=limit, include_cards=include_cards)
    ]


@router.get("", response_model=list[TaskSummary])
async def list_tasks(
    limit: int = Query(default=20, ge=1, le=200),
    status_filter: str | None = Query(default=None, alias="status"),
    include_cards: bool = Query(default=False, description="把调度卡也算进任务列表"),
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> list[TaskSummary]:
    """任务列表，可按状态过滤（默认不含调度卡）。"""
    service = TaskService(session)
    rows = await service.list_tasks(
        limit=limit, status=status_filter, include_cards=include_cards
    )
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


@router.get("/{task_id}/subtasks")
async def get_subtasks(
    task_id: str,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> list[dict[str, Any]]:
    """子任务列表：状态、Agent、依赖、耗时与结果摘要。"""
    service = TaskService(session)
    if await service.get_task(task_id) is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    rows = await service.list_subtasks(task_id)
    return [
        {
            "id": row.id,
            "seq": row.seq,
            "title": row.title,
            "description": row.description,
            "capability": row.capability,
            "status": row.status,
            "agent_id": row.assigned_agent_id,
            "dependencies": list(row.dependencies or []),
            "requires_approval": row.requires_approval,
            "approved_at": row.approved_at.isoformat() if row.approved_at else None,
            "started_at": row.started_at.isoformat() if row.started_at else None,
            "finished_at": row.finished_at.isoformat() if row.finished_at else None,
            "duration_seconds": elapsed_seconds(row.started_at, row.finished_at),
            "duration": format_duration(
                elapsed_seconds(row.started_at, row.finished_at)
            ),
            "result_summary": truncate(row.result or "", _LIST_RESULT_LIMIT),
            "error": row.error,
        }
        for row in rows
    ]


@router.get("/{task_id}/runs")
async def get_runs(
    task_id: str,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> list[dict[str, Any]]:
    """运行记录：Agent、attempt、状态、退出码、耗时与输出尾部 500 字。"""
    service = TaskService(session)
    if await service.get_task(task_id) is None:
        raise HTTPException(status_code=404, detail="任务不存在")

    subtasks = {row.id: row for row in await service.list_subtasks(task_id)}
    runs = (
        await session.scalars(
            select(AgentRun)
            .where(AgentRun.task_id == task_id)
            .order_by(AgentRun.started_at, AgentRun.attempt)
        )
    ).all()
    payload: list[dict[str, Any]] = []
    for run in runs:
        seconds = elapsed_seconds(run.started_at, run.finished_at)
        parent = subtasks.get(run.subtask_id)
        payload.append(
            {
                "id": run.id,
                "subtask_id": run.subtask_id,
                "subtask_title": parent.title if parent is not None else None,
                "agent_id": run.agent_id,
                "attempt": run.attempt,
                "status": run.status,
                "exit_code": run.exit_code,
                "started_at": run.started_at.isoformat() if run.started_at else None,
                "finished_at": run.finished_at.isoformat() if run.finished_at else None,
                "duration_seconds": seconds,
                "duration": format_duration(seconds),
                # 只回尾部：完整输出可能几十万字符，手机端不需要
                "output_tail": (run.output or "")[-_RUN_OUTPUT_TAIL:],
                "error": run.error,
                "artifacts": (run.meta or {}).get("artifacts") or [],
            }
        )
    return payload


@router.get("/{task_id}/report")
async def get_report(
    task_id: str,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> dict[str, Any]:
    """汇总报告：Markdown + 结构化结论；还没汇总完成时返回 404。"""
    service = TaskService(session)
    task = await service.get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task.aggregate is None or not task.result_summary:
        raise HTTPException(
            status_code=404,
            detail=f"任务尚未完成汇总，报告暂不可用（当前状态：{task.status}）",
        )
    return {
        "markdown": task.result_summary,
        "structured": task.aggregate,
        "status": task.status,
    }


async def _event_stream(
    task_id: str, after: int = 0
) -> AsyncIterator[str]:
    """SSE 事件流：先订阅，再回放历史，最后接实时（顺序别改）。

    为什么顺序是「订阅 → 回放」：
        反过来（回放 → 订阅）时，`await replay()` 期间发生的事件既不在历史查询结果里，
        也进不了还没成立的订阅，会永久丢失。现在订阅先登记，窗口内的事件至少落在队列里，
        回放结束后用「回放水位（时刻 + 指纹）」把真正重复的那几条去重掉。

    为什么还要回放：
        事件现在会落库（execution_logs），用户中途关掉页面再打开、
        或者手机断网重连，都应该能看到之前发生过什么。
        ``after`` > 0 时分页补它之后的全部事件；``after`` = 0 时补最近一页。

    用独立的 pump 协程从异步生成器取事件，避免 ``wait_for(anext(...))``
    超时取消时把异步生成器一起关掉；客户端断开时 finally 会取消 pump 并退订。
    """
    from agent.services.event_store import event_store

    # 1) 先订阅：subscribe() 调用即登记，晚于它的发布一定进队列
    iterator = task_event_bus.subscribe(task_id)
    # 有界队列：客户端读得慢时靠事件总线的「丢最旧」策略限流，内存不会无限涨
    queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=1000)

    async def _pump() -> None:
        try:
            async for event in iterator:
                await queue.put(event)
        finally:
            # 哨兵：告诉主循环「事件源已结束」
            await queue.put(None)

    pump = asyncio.create_task(_pump(), name=f"sse-pump-{task_id}")
    # 回放水位：时刻 + 指纹。只比时刻会把同一微秒的另一条新事件误判成重复
    watermark = ReplayWatermark()
    try:
        # 2) 再回放：分页补到最新一条
        async for item in event_store.iter_replay(task_id=task_id, after_id=after):
            watermark.observe(item)
            yield format_event(item)
        # 3) 实时：跳过已被回放覆盖的（同刻且同指纹），其余原样推送
        while True:
            try:
                event = await asyncio.wait_for(
                    queue.get(), timeout=SSE_HEARTBEAT_SECONDS
                )
            except asyncio.TimeoutError:
                # SSE 注释行：客户端会忽略，但能保活 TCP 连接
                yield ": keep-alive\n\n"
                continue
            if event is None:
                break
            if watermark.is_duplicate(event):
                continue
            yield format_event(event)
    finally:
        pump.cancel()
        await asyncio.gather(pump, return_exceptions=True)
        await iterator.aclose()


@router.get("/{task_id}/events")
async def task_events(
    task_id: str,
    request: Request,
    after: int = Query(default=0, ge=0, description="只回放该 id 之后的事件"),
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> StreamingResponse:
    """SSE 进度流：先回放历史（断线补投），再推实时事件。

    续订方式：把事件里的 ``id`` 记下来，重连时带 ``?after=<id>``
    或标准头 ``Last-Event-ID: <id>``。
    """
    service = TaskService(session)
    if await service.get_task(task_id) is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return StreamingResponse(
        _event_stream(task_id, resolve_after(request, after)),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            # nginx 反代时禁用缓冲，否则事件会被攒着一次发
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/{task_id}/logs")
async def get_logs(
    task_id: str,
    limit: int = Query(default=200, ge=1, le=1000),
    after_id: int = Query(default=0, ge=0, description="只取该日志 id 之后的记录"),
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> list[dict[str, Any]]:
    """任务执行日志。"""
    service = TaskService(session)
    if await service.get_task(task_id) is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    logs = await service.logs_of(task_id, limit=limit, after_id=after_id)
    return [
        {
            "id": log.id,
            "time": log.created_at.isoformat() if log.created_at else None,
            "kind": log.kind,
            "level": log.level,
            "seq": log.step_seq,
            "device": log.device_id,
            "run_id": log.run_id,
            "source_event_id": log.source_event_id,
            "subtask_id": log.subtask_id,
            "agent_id": log.agent_id,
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


@router.post("/{task_id}/retry")
async def retry_task(
    task_id: str,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> dict[str, str]:
    """手动重新运行失败/部分完成的任务（阶段 6）。

    只做「重新入队」：已完成的子任务保留结果不重跑，未完成的重置为 pending，
    任务回到 approved 后由调度器重新原子抢占。总运行时长与重试预算重新起算，
    否则「上次超时」会把这次直接卡死。

    拒绝的场景：
        - 任务不存在（404）
        - 任务还在跑（409，先取消再重跑）
        - 任务从未开始（pending/planning，409，正常流程会自动跑，不需要重跑）
        - 任务已成功（409，没必要）
    """
    service = TaskService(session)
    task = await service.get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task.status in {
        TaskStatus.PENDING.value,
        TaskStatus.PLANNING.value,
        TaskStatus.APPROVED.value,
        TaskStatus.RUNNING.value,
    }:
        raise HTTPException(
            status_code=409,
            detail=f"任务仍在进行中（{task.status}），无需重新运行；如需重启请先取消",
        )
    if task.status == TaskStatus.SUCCEEDED.value:
        raise HTTPException(status_code=409, detail="任务已成功，无需重新运行")
    if task.orchestrator_mode != "agents":
        raise HTTPException(
            status_code=409, detail="只有 agents 模式的任务支持重新运行"
        )

    if not await service.reset_for_retry(task):
        raise HTTPException(status_code=409, detail="没有可重新运行的子任务")

    # 清掉旧的租约痕迹，让恢复轮询器/调度器能顺利重新接管
    await service.heartbeat(task_id)
    dispatcher.spawn_orchestrated(task_id)
    return {"task_id": task_id, "message": "已重新入队，未完成的子任务将重新执行"}
