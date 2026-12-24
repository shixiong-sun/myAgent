"""P6：Agents 模式独立结果验证器（纯函数单元测试）。

验证目标：
- 已知能力（下划线/点号两种写法）走复用自 Local verifier 的确定性内容校验；
- exit_code 非 0、空输出、错误内容都不能通过；
- 未知能力走通用规则（明确 exit_code=0 + 非空输出；未验证路径不算交付证据）；
- 返回结构化 VerificationOutcome(passed/status/reason/check_name)。
"""

from __future__ import annotations

import pytest

from agent.schemas.enums import TaskStatus
from agent.services.result_service import suspicious_output_reason
from agent.services.verifier import (
    VerificationOutcome,
    resolve_agent_capability,
    verify_agent_result,
    verify_plan,
)

DISK_OUTPUT = (
    "Filesystem      Size   Used  Avail Capacity  Mounted on\n"
    "/dev/disk3s1s1  234Gi  120Gi  54Gi    69%   /\n"
)
SYSTEM_INFO_OUTPUT = (
    "主机名：test-mac\n"
    "OS：Darwin 23.6.0（arm64）\n"
    "CPU：arm，8 个逻辑核心\n"
    "内存：总计 8.0 GB，可用约 3.2 GB\n"
)
GIT_STATUS_OUTPUT = "仓库根：/tmp/repo\n分支：main\n未提交改动：无\n"
FILE_READ_OUTPUT = "print('hello')\n"

KNOWN_CASES: list[tuple[str, str]] = [
    ("disk_usage", "disk.usage"),
    ("system_info", "system.info"),
    ("git_status", "git.status"),
    ("file_read", "file.read"),
]


def test_capability_alias_mapping() -> None:
    """Agents 下划线能力名必须映射到 Local 校验器的点号名。"""
    assert resolve_agent_capability("disk_usage") == "disk.usage"
    assert resolve_agent_capability("system_info") == "system.info"
    assert resolve_agent_capability("git_status") == "git.status"
    assert resolve_agent_capability("file_read") == "file.read"
    # 已经是点号名 / 未知能力保持原样
    assert resolve_agent_capability("disk.usage") == "disk.usage"
    assert resolve_agent_capability("code_analysis") == "code_analysis"
    assert resolve_agent_capability("") == ""


@pytest.mark.parametrize(
    ("capability", "output", "expected_check"),
    [
        ("disk_usage", DISK_OUTPUT, "capability.disk.usage"),
        ("disk.usage", DISK_OUTPUT, "capability.disk.usage"),
        ("system_info", SYSTEM_INFO_OUTPUT, "capability.system.info"),
        ("system.info", SYSTEM_INFO_OUTPUT, "capability.system.info"),
        ("git_status", GIT_STATUS_OUTPUT, "capability.git.status"),
        ("git.status", GIT_STATUS_OUTPUT, "capability.git.status"),
        ("file_read", FILE_READ_OUTPUT, "capability.file.read"),
        ("file.read", FILE_READ_OUTPUT, "capability.file.read"),
    ],
)
def test_known_capability_correct_output_passes(
    capability: str, output: str, expected_check: str
) -> None:
    """每种已知能力：真实格式输出 → PASS，并返回结构化检查项。"""
    outcome = verify_agent_result(capability, output, 0, [], {})
    assert isinstance(outcome, VerificationOutcome)
    assert outcome.ok is True
    assert outcome.status is TaskStatus.SUCCEEDED
    assert outcome.check_name == expected_check
    assert outcome.verdicts and outcome.verdicts[0].ok is True
    assert outcome.verdicts[0].reason == "通过"


@pytest.mark.parametrize(("capability", "dotted"), KNOWN_CASES)
def test_known_capability_empty_output_fails(capability: str, dotted: str) -> None:
    """每种已知能力：空输出且无产出文件 → FAIL（不得标 completed）。"""
    outcome = verify_agent_result(capability, "", 0, [], {})
    assert outcome.ok is False
    assert outcome.status is TaskStatus.FAILED
    assert outcome.check_name == "output.empty"
    assert outcome.verdicts[0].reason
    assert "输出为空" in outcome.verdicts[0].reason


@pytest.mark.parametrize(
    ("capability", "wrong_output", "expected_check", "reason_part"),
    [
        ("disk_usage", "命令执行完成，但没有磁盘数字", "capability.disk.usage", "百分比"),
        ("system_info", "OK", "capability.system.info", "过短"),
        (
            "system_info",
            "这是一段完全无关的普通文本，没有任何系统关键字段，长度为足够长。",
            "capability.system.info",
            "关键字段",
        ),
        (
            "git_status",
            "fatal: not a git repository (or any of the parent directories): .git",
            "capability.git.status",
            "分支",
        ),
        ("file_read", " \n\t ", "output.empty", "输出为空"),
    ],
)
def test_known_capability_wrong_content_fails(
    capability: str,
    wrong_output: str,
    expected_check: str,
    reason_part: str,
) -> None:
    """每种已知能力：exit 0 但内容不符合确定性断言 → FAIL。"""
    outcome = verify_agent_result(capability, wrong_output, 0, [], {})
    assert outcome.ok is False
    assert outcome.status is TaskStatus.FAILED
    assert outcome.check_name == expected_check
    assert reason_part in outcome.verdicts[0].reason


