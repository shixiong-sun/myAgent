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


def test_cancelling_state_requires_confirmation_before_terminal() -> None:
    """cancelling 不是终态；只有收到停止确认后才能转为 cancelled。"""
    ensure_transition(TaskStatus.RUNNING, TaskStatus.CANCELLING)
    ensure_transition(TaskStatus.CANCELLING, TaskStatus.CANCELLED)
    with pytest.raises(StateTransitionError):
        ensure_transition(TaskStatus.CANCELLING, TaskStatus.RUNNING)
