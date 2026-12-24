"""结果汇总服务：把子任务与运行记录整理成结构化结论 + 中文 Markdown 报告。

顺序刻意是「先代码、后模型」：
    1. 代码侧算不会说谎的东西：完成/失败/超时/取消清单、耗时、改动文件并集、
       每个 Agent 用了多少次、重试次数、完备性；
    2. 再把这份结论交给模型写成中文报告；模型挂了就用代码拼的 Markdown 兜底。

落库字段：
    tasks.aggregate      结构化 JSON（手机端/CLI/后续接口都读它）
    tasks.result_summary 中文 Markdown 报告
    tasks.report         与 result_summary 一致，保持旧接口/通知口径可用
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select

from agent.core.logging import get_logger
from agent.core.utils import (
    elapsed_seconds,
    format_duration,
    truncate,
    utcnow,
)
from agent.db.models import AgentRun, Subtask, Task
from agent.db.session import get_session_factory
from agent.schemas.enums import SubtaskStatus, TaskStatus
from agent.services.task_service import TaskService
from agent.services.verifier import verify_agent_result
from agent.workflow.aggregator import (
    attach_suggestions,
    generate_markdown,
)

logger = get_logger(__name__)

# 结构化结论里每个子任务结果保留的长度（模型提示词要求截断到 2000）
_STRUCTURED_RESULT_LIMIT = 2000
# 持久化的错误文本上限
_STRUCTURED_ERROR_LIMIT = 1000

_COMPLETED = SubtaskStatus.COMPLETED.value
_FAILED = SubtaskStatus.FAILED.value
_TIMEOUT = SubtaskStatus.TIMEOUT.value
_CANCELLED = SubtaskStatus.CANCELLED.value
_BLOCKED = SubtaskStatus.BLOCKED.value
# 还没到终态的子任务（理论上调度结束时不该有，但汇总要如实报告「没完成」）
_INCOMPLETE = {
    SubtaskStatus.PENDING.value,
    SubtaskStatus.READY.value,
    SubtaskStatus.ASSIGNED.value,
    SubtaskStatus.RUNNING.value,
}

# ---------------------------------------------------------------- 产出可信度
# 为什么要有这一层：
#   子任务状态只反映「进程正常退出」，不反映「真的交付了」。真链路两次都出现过
#   exit_code=0、Task=succeeded，但产出是「请修复命令沙箱」或三份 df -h 表格。
#   架构约束「模型永远不能改任务状态」——所以判定必须是代码侧可单测的纯函数。
# 保守原则：只抓高置信信号，不做模糊语义相关性判断（那是 R3-T2 规划层的事）。
# 宁可漏判一个可疑产出，也不要把一个正常审查报告误判成失败。
_SUSPICIOUS_MAX_CHARS = 600  # 自述做不到通常很短；可用 monkeypatch 注入边界
_MIN_DELIVERABLE_CHARS = 40  # 元信息占位判定的长度上限
# 产出只有这些「路径声明/无改动」套话时，等于什么都没交付。
# 不用纯字数判定——「实现完成」这类短产出也可能是有效交付。
_META_ONLY_OUTPUTS: tuple[str, ...] = (
    "文件改动路径：无", "文件改动路径:无",
    "改动路径：无", "改动路径:无",
    "文件修改路径：无", "文件修改路径:无",
    "无文件改动", "无改动", "没有文件改动", "没有改动",
)
# 「这次没做到」的强搭配。必须是完整短语，不能只匹配「请修复」这种单词——
# 正常的代码审查报告也会写「请修复以下问题」。
_UNDELIVERED_CONFESSIONS: tuple[str, ...] = (
    "请修复命令沙箱",
    "未能读到",
    "未能读取",
    "没能读到",
    "无法读到",
    "无法读取",
    "无法访问",
    "unable to read",
    "cannot read",
    "failed to read",
)
# 可识别带修饰词的失败陈述。只在短输出且没有产物时使用，避免把正常审查建议误判。
_UNDELIVERED_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:无法|未能|没能|不能).{0,12}(?:读取|读到|访问|打开|获取)"),
    re.compile(r"(?:本次|此次|当前)?\s*(?:未|没有|没).{0,12}(?:产生|生成|创建|提交|写入).{0,12}(?:文件|改动|产物|测试|报告)"),
    re.compile(r"(?:未|没有|没能|无法).{0,12}(?:执行|运行|生成|创建|读取).{0,12}(?:测试|文件|报告|上游|产物)"),
    re.compile(r"(?:unable|cannot|could not|failed to).{0,16}(?:read|access|open)"),
    re.compile(r"(?:no|not).{0,12}(?:files? changed|file changes|artifacts? produced|test files?)"),
    re.compile(
        r"(?:operation not permitted|permission denied|权限不足|无权)"
        r".{0,40}(?:读取|读到|访问|写入|修改|创建|文件|测试|报告)?"
    ),
    re.compile(r"sandbox[_ -]?apply.{0,80}(?:operation not permitted|permission denied|权限不足|不允许)"),
)
# df -h 的表头指纹：正常的代码审查/文档产出不会包含这三项
_DF_HEADER_KEYS: tuple[str, ...] = ("filesystem", "used", "avail")
# 目标里出现这些词时，df 表格才是合理产出
_DISK_GOAL_HINTS: tuple[str, ...] = ("磁盘", "空间", "容量", "disk", "df -h", "filesystem")
# 磁盘类能力：**只在拿不到目标文本时**作为弱证据，不能反过来给 df 表格背书。
# 曾经的写法是「能力属于磁盘类就放行」，结果「用户要审代码、规划器派成 disk_usage」
# 这个真实事故形态反而逃过判定——能力标签不能证明结果对了。
_DISK_CAPABILITIES: frozenset[str] = frozenset({"disk_usage", "system_info"})


def blocking_delivery_failure_reason(
    output: str | None,
    has_artifacts: bool,
    exit_code: int | None = None,
) -> str | None:
    """只返回必须阻断下游的硬失败；一般可疑产出留给汇总层降级。

    「没有改动文件/要求修复沙箱」可能是只读分析任务的正常结果，
    不能仅凭它把子任务改成 failed；但明确无法读取输入、空产出或非零退出码
    属于高置信失败，应阻断依赖阶段。
    """
    if exit_code not in (None, 0):
        return f"进程退出码 {exit_code}（非 0）"
    text = re.sub(r"\s+", " ", (output or "").strip().lower())
    if not text and not has_artifacts:
        return "产出为空，且没有任何改动文件"
    if not has_artifacts and len(text) <= _SUSPICIOUS_MAX_CHARS:
        unreadable = re.search(
            r"(?:无法|未能|没能|不能).{0,20}(?:读取|读到|访问|打开|获取)",
            text,
        )
        if unreadable:
            return "Agent 明确表示无法读取或访问所需输入"
    return None


def suspicious_output_reason(
    output: str | None,
    goal: str,
    capability: str,
    has_artifacts: bool,
    exit_code: int | None = None,
) -> str | None:
    """返回产出可疑的中文原因；可信则返回 None。

    五类确定性信号（不调用模型）：
      0. 进程退出码非 0 —— 状态机却标成 completed 时，退出码是硬证据；
      1. 空产出且无改动文件 —— 什么都没交付；
      2. 磁盘命令原始输出，但目标不是查磁盘 —— 产出与目标错配；
      3. 短产出 + 「自述做不到」搭配 + 无改动文件 —— Agent 明确说没完成；
      4. 极短产出且只有「文件改动路径：无」这类元信息 + 无改动文件 —— 没给出实质结论。

    第 2 类以**用户目标**为唯一判据：目标里没有磁盘语义，就算能力标签是
    disk_usage 也照样判可疑（那正是「规划器派错能力」的事故形态，能力标签不能
    自证清白）。capability 只在目标文本为空、没有任何判据可用时兜底放行。
    """
    # 退出码是硬证据：进程非 0 退出却被标成 completed，说明状态判定出了问题。
    # 放在最前面，因为它不依赖任何文本/能力判断，最不容易误伤。
    if exit_code not in (None, 0):
        return f"进程退出码 {exit_code}（非 0），却记为已完成"

    text = (output or "").strip()
    if not text:
        return "产出为空，且没有任何改动文件" if not has_artifacts else None

    lowered = text.lower()
    goal_lowered = (goal or "").lower()
    goal_wants_disk = any(hint in goal_lowered for hint in _DISK_GOAL_HINTS)
    if all(key in lowered for key in _DF_HEADER_KEYS) and not goal_wants_disk:
        # 有目标文本就以目标为判据：目标不要说磁盘，df 表格就是错配产出，
        # 不看 capability——否则「派错成 disk_usage」的真实事故又会被放过。
        # 目标为空（无判据）时才退回能力标签，避免无证据判可疑。
        if goal_lowered.strip() or capability not in _DISK_CAPABILITIES:
            return "产出是磁盘命令原始输出，与任务目标无关"

    if len(text) <= _SUSPICIOUS_MAX_CHARS and not has_artifacts:
        # 折叠空白后匹配，避免 Agent 在关键词中插入修饰词或换行绕过检测。
        normalized = re.sub(r"\s+", " ", lowered)
        hits = [phrase for phrase in _UNDELIVERED_CONFESSIONS if phrase in normalized]
        pattern_hits = [
            pattern.pattern
            for pattern in _UNDELIVERED_PATTERNS
            if pattern.search(normalized)
        ]
        if hits or pattern_hits:
            matched = hits[:2] + pattern_hits[:2]
            return f"产出自述无法完成本次任务（命中：{'；'.join(matched)}）"
    if not has_artifacts and len(text) <= _MIN_DELIVERABLE_CHARS:
        if any(phrase in text for phrase in _META_ONLY_OUTPUTS):
            return "产出只有「改动路径：无」这类元信息，没有给出实质结论"
    return None


@dataclass
class AggregateResult:
    """一次汇总的返回值：状态、Markdown 报告、结构化结论。"""

    status: TaskStatus
    markdown: str
    structured: dict[str, Any]


def _last_exit_code(runs: list[AgentRun]) -> int | None:
    """取最后一次运行的退出码（没有 runs 或未记录时返回 None）。"""
    if not runs:
        return None
    return runs[-1].exit_code


def _artifacts_of_run(run: AgentRun) -> list[str]:
    """取一次运行产出的文件路径（兼容 meta.artifacts 与 meta.result.artifacts）。"""
    meta = run.meta or {}
    raw = meta.get("artifacts")
    if not isinstance(raw, list):
        nested = meta.get("result")
        raw = nested.get("artifacts") if isinstance(nested, dict) else []
    if not isinstance(raw, list):
        return []
    result: list[str] = []
    for item in raw:
        path = str(item).strip()
        if path and path not in result:
            result.append(path)
    return result


def _runs_duration(runs: list[AgentRun]) -> float:
    """一次子任务所有尝试累计耗时（子任务没记录 started_at 时的兜底）。"""
    total = 0.0
    for run in runs:
        seconds = elapsed_seconds(run.started_at, run.finished_at)
        if seconds is not None:
            total += seconds
    return total


def _verification_of_subtask(
    subtask: Subtask,
    raw_output: str,
    artifacts: list[str],
    exit_code: int | None,
    meta: dict[str, Any],
) -> dict[str, Any]:
    """生成单个子任务的结构化验证结论：{passed, reason, check_name}。

    与调度器收口时使用同一个 ``verify_agent_result``，保证「API 里说通过」
    与「调度器是否放行」口径一致；未完成状态明确记为 execution_status。
    """
    if subtask.status == _COMPLETED:
        outcome = verify_agent_result(
            subtask.capability or "", raw_output, exit_code, artifacts, meta
        )
        verdict = outcome.verdicts[0] if outcome.verdicts else None
        reason = (
            verdict.reason
            if verdict is not None and verdict.reason
            else outcome.summary
        )
        return {
            "passed": bool(outcome.ok),
            "reason": reason if not outcome.ok else "通过",
            "check_name": outcome.check_name or "unknown",
        }
    if subtask.status == _FAILED:
        outcome = verify_agent_result(
            subtask.capability or "", raw_output, exit_code, artifacts, meta
        )
        if not outcome.ok:
            verdict = outcome.verdicts[0] if outcome.verdicts else None
            reason = (
                verdict.reason
                if verdict is not None and verdict.reason
                else outcome.summary
            )
            return {
                "passed": False,
                "reason": reason,
                "check_name": outcome.check_name or "unknown",
            }
        return {
            "passed": False,
            "reason": truncate(subtask.error or "子任务失败", 200),
            "check_name": "execution_status",
        }
    return {
        "passed": False,
        "reason": f"子任务状态为 {subtask.status}",
        "check_name": "execution_status",
    }


def _subtask_item(subtask: Subtask, runs: list[AgentRun]) -> dict[str, Any]:
    """把子任务 + 它的运行记录压成结构化条目。"""
    duration = elapsed_seconds(subtask.started_at, subtask.finished_at)
    if duration is None and runs:
        duration = _runs_duration(runs)

    artifacts: list[str] = []
    for run in runs:
        for path in _artifacts_of_run(run):
            if path not in artifacts:
                artifacts.append(path)

    last_meta = runs[-1].meta if runs and isinstance(runs[-1].meta, dict) else {}
    verification = _verification_of_subtask(
        subtask,
        subtask.result or "",
        artifacts,
        _last_exit_code(runs),
        last_meta,
    )

    return {
        "id": subtask.id,
        "seq": subtask.seq,
        "title": subtask.title,
        "capability": subtask.capability,
        "status": subtask.status,
        "agent_id": subtask.assigned_agent_id,
        "dependencies": list(subtask.dependencies or []),
        "started_at": subtask.started_at.isoformat() if subtask.started_at else None,
        "finished_at": subtask.finished_at.isoformat() if subtask.finished_at else None,
        "duration_seconds": round(duration, 3) if duration is not None else None,
        "duration": format_duration(duration),
        "summary": truncate(subtask.result or "", _STRUCTURED_RESULT_LIMIT),
        "error": truncate(subtask.error or "", _STRUCTURED_ERROR_LIMIT),
        "artifacts": artifacts,
        # 最后一次运行的退出码：验证层用它判断「进程真的成功了吗」
        "exit_code": _last_exit_code(runs),
        # P6：独立结果验证结论（passed / reason / check_name）
        "verification": verification,
        "runs": [
            {
                "id": run.id,
                "agent_id": run.agent_id,
                "attempt": run.attempt,
                "status": run.status,
                "exit_code": run.exit_code,
                "duration_seconds": round(
                    elapsed_seconds(run.started_at, run.finished_at) or 0.0, 3
                ),
                "duration": format_duration(
                    elapsed_seconds(run.started_at, run.finished_at)
                ),
            }
            for run in runs
        ],
    }


def _agent_stats(runs: list[AgentRun]) -> list[dict[str, Any]]:
    """统计每个 Agent 被用了多少次、成功/失败几次、重试几次、累计耗时。"""
    stats: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "agent_id": "",
            "runs": 0,
            "completed": 0,
            "failed": 0,
            "timeout": 0,
            "cancelled": 0,
            "retries": 0,
            "duration_seconds": 0.0,
        }
    )
    for run in runs:
        entry = stats[run.agent_id]
        entry["agent_id"] = run.agent_id
        entry["runs"] += 1
        if run.attempt > 1:
            entry["retries"] += 1
        if run.status in entry:
            entry[run.status] += 1
        seconds = elapsed_seconds(run.started_at, run.finished_at)
        if seconds is not None:
            entry["duration_seconds"] += seconds

    result: list[dict[str, Any]] = []
    for agent_id in sorted(stats):
        entry = stats[agent_id]
        entry["duration_seconds"] = round(float(entry["duration_seconds"]), 3)
        entry["duration"] = format_duration(float(entry["duration_seconds"]))
        result.append(entry)
    return result


def _overall_status(
    total: int, completed_count: int, suspicious_count: int = 0
) -> TaskStatus:
    """完备性判定：全完成且产出可信才成功；有产出可疑/失败项 PARTIAL；否则 FAILED。

    suspicious_count 是从 completed 里剔出的「进程成功但没交付」的项——它们
    仍算 completed（状态机不动），但不计入「有效完成」，所以全绿也会降级。
    """
    effective = completed_count - suspicious_count
    if total > 0 and effective == total:
        return TaskStatus.SUCCEEDED
    if effective > 0:
        return TaskStatus.PARTIAL
    return TaskStatus.FAILED


def _build_structured(
    task: Task,
    subtasks: list[Subtask],
    runs: list[AgentRun],
) -> dict[str, Any]:
    """汇总代码侧可以确定的事实（不调用模型）。"""
    runs_by_subtask: dict[str, list[AgentRun]] = defaultdict(list)
    for run in runs:
        runs_by_subtask[run.subtask_id].append(run)
    for rows in runs_by_subtask.values():
        rows.sort(key=lambda row: row.attempt)

    timeline = [
        _subtask_item(subtask, runs_by_subtask.get(subtask.id, []))
        for subtask in subtasks
    ]
    completed = [item for item in timeline if item["status"] == _COMPLETED]
    failed = [item for item in timeline if item["status"] == _FAILED]
    timeout = [item for item in timeline if item["status"] == _TIMEOUT]
    cancelled = [item for item in timeline if item["status"] == _CANCELLED]
    blocked = [item for item in timeline if item["status"] == _BLOCKED]
    incomplete = [item for item in timeline if item["status"] in _INCOMPLETE]

    # 产出可信度：只对「状态已完成」的子任务校验——没跑成的自有失败状态管，
    # 这里专治「exit_code=0 但产出没交付」的假成功。
    goal = task.user_input or ""
    suspicious: list[dict[str, Any]] = []
    for item in completed:
        reason = suspicious_output_reason(
            item.get("summary"),
            goal,
            str(item.get("capability") or ""),
            bool(item.get("artifacts")),
            item.get("exit_code"),
        )
        if reason:
            item["suspicious_reason"] = reason
            suspicious.append(item)

    files: list[str] = []
    for item in timeline:
        for path in item["artifacts"]:
            if path not in files:
                files.append(path)

    total = len(timeline)
    # 独立验证失败也算「未有效交付」：completed 但 verify_agent_result 未通过的项
    # 不得进入 verified 列表，也不得把整体状态顶成 SUCCEEDED。
    verification_failed = [
        item
        for item in completed
        if not (item.get("verification") or {}).get("passed", True)
    ]
    invalid_completed_ids = {item["id"] for item in suspicious} | {
        item["id"] for item in verification_failed
    }
    # 用户主动取消是独立终态：不能让「部分完成」把它盖成 PARTIAL。
    # 只要没有任何有效完成、且存在 cancelled 子任务，就判定 CANCELLED。
    if total > 0 and not completed and cancelled:
        status = TaskStatus.CANCELLED
    else:
        status = _overall_status(total, len(completed), len(invalid_completed_ids))
    # 独立验证段：逐项给出「是否通过验证」与原因，供 Web/APP 展示，
    # 不用打开子任务详情才知道哪一项没交付。
    verification = {
        "verified": [
            item["id"]
            for item in completed
            if not item.get("suspicious_reason")
            and (item.get("verification") or {}).get("passed", True)
        ],
        "unverified": [
            {
                "id": item["id"],
                "title": item.get("title"),
                "reason": (
                    item.get("suspicious_reason")
                    or (
                        (item.get("verification") or {}).get("reason")
                        if item["status"] == _COMPLETED
                        and not (item.get("verification") or {}).get("passed", True)
                        else None
                    )
                    or item.get("error")
                    or "未完成"
                ),
                "check_name": (item.get("verification") or {}).get(
                    "check_name", "unknown"
                ),
            }
            for item in timeline
            if item["status"] != _COMPLETED
            or item.get("suspicious_reason")
            or not (item.get("verification") or {}).get("passed", True)
        ],
        "passed": status is TaskStatus.SUCCEEDED,
        "summary": (
            f"{len(completed) - len(invalid_completed_ids)}/{total} 项通过验证"
            if total
            else "没有可验证的子任务"
        ),
    }
    total_duration = elapsed_seconds(task.started_at, task.finished_at or utcnow())

    structured: dict[str, Any] = {
        "mode": "agents",
        "goal": task.user_input,
        "status": status.value,
        "total": total,
        "completed_count": len(completed),
        # 与 B3 占位版保持同义：非 completed 的都算「没成功」
        "failed_count": total - len(completed),
        "timeout_count": len(timeout),
        "cancelled_count": len(cancelled),
        "blocked_count": len(blocked),
        "incomplete_count": len(incomplete),
        "all_completed": total > 0 and len(completed) == total,
        # 产出可疑：状态机上是 completed，但没有有效交付，不许计进绿灯
        "suspicious_count": len(suspicious),
        "suspicious": suspicious,
        # 独立验证结论（阶段 5）：谁通过、谁没过、为什么
        "verification": verification,
        "retry_count": sum(1 for run in runs if run.attempt > 1),
        "files": files,
        "agents": _agent_stats(runs),
        "timeline": timeline,
        "completed": completed,
        "failed": failed,
        "timeout": timeout,
        "cancelled": cancelled,
        "blocked": blocked,
        "incomplete": incomplete,
        "total_duration_seconds": round(total_duration, 3)
        if total_duration is not None
        else None,
        "total_duration": format_duration(total_duration),
    }
    return attach_suggestions(structured)


def _ensure_suspicious_flagged(markdown: str, structured: dict[str, Any]) -> str:
    """模型报告若漏标产出可疑，代码侧强制补红，不依赖模型听话。

    已有「⚠️ 产出可疑」标记就不动（尊重模型的完整报告）；否则在总体结论段
    后面插入醒目标注，保证 CLI/手机端看到的报告一定提示假成功。
    """
    suspicious = structured.get("suspicious") or []
    if not suspicious or "产出可疑" in markdown:
        return markdown
    warning = (
        f"\n\n**⚠️ 产出可疑（{len(suspicious)} 项）**：以下子任务虽正常退出，"
        "但产出没有有效交付，请勿直接采信：\n"
        + "\n".join(
            f"- 「{item.get('title') or item.get('id')}」：{item.get('suspicious_reason')}"
            for item in suspicious
        )
    )
    marker = "## 总体结论"
    if marker in markdown:
        # 插在总体结论标题之后、其余段落之前
        head, tail = markdown.split(marker, 1)
        return f"{head}{marker}{warning}\n{tail.lstrip(chr(10))}"
    return markdown.rstrip() + warning + "\n"


async def aggregate(task_id: str) -> AggregateResult:
    """汇总一个任务：算结构化结论 → 写中文报告 → 落库。

    Args:
        task_id: 要汇总的任务。

    Returns:
        AggregateResult（含建议的最终状态、Markdown、结构化数据）。

    Raises:
        ValueError: 任务不存在。
    """
    session_factory = get_session_factory()
    async with session_factory() as session:
        service = TaskService(session)
        task = await service.get_task(task_id)
        if task is None:
            raise ValueError(f"任务不存在：{task_id}")

        subtasks = await service.list_subtasks(task_id)
        runs = list(
            (
                await session.scalars(
                    select(AgentRun)
                    .where(AgentRun.task_id == task_id)
                    .order_by(AgentRun.started_at, AgentRun.attempt)
                )
            ).all()
        )

        structured = _build_structured(task, subtasks, runs)
        markdown = await generate_markdown(structured)
        markdown = _ensure_suspicious_flagged(markdown, structured)

        task.aggregate = structured
        task.result_summary = markdown
        # 旧接口 / 通知读 tasks.report：保持一致，避免两套口径
        task.report = markdown
        task.updated_at = utcnow()
        await session.commit()

    status = TaskStatus(str(structured["status"]))
    logger.info(
        "任务 %s 汇总完成：%s（%d/%d 子任务成功，%d 个改动文件）",
        task_id,
        status.value,
        int(structured["completed_count"]),
        int(structured["total"]),
        len(structured["files"]),
    )
    return AggregateResult(status=status, markdown=markdown, structured=structured)