@pytest.mark.parametrize(("capability", "dotted"), KNOWN_CASES)
def test_known_capability_nonzero_exit_code_fails(
    capability: str, dotted: str
) -> None:
    """exit_code 非 0 一律失败，与输出是否好看无关。"""
    output = {
        "disk_usage": DISK_OUTPUT,
        "system_info": SYSTEM_INFO_OUTPUT,
        "git_status": GIT_STATUS_OUTPUT,
        "file_read": FILE_READ_OUTPUT,
    }[capability]
    outcome = verify_agent_result(capability, output, 2, [], {})
    assert outcome.ok is False
    assert outcome.status is TaskStatus.FAILED
    assert outcome.check_name == "exit_code"
    assert "退出码 2" in outcome.verdicts[0].reason
    assert "非 0" in outcome.verdicts[0].reason


def test_unknown_capability_uses_generic_rules() -> None:
    """未知能力只做 exit_code + 非空输出/产出文件校验，不做关键词猜测。"""
    ok = verify_agent_result("code_analysis", "分析完成：函数复杂度为 O(n)。", 0, [], {})
    assert ok.ok is True
    assert ok.status is TaskStatus.SUCCEEDED
    assert ok.check_name == "generic.output"

    # FakeAdapter 默认的短输出也应放行，避免把短而有效的交付误判成失败
    short = verify_agent_result("code_edit", "完成：s1", 0, [], {})
    assert short.ok is True

    empty = verify_agent_result("code_analysis", "", 0, [], {})
    assert empty.ok is False
    assert empty.check_name == "output.empty"

    # artifact 路径只是 Agent 声明，不能证明文件真实存在或已交付
    claimed_artifact = verify_agent_result(
        "code_edit", "", 0, ["src/nonexistent.py"], {}
    )
    assert claimed_artifact.ok is False
    assert claimed_artifact.check_name == "output.empty"

    # 即使输出文本存在，未知退出码也不能被当成成功
    unknown_exit = verify_agent_result(
        "code_analysis", "分析完成：函数复杂度为 O(n)。", None, [], {}
    )
    assert unknown_exit.ok is False
    assert unknown_exit.check_name == "exit_code.unknown"

    failed = verify_agent_result("code_analysis", "分析完成", 1, [], {})
    assert failed.ok is False
    assert failed.check_name == "exit_code"


def test_allow_empty_output_capabilities_pass_generic() -> None:
    """system.restart / shell.run 这类天然空输出能力不因空输出失败。"""
    outcome = verify_agent_result("shell.run", "", 0, [], {})
    assert outcome.ok is True
    assert outcome.check_name == "generic.output"


def test_meta_is_not_leaked_in_verification_outcome() -> None:
    """meta 中的敏感信息不能出现在 reason/summary/check_name 中。"""
    secret = "AGENT_META_SECRET_7f3a"
    outcome = verify_agent_result(
        "disk_usage",
        f"输出里没有百分比但有敏感占位 {secret}",
        0,
        [],
        {"token": secret},
    )
    assert outcome.ok is False
    text = " ".join(
        [outcome.summary, outcome.check_name]
        + [f"{v.capability} {v.reason}" for v in outcome.verdicts]
    )
    assert secret not in text


def test_local_verify_plan_behavior_unchanged() -> None:
    """Local 模式 verify_plan 原有行为保持不变。"""
    plan = [
        {
            "seq": 1,
            "capability": "disk.usage",
            "status": "done",
            "exit_code": 0,
            "output": DISK_OUTPUT,
        },
        {
            "seq": 2,
            "capability": "system.info",
            "status": "done",
            "exit_code": 0,
            "output": SYSTEM_INFO_OUTPUT,
        },
    ]
    outcome = verify_plan(plan)
    assert outcome.ok is True
    assert outcome.status is TaskStatus.SUCCEEDED
    assert outcome.summary == "全部 2 步验证通过"
    # check_name 默认空字符串，不影响旧调用方
    assert outcome.check_name == ""


def test_suspicious_heuristic_remains_additional_signal() -> None:
    """关键词启发式仍保留为附加风险信号，但不再单独决定真实能力校验。"""
    # disk_usage 能力输出合法磁盘信息：独立验证通过
    outcome = verify_agent_result("disk_usage", DISK_OUTPUT, 0, [], {})
    assert outcome.ok is True
    # 但目标与磁盘无关时，suspicious_output_reason 仍能标出可疑（旧保护不丢）
    reason = suspicious_output_reason(
        DISK_OUTPUT, "帮我审查 a.py 的算法复杂度", "disk_usage", False, 0
    )
    assert reason is not None and "磁盘" in reason
