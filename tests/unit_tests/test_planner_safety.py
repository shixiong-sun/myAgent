"""规划器不能信任模型的审批字段或随机选择兜底 Agent。"""

import pytest

from agent.workflow.planner import PlanValidationError, _fallback_plan, _parse_plans


def test_model_cannot_force_task_approval() -> None:
    plans = _parse_plans(
        {
            "subtasks": [
                {
                    "id": "s1",
                    "title": "检查项目",
                    "capability": "code_analysis",
                    "requires_approval": True,
                }
            ]
        },
        max_subtasks=5,
    )
    assert plans[0].requires_approval is False


def test_fallback_does_not_choose_arbitrary_first_capability() -> None:
    with pytest.raises(PlanValidationError, match="拒绝随机选择"):
        _fallback_plan("执行任务", {"code_edit", "shell_run"})


def test_fallback_uses_explicit_safe_priority() -> None:
    plan = _fallback_plan("整理资料", {"code_edit", "research"})
    assert plan.capability == "research"
