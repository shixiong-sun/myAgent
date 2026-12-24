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

# Agents 模式登记的能力名来自 agent/agents/capability.py（下划线形式），
# 而执行器/本地校验器使用点号形式（见 agents/adapters/executor_capability.py）。
# 只列出有确定性内容校验的能力别名；未列出的能力走通用规则，不猜语义。
_CAPABILITY_ALIASES: dict[str, str] = {
    "disk_usage": "disk.usage",
    "system_info": "system.info",
    "git_status": "git.status",
    "file_read": "file.read",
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
    # 触发本次结论的主检查项（供结构化结果/报告展示，不依赖 Agent 自述）。
    check_name: str = ""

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


def resolve_agent_capability(capability: str) -> str:
    """把 Agents 模式能力名归一为校验器使用的点号能力名。

    未知/自定义能力保持原样（后续走通用校验，不做猜测性映射）。
    """
    name = (capability or "").strip()
    return _CAPABILITY_ALIASES.get(name, name)


def verify_agent_result(
    capability: str,
    output: str | None,
    exit_code: int | None,
    artifacts: list[str] | None,
    meta: dict[str, Any] | None,
) -> VerificationOutcome:
    """独立验证 Agents 模式的单条执行结果（不信任 Agent 自述的 status）。

    设计借鉴（只借鉴设计，不复制第三方代码）：
    - OpenHands Critic / Verification Stack：执行与验证分离、结构化验证结论；
    - SWE-bench Evaluation Harness：以可复核的确定性断言判定成功，而非只看进程退出码；
    - 本项目 Local 模式 verifier：复用 ``_EXTRA_CHECKS`` 能力级内容校验。

    验证顺序：
    1. ``exit_code`` 必须明确为 0；None 表示未知，不能当成成功。
    2. 输出为空时失败（仅保留明确允许空输出的能力）；路径字符串不是文件交付证明。
    3. 已知能力执行确定性内容校验（点号/下划线能力名均可）。
    4. 未知能力只做通用校验：明确的零退出码 + 非空输出。

    ``artifacts`` 目前只是适配器声明的路径，不包含执行端校验结果，
    因此只能作为诊断信息，不能证明文件存在或已交付。

    注意：本函数**不读取也不修改** AgentRun/Subtask 的状态；``meta`` 只透传给
    校验函数，不会被写入日志或错误文案。返回的 ``VerificationOutcome`` 通过
    ``check_name`` 给出主检查项名称，供结构化结果与报告使用。
    """
    raw_capability = (capability or "").strip()
    mapped = resolve_agent_capability(raw_capability)
    # 当前协议里的 artifacts 只是 Agent/Host 声明的路径字符串。
    # 云端无法验证远端 Mac 文件系统；在引入可信执行端文件证据前，不把它计为交付。
    del artifacts
    text = (output or "").strip() if isinstance(output, str) else ""
    meta_dict: dict[str, Any] = meta if isinstance(meta, dict) else {}

    def _outcome(
        ok: bool, reason: str, check_name: str, summary: str | None = None
    ) -> VerificationOutcome:
        verdict = StepVerdict(
            seq=1,
            capability=mapped or raw_capability or "unknown",
            ok=ok,
            reason=reason,
        )
        return VerificationOutcome(
            ok=ok,
            status=TaskStatus.SUCCEEDED if ok else TaskStatus.FAILED,
            summary=summary or reason,
            verdicts=[verdict],
            check_name=check_name,
        )

    if exit_code is None:
        return _outcome(
            False,
            "未提供进程退出码，无法确认执行成功",
            "exit_code.unknown",
            "结果验证失败：进程退出码未知",
        )
    if exit_code != 0:
        return _outcome(
            False,
            f"进程退出码 {exit_code}（非 0）",
            "exit_code",
            "结果验证失败：进程退出码非 0",
        )

    allow_empty = mapped in _ALLOW_EMPTY_OUTPUT or raw_capability in _ALLOW_EMPTY_OUTPUT
    if not text and not allow_empty:
        return _outcome(
            False,
            "输出为空，且没有可信的文件交付证据，无法证明执行成功",
            "output.empty",
            "结果验证失败：输出为空",
        )

    extra = _EXTRA_CHECKS.get(mapped)
    check_payload: dict[str, Any] = {
        "seq": 1,
        "capability": mapped,
        "status": "done",
        "exit_code": exit_code,
        "output": text,
        "artifacts": [],
        "meta": meta_dict,
    }
    if extra is not None:
        reason = extra(check_payload)
        if reason:
            return _outcome(False, reason, f"capability.{mapped}", "结果验证失败")
        return _outcome(True, "通过", f"capability.{mapped}", "结果验证通过")

    # 未知能力：只做确定性通用规则（不靠关键词匹配下结论）。
    return _outcome(True, "通过", "generic.output", "结果验证通过")
