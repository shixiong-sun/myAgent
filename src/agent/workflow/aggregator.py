"""多 Agent 结果汇总：把代码侧结论写成中文 Markdown 报告。

分工（与 ARCHITECTURE §8 一致）：
    代码先算「不会说谎的东西」：完成/失败清单、耗时、改动文件并集、Agent 用量；
    模型只负责把结论写得好读。模型挂了就退回代码拼的 Markdown，绝不让任务卡在汇总。

为什么兜底也必须分七段：
    手机端 / CLI 都按固定标题解析报告；模型失败时格式突然变样，
    用户会以为「报告没了」。所以兜底模板严格复用同一套段落。
"""

from __future__ import annotations

import json
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage

from agent.core.logging import get_logger
from agent.core.utils import truncate
from agent.models.factory import build_llm
from agent.workflow.prompts import AGGREGATE_SYSTEM, AGGREGATE_USER

logger = get_logger(__name__)

# 报告固定段落（模型与兜底模板都必须包含）
REPORT_SECTIONS: tuple[str, ...] = (
    "## 总体结论",
    "## 执行时间线",
    "## 各 Agent 结果要点",
    "## 改动文件",
    "## 结果验证",
    "## 未解决与失败项",
    "## 建议下一步",
)

# 状态值 → 中文（报告与 API 共用一份口径）
STATUS_LABELS: dict[str, str] = {
    "pending": "待执行",
    "ready": "就绪",
    "assigned": "已分配",
    "running": "执行中",
    "completed": "成功",
    "failed": "失败",
    "timeout": "超时",
    "cancelled": "已取消",
    "blocked": "被阻塞",
    "succeeded": "成功",
    "partial": "部分成功",
    "aggregating": "汇总中",
}

# 喂给模型时每个子任务结果的最大长度
RESULT_PROMPT_LIMIT = 2000
# 兜底 Markdown 里每个结果要点保留的长度
FALLBACK_RESULT_LIMIT = 300


def _reply_text(response: Any) -> str:
    """把模型回复统一成字符串（兼容内容块 list 形式）。"""
    content = getattr(response, "content", response)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and "text" in item:
                parts.append(str(item["text"]))
            else:
                parts.append(str(item))
        return "".join(parts)
    return str(content)


def status_label(status: str) -> str:
    """把状态值转成中文；未知值原样返回，方便排查新状态。"""
    return STATUS_LABELS.get(status, status)


def _one_line(text: str | None, limit: int = FALLBACK_RESULT_LIMIT) -> str:
    """把多行结果压成一行摘要（报告表格里不能有换行）。"""
    compact = " ".join((text or "").split())
    if not compact:
        return "（无输出）"
    return truncate(compact, limit)


def _item_line(item: dict[str, Any]) -> str:
    """生成「未解决与失败项」里的一行。"""
    title = str(item.get("title") or item.get("id") or "未命名子任务")
    # 产出可疑优先显示判定原因，而不是那段看着「正常退出」的输出
    reason = item.get("suspicious_reason")
    detail = (
        str(reason).strip()
        if reason
        else str(item.get("error") or item.get("summary") or "").strip()
    )
    detail = _one_line(detail, 200) if detail else "（无错误详情）"
    label = status_label(str(item.get("status", "")))
    if reason:
        label = f"⚠️ {label}·产出可疑"
    return f"- 「{title}」（{label}）：{detail}"


