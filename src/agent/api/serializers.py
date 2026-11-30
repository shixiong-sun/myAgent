"""对外数据结构转换：ORM 对象 → Pydantic 模型。

单独一层的原因：ORM 对象挂着 session，直接返回给前端容易触发懒加载错误，
也容易把内部字段（比如 idempotency_key）泄露出去。
"""

from __future__ import annotations

from agent.db.models import Task, TaskStep
from agent.schemas.task import ExecutionPlan, StepRead, TaskRead, TaskSummary


def step_to_read(step: TaskStep) -> StepRead:
    """步骤 ORM → 对外模型。"""
    return StepRead(
        seq=step.seq,
        title=step.title,
        capability=step.capability,
        parameters=step.parameters or {},
        status=step.status,
        exit_code=step.exit_code,
        output=step.output or "",
        error=step.error or "",
        duration_ms=step.duration_ms or 0,
    )


def task_to_read(task: Task) -> TaskRead:
    """任务 ORM → 对外模型（含方案与步骤）。"""
    plan = None
    if task.plan:
        try:
            plan = ExecutionPlan.model_validate(task.plan)
        except Exception:  # noqa: BLE001 - 历史数据可能不符合新结构，别让接口 500
            plan = None

    return TaskRead(
        id=task.id,
        title=task.title,
        user_input=task.user_input,
        intent=task.intent,
        status=task.status,
        risk_level=task.risk_level,
        plan=plan,
        plan_hash=task.plan_hash or "",
        device_id=task.device_id,
        working_directory=task.working_directory,
        report=task.report or "",
        error=task.error or "",
        steps=[step_to_read(step) for step in (task.steps or [])],
        created_at=task.created_at,
        updated_at=task.updated_at,
        started_at=task.started_at,
        finished_at=task.finished_at,
    )


def task_to_summary(task: Task) -> TaskSummary:
    """任务 ORM → 列表行。"""
    return TaskSummary(
        id=task.id,
        title=task.title,
        status=task.status,
        risk_level=task.risk_level,
        created_at=task.created_at,
    )
