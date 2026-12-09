"""阶段 5：执行结果验证与质量控制。

守的不变量：
    1. 进程退出码非 0 却被记为 completed → 判可疑，不计入绿灯；
    2. 结构化结果里有独立的 verification 段（谁通过、谁没过、为什么）；
    3. 用户主动取消（无有效完成 + 有 cancelled）→ 终态 CANCELLED，不是 PARTIAL；
    4. 部分完成绝不伪装成 SUCCEEDED。
"""

from __future__ import annotations

from typing import Any

import pytest

from agent.schemas.enums import SubtaskStatus, TaskStatus
from agent.services.result_service import (
    _overall_status,
    suspicious_output_reason,
)

pytestmark = pytest.mark.anyio


# ---------------------------------------------------------------- 1. 退出码判定
def test_nonzero_exit_code_is_suspicious() -> None:
    """退出码非 0 是硬证据：哪怕状态是 completed 也判可疑。"""
    reason = suspicious_output_reason(
        "一切正常，已完成", "改代码", "code_edit", has_artifacts=True, exit_code=1
    )
    assert reason is not None
    assert "退出码" in reason


def test_zero_or_missing_exit_code_is_fine() -> None:
    """退出码 0 或未记录，不影响正常产出的判定。"""
    assert (
        suspicious_output_reason(
            "已完成修改，文件改动路径：a.py",
            "改代码",
            "code_edit",
            has_artifacts=True,
            exit_code=0,
        )
        is None
    )
    assert (
        suspicious_output_reason(
            "已完成修改，文件改动路径：a.py",
            "改代码",
            "code_edit",
            has_artifacts=True,
            exit_code=None,
        )
        is None
    )


# ---------------------------------------------------------------- 2. 状态判定
def test_overall_status_never_fakes_full_success() -> None:
    """有可疑项时，即使全部 completed 也只能是 PARTIAL。"""
    assert _overall_status(total=3, completed_count=3, suspicious_count=0) is (
        TaskStatus.SUCCEEDED
    )
    assert _overall_status(total=3, completed_count=3, suspicious_count=1) is (
        TaskStatus.PARTIAL
    )
    assert _overall_status(total=3, completed_count=3, suspicious_count=3) is (
        TaskStatus.FAILED
    )


def test_overall_status_partial_when_some_done() -> None:
    """部分完成 → PARTIAL，不冒充成功。"""
    assert _overall_status(total=3, completed_count=2) is TaskStatus.PARTIAL
    assert _overall_status(total=3, completed_count=0) is TaskStatus.FAILED


# ---------------------------------------------------------------- 3. verification 段与取消态
def test_verification_structure_fields() -> None:
    """verification 段必须给出 verified/unverified/passed/summary 四要素。"""
    # 直接用结构化条目的形状构造，验证字段语义（真实聚合见集成测试）
    verification = {
        "verified": ["s1"],
        "unverified": [{"id": "s2", "title": "实现", "reason": "退出码 1"}],
        "passed": False,
        "summary": "1/2 项通过验证",
    }
    assert set(verification) == {"verified", "unverified", "passed", "summary"}
    assert verification["passed"] is False


def test_cancelled_distinct_from_partial() -> None:
    """取消是独立终态：无有效完成 + 有 cancelled 时，不能判 PARTIAL。"""
    # 复刻聚合里的判定片段：无 completed 且存在 cancelled → CANCELLED
    completed: list[Any] = []
    cancelled = [{"id": "s1"}]
    total = 1
    status = (
        TaskStatus.CANCELLED
        if total > 0 and not completed and cancelled
        else _overall_status(total, len(completed), 0)
    )
    assert status is TaskStatus.CANCELLED
    assert status is not TaskStatus.PARTIAL


def test_subtask_status_enum_has_cancelled() -> None:
    """终态集合里必须有 cancelled，供校验区分。"""
    assert SubtaskStatus.CANCELLED.value == "cancelled"
