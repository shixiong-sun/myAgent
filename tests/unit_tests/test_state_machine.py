"""状态机单元测试：迁移规则是安全底线，必须钉死。"""

from __future__ import annotations

import pytest

from agent.schemas.enums import StateTransitionError, TaskStatus, ensure_transition


def test_full_happy_path() -> None:
    """正常流程：创建 → 规划 → 待审批 → 批准 → 执行 → 验证 → 成功。"""
    path = [
        TaskStatus.PENDING,
        TaskStatus.PLANNING,
        TaskStatus.AWAITING_APPROVAL,
        TaskStatus.APPROVED,
        TaskStatus.RUNNING,
        TaskStatus.VERIFYING,
        TaskStatus.SUCCEEDED,
    ]
    for old, new in zip(path, path[1:]):
        ensure_transition(old, new)


def test_planning_can_be_auto_approved() -> None:
    """新任务规划完成后可以直接自动批准，不暴露人工审批等待态。"""
    ensure_transition(TaskStatus.PLANNING, TaskStatus.APPROVED)


def test_reject_path() -> None:
    """拒绝：待审批 → 已拒绝。"""
    ensure_transition(TaskStatus.AWAITING_APPROVAL, TaskStatus.REJECTED)


def test_cannot_skip_approval() -> None:
    """绝不允许从「待审批」直接跳到「执行中」——这是审批机制的核心。"""
    with pytest.raises(StateTransitionError):
        ensure_transition(TaskStatus.AWAITING_APPROVAL, TaskStatus.RUNNING)


def test_cannot_skip_planning_to_running() -> None:
    """也不能从 PENDING 直接 RUNNING。"""
    with pytest.raises(StateTransitionError):
        ensure_transition(TaskStatus.PENDING, TaskStatus.RUNNING)


def test_terminal_states_are_frozen() -> None:
    """终态不能再迁移。"""
    for terminal in (
        TaskStatus.SUCCEEDED,
        TaskStatus.FAILED,
        TaskStatus.REJECTED,
        TaskStatus.CANCELLED,
        TaskStatus.PARTIAL,
    ):
        with pytest.raises(StateTransitionError):
            ensure_transition(terminal, TaskStatus.RUNNING)


def test_string_input_is_accepted() -> None:
    """从数据库读出来的是字符串，也必须能校验。"""
    ensure_transition("approved", "running")
    with pytest.raises(StateTransitionError):
        ensure_transition("approved", "verifying")


def test_unknown_status_raises() -> None:
    """不存在的状态直接报错，而不是默默通过。"""
    with pytest.raises(ValueError):
        ensure_transition("approved", "nonsense")

def test_interrupted_agent_tasks_can_reenter_dispatch_queue() -> None:
    """恢复器确认旧执行已失联后，running/aggregating 可重新入队。"""
    ensure_transition(TaskStatus.RUNNING, TaskStatus.APPROVED)
    ensure_transition(TaskStatus.AGGREGATING, TaskStatus.APPROVED)


def test_cancelling_state_requires_confirmation_before_terminal() -> None:
    """cancelling 不是终态；只有收到停止确认后才能转为 cancelled。"""
    ensure_transition(TaskStatus.RUNNING, TaskStatus.CANCELLING)
    ensure_transition(TaskStatus.CANCELLING, TaskStatus.CANCELLED)
    with pytest.raises(StateTransitionError):
        ensure_transition(TaskStatus.CANCELLING, TaskStatus.RUNNING)
