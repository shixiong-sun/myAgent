"""子任务调度纯函数：分层、可运行判定、阻塞判定、并发闸门。

为什么单独成文件且保持纯函数：
    调度最容易出 bug 的地方就是「状态判定」，而它恰好最适合单测。
    这些函数不读数据库、不创建协程，输入一批 Subtask 就给出结论；
    dispatcher 只负责把结论翻译成状态迁移与 Agent 运行。
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence

from agent.db.models import Subtask
from agent.schemas.enums import SubtaskStatus

# 这些状态表示「这个子任务永远不会再成功」，依赖它的下游必须 blocked
_BLOCKING_STATUSES = {
    SubtaskStatus.FAILED.value,
    SubtaskStatus.TIMEOUT.value,
    SubtaskStatus.CANCELLED.value,
    SubtaskStatus.BLOCKED.value,
}

# 调度器认为「还可以开跑」的初始状态
_SCHEDULABLE_STATUSES = {
    SubtaskStatus.PENDING.value,
    SubtaskStatus.READY.value,
}

# 真正的终态（blocked 可以因审批通过或上游恢复而重新进入 ready，不算终态）
_TRUE_TERMINAL_STATUSES = {
    SubtaskStatus.COMPLETED.value,
    SubtaskStatus.FAILED.value,
    SubtaskStatus.TIMEOUT.value,
    SubtaskStatus.CANCELLED.value,
}


def is_terminal(status: str) -> bool:
    """子任务是否已经结束（completed / failed / timeout / cancelled）。"""
    return status in _TRUE_TERMINAL_STATUSES


def plan_waves(subtasks: Sequence[Subtask]) -> list[list[Subtask]]:
    """按依赖把子任务分成若干可并行执行的层。

    Args:
        subtasks: 同一任务的全部子任务。

    Returns:
        第 i 层里的子任务只依赖第 0..i-1 层，层内可以并行。
        层内按 seq 排序，保证结果稳定。

    Raises:
        ValueError: 依赖引用了不存在的子任务，或依赖成环。
    """
    by_id = {subtask.id: subtask for subtask in subtasks}
    indegree = {subtask.id: 0 for subtask in subtasks}
    children: dict[str, list[str]] = defaultdict(list)

    for subtask in subtasks:
        for dep in subtask.dependencies or []:
            if dep not in by_id:
                raise ValueError(f"子任务 {subtask.id} 依赖了不存在的子任务：{dep}")
            indegree[subtask.id] += 1
            children[dep].append(subtask.id)

    def order_key(subtask_id: str) -> tuple[int, str]:
        return (by_id[subtask_id].seq, subtask_id)

    current = sorted(
        [subtask_id for subtask_id, degree in indegree.items() if degree == 0],
        key=order_key,
    )
    waves: list[list[Subtask]] = []
    remaining = set(by_id)

    while current:
        waves.append([by_id[subtask_id] for subtask_id in current])
        next_ids: list[str] = []
        for subtask_id in current:
            remaining.discard(subtask_id)
            for child in children[subtask_id]:
                indegree[child] -= 1
                if indegree[child] == 0:
                    next_ids.append(child)
        current = sorted(set(next_ids), key=order_key)

    if remaining:
        stuck = "、".join(sorted(remaining))
        raise ValueError(f"子任务依赖成环，无法分层：{stuck}")
    return waves


def is_waiting_for_approval(subtask: Subtask, by_id: dict[str, Subtask]) -> bool:
    """判断子任务是否真正到达审批闸门，而不是因依赖失败而 blocked。"""
    if (
        not subtask.requires_approval
        or subtask.approved_at is not None
        or subtask.status != SubtaskStatus.BLOCKED.value
    ):
        return False
    return all(
        dep in by_id and by_id[dep].status == SubtaskStatus.COMPLETED.value
        for dep in (subtask.dependencies or [])
    )


def waiting_approval_subtasks(subtasks: Sequence[Subtask]) -> list[Subtask]:
    """返回真正到达审批闸门的子任务；与 ready_subtasks 使用同一依赖语义。"""
    by_id = {subtask.id: subtask for subtask in subtasks}
    return [
        subtask for subtask in subtasks
        if is_waiting_for_approval(subtask, by_id)
    ]


def ready_subtasks(subtasks: Sequence[Subtask]) -> list[Subtask]:
    """返回依赖已全部完成、可以交给 Agent 的子任务。"""
    by_id = {subtask.id: subtask for subtask in subtasks}
    ready: list[Subtask] = []
    for subtask in subtasks:
        if subtask.status not in _SCHEDULABLE_STATUSES:
            continue
        deps = subtask.dependencies or []
        if all(
            dep in by_id and by_id[dep].status == SubtaskStatus.COMPLETED.value
            for dep in deps
        ):
            ready.append(subtask)
    return ready


def blocked_subtasks(subtasks: Sequence[Subtask]) -> list[Subtask]:
    """返回因上游失败/超时/取消/被阻塞而应该置 blocked 的子任务。

    依赖 BLOCKED 也会级联阻塞：A 失败 → B blocked → 依赖 B 的 C 也必须 blocked，
    否则 C 会永远停在 pending，调度器误以为还有活没干完。
    """
    by_id = {subtask.id: subtask for subtask in subtasks}
    blocked: list[Subtask] = []
    for subtask in subtasks:
        if subtask.status not in _SCHEDULABLE_STATUSES:
            continue
        deps = subtask.dependencies or []
        if any(
            dep not in by_id or by_id[dep].status in _BLOCKING_STATUSES
            for dep in deps
        ):
            blocked.append(subtask)
    return blocked


def free_slots(running_count: int, max_parallel: int) -> int:
    """还剩几个并发名额（结果为非负整数）。"""
    return max(0, int(max_parallel) - max(0, int(running_count)))
