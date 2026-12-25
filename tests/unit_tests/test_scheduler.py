"""子任务调度纯函数单元测试：分层、ready、blocked、并发闸门。"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from agent.db.models import Subtask
from agent.schemas.enums import SubtaskStatus
from agent.services.scheduler import (
    blocked_subtasks,
    free_slots,
    plan_waves,
    ready_subtasks,
)


def _st(
    sid: str,
    *,
    deps: list[str] | None = None,
    status: SubtaskStatus = SubtaskStatus.PENDING,
    seq: int = 1,
) -> Subtask:
    """构造一个未落库的 Subtask（纯函数只读字段）。"""
    return Subtask(
        id=sid,
        task_id="task_1",
        seq=seq,
        title=sid,
        description=sid,
        capability="code_analysis",
        dependencies=deps or [],
        status=status.value,
        requires_approval=False,
    )


def test_plan_waves_groups_by_dependency() -> None:
    """s3 依赖 s1，s4 依赖 s2+s3 → 三层。"""
    s1 = _st("s1", seq=1)
    s2 = _st("s2", seq=2)
    s3 = _st("s3", deps=["s1"], seq=3)
    s4 = _st("s4", deps=["s2", "s3"], seq=4)

    waves = plan_waves([s1, s2, s3, s4])

    assert [[row.id for row in wave] for wave in waves] == [
        ["s1", "s2"],
        ["s3"],
        ["s4"],
    ]


def test_plan_waves_rejects_cycle() -> None:
    """依赖成环必须报错，而不是静默产生空层。"""
    s1 = _st("s1", deps=["s2"])
    s2 = _st("s2", deps=["s1"])

    with pytest.raises(ValueError, match="成环"):
        plan_waves([s1, s2])


def test_ready_subtasks_only_deps_completed() -> None:
    """依赖全部 completed 才 ready；pending / running 的依赖都会挡住。"""
    done = _st("s1", status=SubtaskStatus.COMPLETED)
    pending_dep = _st("s2", deps=["s1"])
    blocked_dep = _st("s3", deps=["s2"])
    independent = _st("s4")

    ready = ready_subtasks([done, pending_dep, blocked_dep, independent])

    assert {row.id for row in ready} == {"s2", "s4"}


def test_ready_subtasks_includes_approved_ready() -> None:
    """审批通过后 BLOCKED → READY 的子任务应重新进入可调度集合。"""
    done = _st("s1", status=SubtaskStatus.COMPLETED)
    approved = _st("s2", deps=["s1"], status=SubtaskStatus.READY)

    assert [row.id for row in ready_subtasks([done, approved])] == ["s2"]

def test_ready_subtasks_excludes_unapproved_high_risk_work() -> None:
    """requires_approval=true 且没有 approved_at 的子任务不能被调度。"""
    waiting = _st("s1")
    waiting.requires_approval = True
    approved = _st("s2", status=SubtaskStatus.READY)
    approved.requires_approval = True
    approved.approved_at = datetime.now(timezone.utc)

    assert [row.id for row in ready_subtasks([waiting, approved])] == ["s2"]


def test_blocked_subtasks_direct_and_cascade() -> None:
    """依赖 failed 的 pending 子任务 blocked；它 blocked 后再级联下游。"""
    failed = _st("s1", status=SubtaskStatus.FAILED)
    downstream = _st("s2", deps=["s1"])
    deeper = _st("s3", deps=["s2"])

    first = blocked_subtasks([failed, downstream, deeper])
    assert [row.id for row in first] == ["s2"]

    downstream.status = SubtaskStatus.BLOCKED.value
    second = blocked_subtasks([failed, downstream, deeper])
    assert [row.id for row in second] == ["s3"]


def test_blocked_subtasks_handles_missing_dependency() -> None:
    """依赖引用了不存在的子任务：不能永远 pending，按 blocked 处理。"""
    orphan = _st("s9", deps=["missing"])

    assert [row.id for row in blocked_subtasks([orphan])] == ["s9"]


def test_free_slots() -> None:
    """并发名额不能为负。"""
    assert free_slots(0, 3) == 3
    assert free_slots(2, 3) == 1
    assert free_slots(5, 3) == 0
    assert free_slots(0, 0) == 0