def _verification_lines(structured: dict[str, Any]) -> list[str]:
    """生成独立的「结果验证」段落（P6）。

    明确区分「Agent 执行成功（exit_code=0）」与「独立结果验证通过」，
    展示验证是否通过、执行了哪些检查、失败原因与被阻止交付的项。
    """
    verification = structured.get("verification") or {}
    timeline = structured.get("timeline") or []
    checks: list[tuple[dict[str, Any], dict[str, Any]]] = [
        (item, item.get("verification") or {})
        for item in timeline
        if isinstance(item, dict)
    ]
    total_checks = len(checks)
    passed_checks = sum(1 for _, verdict in checks if verdict.get("passed"))
    check_names = sorted(
        {
            str(verdict.get("check_name"))
            for _, verdict in checks
            if verdict.get("check_name")
        }
    )
    overall = "通过" if verification.get("passed") else "未通过"
    lines: list[str] = [
        f"- 验证结论：{overall}（{passed_checks}/{total_checks} 项通过独立结果验证）",
        f"- 已执行检查：{'、'.join(f'`{name}`' for name in check_names) if check_names else '（无）'}",
        "",
        "**说明**：Agent 执行成功（exit_code=0 / 进程 completed）≠ 结果验证成功；"
        "未通过独立结果验证的产出不会被计为有效交付，并会列入未解决与失败项。",
        "",
        "检查明细：",
    ]
    if checks:
        for item, verdict in checks:
            title = str(item.get("title") or item.get("id") or "未命名子任务")
            flag = "通过" if verdict.get("passed") else "未通过"
            check_name = str(verdict.get("check_name") or "unknown")
            reason = _one_line(str(verdict.get("reason") or "（无原因）"), 200)
            lines.append(f"- 「{title}」 · 检查 `{check_name}` · {flag}：{reason}")
    else:
        lines.append("- （没有子任务）")

    lines.extend(["", "被阻止交付："])
    blocked = [
        (item, verdict) for item, verdict in checks if not verdict.get("passed")
    ]
    if blocked:
        for item, verdict in blocked:
            title = str(item.get("title") or item.get("id") or "未命名子任务")
            label = status_label(str(item.get("status") or ""))
            reason = _one_line(str(verdict.get("reason") or "（无原因）"), 200)
            lines.append(f"- 「{title}」（{label}）：{reason}")
    else:
        lines.append("- （无）")
    return lines


def fallback_markdown(structured: dict[str, Any]) -> str:
    """不依赖模型的兜底报告：严格包含七个固定段落。"""
    total = int(structured.get("total") or 0)
    completed = int(structured.get("completed_count") or 0)
    failed_count = int(structured.get("failed_count") or 0)
    overall = str(structured.get("status") or "failed")

    if total == 0:
        conclusion = "任务没有产生任何子任务，无法执行。"
    elif overall == "succeeded":
        conclusion = f"共 {total} 个子任务，全部成功。"
    elif overall == "partial":
        conclusion = (
            f"共 {total} 个子任务：成功 {completed} 个，失败 {failed_count} 个，"
            "任务部分成功。"
        )
    else:
        conclusion = f"共 {total} 个子任务，全部失败。"

    # 产出可疑：状态机上是 completed 但没交付，必须在结论里标红，
    # 否则用户看到「全部成功」就会直接采信一份空报告。
    suspicious = structured.get("suspicious") or []
    if suspicious:
        conclusion += (
            f"\n\n**⚠️ 产出可疑（{len(suspicious)} 项）**：以下子任务虽正常退出，"
            "但产出没有有效交付，任务已降级为部分成功，请勿直接采信。"
        )

    lines: list[str] = [
        "# 任务结果汇总",
        "",
        REPORT_SECTIONS[0],
        conclusion,
        "",
        REPORT_SECTIONS[1],
        "| 序号 | 子任务 | Agent | 状态 | 耗时 |",
        "| --- | --- | --- | --- | --- |",
    ]
    timeline = structured.get("timeline") or []
    for item in timeline:
        lines.append(
            f"| {item.get('seq')} | {item.get('title')} | "
            f"{item.get('agent_id') or '—'} | {status_label(str(item.get('status', '')))} | "
            f"{item.get('duration') or '—'} |"
        )
    if not timeline:
        lines.append("| — | （没有子任务） | — | — | — |")

    lines.extend(["", REPORT_SECTIONS[2]])
    if timeline:
        for item in timeline:
            lines.append(
                f"### {item.get('seq')}. {item.get('title')}"
                f"（{item.get('agent_id') or '未指派 Agent'}）"
            )
            lines.append(_one_line(item.get("summary")))
            lines.append("")
    else:
        lines.append("（没有可汇总的 Agent 结果）")

    lines.extend([REPORT_SECTIONS[3]])
    files = structured.get("files") or []
    if files:
        lines.extend(f"- `{path}`" for path in files)
    else:
        lines.append("（没有改动文件）")

    lines.extend(["", REPORT_SECTIONS[4]])
    lines.extend(_verification_lines(structured))

    lines.extend(["", REPORT_SECTIONS[5]])
    unresolved: list[dict[str, Any]] = []
    for key in ("failed", "timeout", "cancelled", "blocked", "incomplete", "suspicious"):
        unresolved.extend(structured.get(key) or [])
    if unresolved:
        lines.extend(_item_line(item) for item in unresolved)
    else:
        lines.append("（无）")

    lines.extend(["", REPORT_SECTIONS[6]])
    suggestions = structured.get("suggestions") or []
    if suggestions:
        lines.extend(f"- {text}" for text in suggestions)
    else:
        lines.append("- 无，任务已完成。")
    return "\n".join(lines).strip() + "\n"


