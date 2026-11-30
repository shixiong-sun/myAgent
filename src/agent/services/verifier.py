"""结果验证：判断「任务到底做成了没有」。

为什么必须有这一层：
    执行器返回 exit_code=0 不代表事情真的做了。比如 git.status 在非仓库目录也会
    返回 0，但输出是错误提示。所以除了退出码，还要按能力做内容校验。
    没有通过验证的任务，一律不许标成功。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable

from agent.core.logging import get_logger
from agent.schemas.enums import TaskStatus

logger = get_logger(__name__)

# 输出几乎必然为空的能力（为空不算失败）
_ALLOW_EMPTY_OUTPUT = {"system.restart", "shell.run"}


def _check_system_info(step: dict[str, Any]) -> str | None:
    """系统信息至少要有几行机器可读内容。"""
    output = (step.get("output") or "").lower()
    if len(output) < 20:
        return "系统信息输出过短，可能采集失败"
    if not any(key in output for key in ("cpu", "内存", "os", "darwin", "macos", "磁盘")):
        return "系统信息里没有识别到关键字段（CPU/内存/OS）"
    return None


def _check_disk_usage(step: dict[str, Any]) -> str | None:
    """磁盘信息必须出现用量数字。"""
    output = step.get("output") or ""
    if not re.search(r"\d+%", output):
        return "磁盘输出里没有找到使用率百分比"
    return None


def _check_git_status(step: dict[str, Any]) -> str | None:
    """Git 信息必须能读到分支名，否则说明路径不对。"""
    output = step.get("output") or ""
    if "分支" not in output and "branch" not in output.lower():
        return "没有读到 git 分支信息，路径可能不是仓库"
    return None


def _check_file_read(step: dict[str, Any]) -> str | None:
    """读文件不能是空内容。"""
    if not (step.get("output") or "").strip():
        return "文件内容为空"
    return None


# 能力 → 附加校验函数。没列出的能力只做通用校验。
_EXTRA_CHECKS: dict[str, Callable[[dict[str, Any]], str | None]] = {
    "system.info": _check_system_info,
    "disk.usage": _check_disk_usage,
    "git.status": _check_git_status,
    "file.read": _check_file_read,
}


@dataclass
class StepVerdict:
    """单步的验证结论。"""

    seq: int
    capability: str
    ok: bool
    reason: str = ""


@dataclass
class VerificationOutcome:
    """整体验证结论。"""

    ok: bool
    status: TaskStatus
    summary: str
    verdicts: list[StepVerdict] = field(default_factory=list)

    def to_text(self) -> str:
        """给汇报提示词用的文本。"""
        lines = [f"整体：{self.summary}"]
        for verdict in self.verdicts:
            flag = "通过" if verdict.ok else "未通过"
            lines.append(f"第{verdict.seq}步 {verdict.capability}：{flag} {verdict.reason}".strip())
        return "\n".join(lines)


def verify_step(step: dict[str, Any]) -> StepVerdict:
    """验证单步。

    Args:
        step: 形如 {"seq":1,"capability":"disk.usage","status":"done","exit_code":0,"output":"..."}
    """
    seq = int(step.get("seq", 0))
    capability = str(step.get("capability", ""))

    if step.get("status") != "done":
        return StepVerdict(seq, capability, False, f"状态为 {step.get('status')}")

    exit_code = step.get("exit_code")
    if exit_code not in (0, None):
        return StepVerdict(seq, capability, False, f"退出码 {exit_code}")

    output = (step.get("output") or "").strip()
    if not output and capability not in _ALLOW_EMPTY_OUTPUT:
        return StepVerdict(seq, capability, False, "输出为空，无法证明执行成功")

    extra = _EXTRA_CHECKS.get(capability)
    if extra is not None:
        reason = extra(step)
        if reason:
            return StepVerdict(seq, capability, False, reason)

    return StepVerdict(seq, capability, True, "通过")


def verify_plan(steps: list[dict[str, Any]]) -> VerificationOutcome:
    """验证整个方案的所有步骤，给出最终状态。"""
    verdicts = [verify_step(step) for step in steps]
    ok_count = sum(1 for verdict in verdicts if verdict.ok)
    total = len(verdicts)

    if total == 0:
        return VerificationOutcome(False, TaskStatus.FAILED, "没有执行任何步骤", verdicts)
    if ok_count == total:
        status, summary, ok = TaskStatus.SUCCEEDED, f"全部 {total} 步验证通过", True
    elif ok_count > 0:
        status, summary, ok = TaskStatus.PARTIAL, f"{ok_count}/{total} 步验证通过", False
    else:
        status, summary, ok = TaskStatus.FAILED, f"0/{total} 步验证通过", False

    logger.info("验证结论：%s", summary)
    return VerificationOutcome(ok, status, summary, verdicts)
