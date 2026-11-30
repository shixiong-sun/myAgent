"""结果汇总服务（B3 占位版）。

B4 才会实现真正的聚合报告（代码结论 + 模型撰写中文报告）。
现在只做一件事：把所有子任务按「成功 / 失败」分组写进 tasks.aggregate，
并给 tasks.result_summary 一段简短中文摘要，保证任务结束时用户能看到结论。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from agent.core.utils import utcnow
from agent.db.models import Subtask, Task
from agent.schemas.enums import SubtaskStatus


def _item(subtask: Subtask) -> dict[str, Any]:
    """子任务摘要条目（落进 tasks.aggregate 的结构化数据）。"""
    return {
        "id": subtask.id,
        "seq": subtask.seq,
        "title": subtask.title,
        "capability": subtask.capability,
        "status": subtask.status,
        "agent_id": subtask.assigned_agent_id,
    }


async def aggregate_placeholder(
    task: Task, subtasks: Sequence[Subtask]
) -> dict[str, Any]:
    """B3 占位汇总：成功/失败清单 + 简短中文摘要。

    Args:
        task: 当前任务（调用方负责 commit）。
        subtasks: 该任务的全部子任务（调用方已显式查询）。

    Returns:
        写入 tasks.aggregate 的结构化结果。
    """
    completed = [
        _item(subtask)
        for subtask in subtasks
        if subtask.status == SubtaskStatus.COMPLETED.value
    ]
    failed = [
        _item(subtask)
        for subtask in subtasks
        if subtask.status != SubtaskStatus.COMPLETED.value
    ]

    total = len(subtasks)
    if total == 0:
        summary = "任务没有产生任何子任务。"
    elif not failed:
        summary = f"共 {total} 个子任务，全部成功。"
    elif completed:
        failed_titles = "、".join(str(item["title"]) for item in failed[:3])
        summary = (
            f"共 {total} 个子任务：成功 {len(completed)} 个，"
            f"失败 {len(failed)} 个。失败项：{failed_titles}。"
        )
    else:
        summary = f"共 {total} 个子任务，全部失败。"

    aggregate: dict[str, Any] = {
        "mode": "placeholder",
        "total": total,
        "completed_count": len(completed),
        "failed_count": len(failed),
        "completed": completed,
        "failed": failed,
    }
    task.aggregate = aggregate
    task.result_summary = summary
    task.report = summary
    task.updated_at = utcnow()
    return aggregate
