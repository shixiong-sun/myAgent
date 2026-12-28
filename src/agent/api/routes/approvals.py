"""审批接口：批准 / 拒绝。

安全要点（改这段代码前务必读懂）：
    1. 授权凭据 = task_approvals 表里的记录，不是图状态、也不是前端传的布尔值；
    2. 批准时如果带了 plan_hash，必须与数据库里的方案指纹一致，
       防止「用户看的是旧方案，执行的是新方案」；
    3. 批准之后才允许调度器下发，拒绝则直接进终态。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from agent.api.deps import require_token
from agent.core.logging import get_logger
from agent.db.session import session_dep
from agent.schemas.enums import ApprovalDecision, SubtaskStatus, TaskStatus
from agent.schemas.task import ApprovalRequest, ApprovalResult
from agent.services.dispatcher import dispatcher
from agent.services.task_service import TaskService
from agent.workflow.checkpoint import get_planning_graph

logger = get_logger(__name__)

router = APIRouter(prefix="/api/tasks", tags=["approvals"])


async def _resume_graph(task_id: str, decision: str) -> None:
    """把停在审批闸门的图继续跑完（best-effort）。

    失败只记日志：授权以数据库为准，图恢复只是为了流程完整（比如拿到 finalize 的回复）。
    checkpointer 现在是持久化的（workflow/checkpoint.py），进程重启后这里通常能成功；
    只有「这条任务根本没建过图线程」或清理过 checkpoint 时才会失败。
    """
    try:
        from langgraph.types import Command

        await get_planning_graph().ainvoke(
            Command(resume={"decision": decision}),
            config={"configurable": {"thread_id": task_id}},
        )
    except Exception as exc:  # noqa: BLE001 - 不影响执行
        logger.warning("图状态恢复失败（不影响执行）：%s", exc)


@router.post("/{task_id}/approve", response_model=ApprovalResult)
async def approve(
    task_id: str,
    request: ApprovalRequest,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> ApprovalResult:
    """批准方案并立刻开始执行。"""
    service = TaskService(session)
    task = await service.get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task.status != TaskStatus.AWAITING_APPROVAL.value:
        raise HTTPException(status_code=409, detail=f"任务当前状态是 {task.status}，不需要审批")

    try:
        await service.record_approval(
            task,
            ApprovalDecision.APPROVE,
            comment=request.comment,
            plan_hash=request.plan_hash,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    # 方案里若带了 remember（模型提议的长期事实），批准即视为用户确认，这里落库。
    # 放在批准之后而不是生成方案时：模型不能自己往记忆里写东西。
    remembered = (task.plan or {}).get("remember") or {}
    if isinstance(remembered, dict) and remembered:
        for key, value in remembered.items():
            if str(key).strip():
                await service.set_memory(str(key).strip(), str(value))
        logger.info("任务 %s 批准时写入 %d 条记忆", task_id, len(remembered))
    await _resume_graph(task_id, "approve")
    # 后台执行：这里必须立刻返回，否则 CLI 要干等几十秒
    if task.orchestrator_mode == "agents":
        dispatcher.spawn_orchestrated(task_id)
    else:
        dispatcher.spawn(task_id)
    logger.info("任务 %s 已批准，开始执行（模式=%s）", task_id, task.orchestrator_mode)
    return ApprovalResult(
        task_id=task_id,
        decision=ApprovalDecision.APPROVE.value,
        status=TaskStatus.APPROVED.value,
        message="已批准，任务开始执行",
    )


@router.post("/{task_id}/reject", response_model=ApprovalResult)
async def reject(
    task_id: str,
    request: ApprovalRequest,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> ApprovalResult:
    """拒绝方案，任务进入终态。"""
    service = TaskService(session)
    task = await service.get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task.status != TaskStatus.AWAITING_APPROVAL.value:
        raise HTTPException(status_code=409, detail=f"任务当前状态是 {task.status}，不需要审批")

    try:
        await service.record_approval(
            task, ApprovalDecision.REJECT, comment=request.comment, plan_hash=None
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    await _resume_graph(task_id, "reject")
    return ApprovalResult(
        task_id=task_id,
        decision=ApprovalDecision.REJECT.value,
        status=TaskStatus.REJECTED.value,
        message="已拒绝，任务不会执行",
    )


@router.post("/{task_id}/subtasks/{subtask_id}/approve")
async def approve_subtask(
    task_id: str,
    subtask_id: str,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> dict[str, str]:
    """子任务级审批：批准被阻塞的子任务，全部批完后继续调度。

    为什么需要单独的接口：
        计划级审批只代表「用户同意做这件事」；某些高风险子任务（写文件、执行命令）
        还要在真正开跑前再确认一次，这时调度器会把父任务暂停在 awaiting_approval。
    """
    service = TaskService(session)
    task = await service.get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    subtask = await service.get_subtask(subtask_id)
    if subtask is None or subtask.task_id != task_id:
        raise HTTPException(status_code=404, detail="子任务不存在")
    if task.status != TaskStatus.AWAITING_APPROVAL.value:
        raise HTTPException(status_code=409, detail=f"任务当前状态是 {task.status}，不在子任务审批阶段")
    if not subtask.requires_approval:
        raise HTTPException(status_code=409, detail="该子任务不需要单独审批")
    if subtask.approved_at is not None:
        raise HTTPException(status_code=409, detail="该子任务已经批准")
    if subtask.status != SubtaskStatus.BLOCKED.value:
        raise HTTPException(status_code=409, detail=f"子任务当前状态是 {subtask.status}，不在待审批状态")

    if not await service.is_subtask_waiting_for_approval(task_id, subtask_id):
        raise HTTPException(
            status_code=409,
            detail="该子任务尚未到达审批闸门（依赖未完成或上游失败），不能执行子任务审批",
        )

    updated = await service.approve_subtask(task_id, subtask_id)
    if updated is None:
        raise HTTPException(status_code=409, detail="子任务审批已被处理，或任务已不在审批阶段")

    remaining = await service.pending_subtask_approvals(task_id)
    message = "子任务已批准"
    if remaining:
        message = f"子任务已批准，还有 {len(remaining)} 个待审批"
    elif await service.resume_task_after_subtask_approvals(task_id):
        dispatcher.spawn_orchestrated(task_id)
        message = "子任务已批准，继续调度"
    else:
        await session.refresh(task)
        if task.status == TaskStatus.CANCELLED.value:
            message = "子任务已批准，但另一项审批已拒绝，整个任务已取消"
        else:
            message = "子任务已批准，任务状态已变化，请刷新确认"
    return {
        "task_id": task_id,
        "subtask_id": subtask_id,
        "status": updated.status,
        "message": message,
    }


@router.post("/{task_id}/subtasks/{subtask_id}/reject")
async def reject_subtask(
    task_id: str,
    subtask_id: str,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> dict[str, str]:
    """拒绝需单独审批的子任务；为避免执行不完整计划，拒绝会取消整个父任务。"""
    service = TaskService(session)
    task = await service.get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task.status != TaskStatus.AWAITING_APPROVAL.value:
        raise HTTPException(status_code=409, detail=f"任务当前状态是 {task.status}，不能拒绝子任务审批")

    subtask = await service.get_subtask(subtask_id)
    if subtask is None or subtask.task_id != task_id:
        raise HTTPException(status_code=404, detail="子任务不存在")
    if not subtask.requires_approval:
        raise HTTPException(status_code=409, detail="该子任务不需要单独审批")
    if subtask.approved_at is not None:
        raise HTTPException(status_code=409, detail="该子任务已经批准，不能再拒绝")
    if subtask.status != SubtaskStatus.BLOCKED.value:
        raise HTTPException(status_code=409, detail=f"子任务当前状态是 {subtask.status}，不在待审批状态")
    if not await service.is_subtask_waiting_for_approval(task_id, subtask_id):
        raise HTTPException(
            status_code=409,
            detail="该子任务尚未到达审批闸门（依赖未完成或上游失败），不能执行子任务审批",
        )

    reason = f"用户拒绝子任务审批：{subtask.title}"
    claimed = await service.reject_subtask(task_id, subtask_id, reason)
    if claimed is None:
        raise HTTPException(status_code=409, detail="子任务审批已被处理，请刷新后重试")

    result = await dispatcher.cancel_task(task_id, reason=reason)
    if result != "已取消":
        raise HTTPException(status_code=409, detail=result)

    return {
        "task_id": task_id,
        "subtask_id": subtask_id,
        "status": TaskStatus.CANCELLED.value,
        "message": "已拒绝该子任务，整个任务已取消；其他子任务不会继续执行",
    }