def _suggestions(structured: dict[str, Any]) -> list[str]:
    """按结构化结论给出通用下一步建议（不给模型编造空间）。"""
    if structured.get("status") == "succeeded":
        return []
    tips: list[str] = []
    if structured.get("failed") or structured.get("blocked"):
        tips.append("查看失败/阻塞项的错误信息，修复后重新发起任务。")
    if structured.get("timeout"):
        tips.append("对超时项调大对应 Agent 的超时时间，或把子任务拆得更小。")
    if structured.get("incomplete"):
        tips.append("确认未完成子任务的依赖与审批状态后继续调度。")
    if structured.get("cancelled"):
        tips.append("被取消的子任务如需继续，请重新发起任务。")
    return tips or ["检查执行日志后重试。"]


def _results_for_prompt(structured: dict[str, Any]) -> str:
    """把各子任务结果压成提示词文本（每项最多 2000 字符）。"""
    blocks: list[str] = []
    for item in structured.get("timeline") or []:
        verdict = item.get("verification") or {}
        verification_text = ""
        if verdict:
            flag = "通过" if verdict.get("passed") else "未通过"
            verification_text = (
                f"\n独立验证：{flag}（检查 {verdict.get('check_name') or 'unknown'}，"
                f"原因 {verdict.get('reason') or '—'}）"
            )
        blocks.append(
            f"### {item.get('seq')}. {item.get('title')}"
            f"（agent={item.get('agent_id') or '未指派'}，"
            f"状态={status_label(str(item.get('status', '')))}，"
            f"耗时={item.get('duration') or '—'}）\n"
            f"{truncate(str(item.get('summary') or '（无输出）'), RESULT_PROMPT_LIMIT)}"
            f"{verification_text}"
        )
    return "\n\n".join(blocks) or "（没有子任务结果）"


async def generate_markdown(structured: dict[str, Any]) -> str:
    """让模型写中文 Markdown 报告；模型失败时退回代码兜底。

    Args:
        structured: 代码侧已经算好的结构化结论。

    Returns:
        非空的 Markdown 文本（保证包含七个固定段落由提示词约束，
        兜底模板则严格包含）。
    """
    try:
        llm = build_llm()
        response = await llm.ainvoke(
            [
                SystemMessage(content=AGGREGATE_SYSTEM),
                HumanMessage(
                    content=AGGREGATE_USER.format(
                        goal=structured.get("goal") or "（未记录）",
                        structured=json.dumps(
                            structured, ensure_ascii=False, indent=2, default=str
                        ),
                        results=_results_for_prompt(structured),
                    )
                ),
            ]
        )
        text = _reply_text(response).strip()
        if text:
            return text
        logger.warning("模型返回空汇总报告，使用代码兜底")
    except Exception as exc:  # noqa: BLE001 - 汇总失败绝不能打断任务收尾
        logger.warning("模型生成汇总报告失败，使用代码兜底：%s", exc)
    return fallback_markdown(structured)


def attach_suggestions(structured: dict[str, Any]) -> dict[str, Any]:
    """补上兜底建议（模型报告也会参考这一份，保证口径一致）。"""
    structured["suggestions"] = _suggestions(structured)
    return structured
