"""结果汇总服务：把子任务与运行记录整理成结构化结论 + 中文 Markdown 报告。

顺序刻意是「先代码、后模型」：
    1. 代码侧算不会说谎的东西：完成/失败/超时/取消清单、耗时、改动文件并集、
       每个 Agent 用了多少次、重试次数、完备性；
    2. 再把这份结论交给模型写成中文报告；模型挂了就用代码拼的 Markdown 兜底。

落库字段：
    tasks.aggregate      结构化 JSON（手机端/CLI/后续接口都读它）
    tasks.result_summary 中文 Markdown 报告
    tasks.report         与 result_summary 一致，保持旧接口/通知口径可用
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select

from agent.core.logging import get_logger
from agent.core.utils import (
    elapsed_seconds,
    format_duration,
    truncate,
    utcnow,
)
from agent.db.models import AgentRun, Subtask, Task
from agent.db.session import get_session_factory
from agent.schemas.enums import SubtaskStatus, TaskStatus
from agent.services.task_service import TaskService
from agent.workflow.aggregator import (
    attach_suggestions,
    generate_markdown,
)

logger = get_logger(__name__)

# 结构化结论里每个子任务结果保留的长度（模型提示词要求截断到 2000）
_STRUCTURED_RESULT_LIMIT = 2000
# 持久化的错误文本上限
_STRUCTURED_ERROR_LIMIT = 1000

_COMPLETED = SubtaskStatus.COMPLETED.value
_FAILED = SubtaskStatus.FAILED.value
_TIMEOUT = SubtaskStatus.TIMEOUT.value
_CANCELLED = SubtaskStatus.CANCELLED.value
_BLOCKED = SubtaskStatus.BLOCKED.value
# 还没到终态的子任务（理论上调度结束时不该有，但汇总要如实报告「没完成」）
_INCOMPLETE = {
    SubtaskStatus.PENDING.value,
    SubtaskStatus.READY.value,
    SubtaskStatus.ASSIGNED.value,
    SubtaskStatus.RUNNING.value,
}


@dataclass
class AggregateResult:
    """一次汇总的返回值：状态、Markdown 报告、结构化结论。"""

    status: TaskStatus
    markdown: str
    structured: dict[str, Any]


def _artifacts_of_run(run: AgentRun) -> list[str]:
    """取一次运行产出的文件路径（兼容 meta.artifacts 与 meta.result.artifacts）。"""
    meta = run.meta or {}
    raw = meta.get("artifacts")
    if not isinstance(raw, list):
        nested = meta.get("result")
        raw = nested.get("artifacts") if isinstance(nested, dict) else []
    if not isinstance(raw, list):
        return []
    result: list[str] = []
    for item in raw:
        path = str(item).strip()
        if path and path not in result:
            result.append(path)
    return result


def _runs_duration(runs: list[AgentRun]) -> float:
    """一次子任务所有尝试累计耗时（子任务没记录 started_at 时的兜底）。"""
    total = 0.0
    for run in runs:
        seconds = elapsed_seconds(run.started_at, run.finished_at)
        if seconds is not None:
            total += seconds
    return total


def _subtask_item(subtask: Subtask, runs: list[AgentRun]) -> dict[str, Any]:
    """把子任务 + 它的运行记录压成结构化条目。"""
    duration = elapsed_seconds(subtask.started_at, subtask.finished_at)
    if duration is None and runs:
        duration = _runs_duration(runs)

    artifacts: list[str] = []
    for run in runs:
        for path in _artifacts_of_run(run):
            if path not in artifacts:
                artifacts.append(path)

    return {
        "id": subtask.id,
        "seq": subtask.seq,
        "title": subtask.title,
        "capability": subtask.capability,
        "status": subtask.status,
        "agent_id": subtask.assigned_agent_id,
        "dependencies": list(subtask.dependencies or []),
        "started_at": subtask.started_at.isoformat() if subtask.started_at else None,
        "finished_at": subtask.finished_at.isoformat() if subtask.finished_at else None,
        "duration_seconds": round(duration, 3) if duration is not None else None,
        "duration": format_duration(duration),
        "summary": truncate(subtask.result or "", _STRUCTURED_RESULT_LIMIT),
        "error": truncate(subtask.error or "", _STRUCTURED_ERROR_LIMIT),
        "artifacts": artifacts,
        "runs": [
            {
                "id": run.id,
                "agent_id": run.agent_id,
                "attempt": run.attempt,
                "status": run.status,
                "exit_code": run.exit_code,
                "duration_seconds": round(
                    elapsed_seconds(run.started_at, run.finished_at) or 0.0, 3
                ),
                "duration": format_duration(
                    elapsed_seconds(run.started_at, run.finished_at)
                ),
            }
            for run in runs
        ],
    }


def _agent_stats(runs: list[AgentRun]) -> list[dict[str, Any]]:
    """统计每个 Agent 被用了多少次、成功/失败几次、重试几次、累计耗时。"""
    stats: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "agent_id": "",
            "runs": 0,
            "completed": 0,
            "failed": 0,
            "timeout": 0,
            "cancelled": 0,
            "retries": 0,
            "duration_seconds": 0.0,
        }
    )
    for run in runs:
        entry = stats[run.agent_id]
        entry["agent_id"] = run.agent_id
        entry["runs"] += 1
        if run.attempt > 1:
            entry["retries"] += 1
        if run.status in entry:
            entry[run.status] += 1
        seconds = elapsed_seconds(run.started_at, run.finished_at)
        if seconds is not None:
            entry["duration_seconds"] += seconds

    result: list[dict[str, Any]] = []
    for agent_id in sorted(stats):
        entry = stats[agent_id]
        entry["duration_seconds"] = round(float(entry["duration_seconds"]), 3)
        entry["duration"] = format_duration(float(entry["duration_seconds"]))
        result.append(entry)
    return result


def _overall_status(total: int, completed_count: int) -> TaskStatus:
    """完备性判定：全完成成功；有成功项 PARTIAL；否则 FAILED。"""
    if total > 0 and completed_count == total:
        return TaskStatus.SUCCEEDED
    if completed_count > 0:
        return TaskStatus.PARTIAL
    return TaskStatus.FAILED


def _build_structured(
    task: Task,
    subtasks: list[Subtask],
    runs: list[AgentRun],
) -> dict[str, Any]:
    """汇总代码侧可以确定的事实（不调用模型）。"""
    runs_by_subtask: dict[str, list[AgentRun]] = defaultdict(list)
    for run in runs:
        runs_by_subtask[run.subtask_id].append(run)
    for rows in runs_by_subtask.values():
        rows.sort(key=lambda row: row.attempt)

    timeline = [
        _subtask_item(subtask, runs_by_subtask.get(subtask.id, []))
        for subtask in subtasks
    ]
    completed = [item for item in timeline if item["status"] == _COMPLETED]
    failed = [item for item in timeline if item["status"] == _FAILED]
    timeout = [item for item in timeline if item["status"] == _TIMEOUT]
    cancelled = [item for item in timeline if item["status"] == _CANCELLED]
    blocked = [item for item in timeline if item["status"] == _BLOCKED]
    incomplete = [item for item in timeline if item["status"] in _INCOMPLETE]

    files: list[str] = []
    for item in timeline:
        for path in item["artifacts"]:
            if path not in files:
                files.append(path)

    total = len(timeline)
    status = _overall_status(total, len(completed))
    total_duration = elapsed_seconds(task.started_at, task.finished_at or utcnow())

    structured: dict[str, Any] = {
        "mode": "agents",
        "goal": task.user_input,
        "status": status.value,
        "total": total,
        "completed_count": len(completed),
        # 与 B3 占位版保持同义：非 completed 的都算「没成功」
        "failed_count": total - len(completed),
        "timeout_count": len(timeout),
        "cancelled_count": len(cancelled),
        "blocked_count": len(blocked),
        "incomplete_count": len(incomplete),
        "all_completed": total > 0 and len(completed) == total,
        "retry_count": sum(1 for run in runs if run.attempt > 1),
        "files": files,
        "agents": _agent_stats(runs),
        "timeline": timeline,
        "completed": completed,
        "failed": failed,
        "timeout": timeout,
        "cancelled": cancelled,
        "blocked": blocked,
        "incomplete": incomplete,
        "total_duration_seconds": round(total_duration, 3)
        if total_duration is not None
        else None,
        "total_duration": format_duration(total_duration),
    }
    return attach_suggestions(structured)


async def aggregate(task_id: str) -> AggregateResult:
    """汇总一个任务：算结构化结论 → 写中文报告 → 落库。

    Args:
        task_id: 要汇总的任务。

    Returns:
        AggregateResult（含建议的最终状态、Markdown、结构化数据）。

    Raises:
        ValueError: 任务不存在。
    """
    session_factory = get_session_factory()
    async with session_factory() as session:
        service = TaskService(session)
        task = await service.get_task(task_id)
        if task is None:
            raise ValueError(f"任务不存在：{task_id}")

        subtasks = await service.list_subtasks(task_id)
        runs = list(
            (
                await session.scalars(
                    select(AgentRun)
                    .where(AgentRun.task_id == task_id)
                    .order_by(AgentRun.started_at, AgentRun.attempt)
                )
            ).all()
        )

        structured = _build_structured(task, subtasks, runs)
        markdown = await generate_markdown(structured)

        task.aggregate = structured
        task.result_summary = markdown
        # 旧接口 / 通知读 tasks.report：保持一致，避免两套口径
        task.report = markdown
        task.updated_at = utcnow()
        await session.commit()

    status = TaskStatus(str(structured["status"]))
    logger.info(
        "任务 %s 汇总完成：%s（%d/%d 子任务成功，%d 个改动文件）",
        task_id,
        status.value,
        int(structured["completed_count"]),
        int(structured["total"]),
        len(structured["files"]),
    )
    return AggregateResult(status=status, markdown=markdown, structured=structured)
