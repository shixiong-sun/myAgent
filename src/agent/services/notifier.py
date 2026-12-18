r"""通知推送：任务跑完、提醒到期时怎么「主动告诉用户」。

设计取舍：
    - 推送是「锦上添花」，绝不能因为它失败而影响任务收尾，所以所有异常都吞掉只记日志；
    - 通道可换：macos（本机通知栏）/ webhook（任意 HTTP 端点，如 Telegram Bot API）/ log；
    - 默认 macos：不需要配置，本机就能看到；手机/远程场景把 NOTIFY_CHANNEL 改成 webhook。

webhook 的 JSON 结构固定为：
    {"title": "...", "text": "标题\\n正文", "body": "正文", ...额外字段}
Telegram 用法：NOTIFY_WEBHOOK_URL=https://api.telegram.org/bot<token>/sendMessage
              NOTIFY_WEBHOOK_EXTRA={"chat_id": "你的 chat id"}
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
from typing import Any

import httpx

from agent.config.settings import get_settings
from agent.core.logging import get_logger

logger = get_logger(__name__)

# 状态值 → 中文（通知里给人看，不直接暴露英文枚举）
_STATUS_LABELS: dict[str, str] = {
    "succeeded": "成功",
    "partial": "部分成功",
    "failed": "失败",
    "rejected": "已拒绝",
    "cancelled": "已取消",
    "running": "执行中",
}
# 报告里可能出现的无序 / 有序列表前缀
_BULLET_PREFIXES = ("- ", "* ", "+ ")
_NUMBERED_BULLET = re.compile(r"^\d+[.、]\s+")
# 每条要点的最大长度：通知栏放不下长段落
_POINT_CHARS = 120
# 一行摘要的最大长度
_SUMMARY_CHARS = 120


def _escape_applescript(text: str) -> str:
    """把文本转义成可以塞进 AppleScript 双引号里的形式。"""
    return text.replace("\\", "\\\\").replace('"', '\\"')


async def _send_macos(title: str, body: str) -> bool:
    """用 osascript 发一条系统通知栏消息（仅 macOS）。"""
    if sys.platform != "darwin":  # pragma: no cover - 非 macOS 直接跳过
        return False
    script = (
        f'display notification "{_escape_applescript(body)}" '
        f'with title "{_escape_applescript(title)}"'
    )
    try:
        process = await asyncio.create_subprocess_exec(
            "osascript", "-e", script,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        return (await process.wait()) == 0
    except Exception as exc:  # noqa: BLE001 - 通知失败不影响主流程
        logger.warning("macOS 通知发送失败：%s", exc)
        return False


async def _send_webhook(url: str, title: str, body: str) -> bool:
    """POST 一条 JSON 到 webhook 地址。"""
    settings = get_settings()
    payload: dict[str, Any] = {"title": title, "body": body, "text": f"{title}\n{body}"}
    try:
        extra = json.loads(settings.notify_webhook_extra or "{}")
        if isinstance(extra, dict):
            payload.update(extra)
    except json.JSONDecodeError:
        logger.warning("NOTIFY_WEBHOOK_EXTRA 不是合法 JSON，已忽略")

    try:
        # trust_env=False：不要被系统代理劫走（本机/内网 webhook 常见问题）
        async with httpx.AsyncClient(timeout=10.0, trust_env=False) as client:
            response = await client.post(url, json=payload)
        if response.status_code >= 400:
            logger.warning("webhook 返回 %s：%s", response.status_code, response.text[:200])
            return False
        return True
    except Exception as exc:  # noqa: BLE001 - 通知失败不影响主流程
        logger.warning("webhook 推送失败：%s", exc)
        return False


async def notify(title: str, body: str, channel: str | None = None) -> bool:
    """按配置推一条通知；支持逗号分隔的多个通道，失败不抛异常。"""
    settings = get_settings()
    chosen = (channel or settings.notify_channel or "log").strip().lower()
    channels = [item.strip() for item in chosen.split(",") if item.strip()] or ["log"]
    logger.info("通知[%s] %s：%s", ",".join(channels), title, body.replace("\n", " ")[:200])

    succeeded = True
    for selected in channels:
        if selected == "macos":
            sent = await _send_macos(title, body)
        elif selected == "webhook":
            if not settings.notify_webhook_url.strip():
                logger.warning(
                    "NOTIFY_CHANNEL 包含 webhook 但 NOTIFY_WEBHOOK_URL 为空，仅跳过该通道"
                )
                sent = False
            else:
                sent = await _send_webhook(settings.notify_webhook_url.strip(), title, body)
        else:
            # log 以及任何未知值都只写日志（不因为配置写错就炸）
            sent = True
        succeeded = sent and succeeded
    return succeeded


def _clip(text: str, limit: int) -> str:
    """按字符数截断，超长时补一个省略号（不写「已截断」长尾巴）。"""
    effective = max(1, int(limit))
    compact = " ".join(text.split())
    if len(compact) <= effective:
        return compact
    return compact[: effective - 1].rstrip() + "…"


def _truncate_block(text: str, limit: int) -> str:
    """按字符数截断多行文本，保留换行（要点不能挤成一行）。"""
    effective = max(1, int(limit))
    if len(text) <= effective:
        return text
    return text[: effective - 1].rstrip() + "…"


def _bullet_text(raw: str) -> str | None:
    """如果是列表项，返回去掉前缀与 markdown 修饰后的正文；否则返回 None。"""
    text = raw.strip()
    prefix_len = 0
    for prefix in _BULLET_PREFIXES:
        if text.startswith(prefix):
            prefix_len = len(prefix)
            break
    else:
        match = _NUMBERED_BULLET.match(text)
        if match is None:
            return None
        prefix_len = match.end()

    content = text[prefix_len:]
    # 干掉 **加粗** 和 `代码` 之类的行内修饰，通知栏里看着更干净
    content = content.replace("**", "").replace("`", "")
    return " ".join(content.split())


def _summary_of(lines: list[str]) -> str:
    """取报告里的第一行有效正文（跳过标题、表格、列表项）。"""
    for raw in lines:
        text = raw.strip()
        if not text or text.startswith(("#", "|", "---")):
            continue
        if _bullet_text(text) is not None:
            continue
        return _clip(text, _SUMMARY_CHARS)
    return ""


def _points_of(lines: list[str]) -> list[str]:
    """取报告里的前 3 条列表要点（去掉重复与「无」这类占位项）。"""
    points: list[str] = []
    for raw in lines:
        content = _bullet_text(raw)
        if content is None or content in {"无", "（无）", "无。"}:
            continue
        if content not in points:
            points.append(_clip(content, _POINT_CHARS))
        if len(points) >= 3:
            break
    return points


def build_task_notification(task: Any) -> tuple[str, str]:
    """构造任务结束通知的 (标题, 正文)。

    正文固定为「状态 + 一行摘要 + 报告前 3 条要点」，太长时按
    ``settings.notify_summary_chars`` 截断。三种通道（macos / webhook / log）
    共用这一份内容，保证手机上看到的东西和终端一致。
    """
    status = str(getattr(task, "status", "") or "")
    title_text = str(getattr(task, "title", "") or "任务")
    report = str(
        getattr(task, "result_summary", None)
        or getattr(task, "report", "")
        or getattr(task, "error", "")
        or ""
    ).strip()
    lines = report.splitlines()
    summary = _summary_of(lines)
    points = _points_of(lines)
    status_label = _STATUS_LABELS.get(status, status or "未知")
    emoji = "✅" if status == "succeeded" else ("⚠️" if status == "partial" else "❌")

    block_lines = [f"摘要：{summary or '（无摘要）'}"]
    if points:
        block_lines.append("要点：")
        block_lines.extend(f"{index}. {point}" for index, point in enumerate(points, 1))
    block = "\n".join(block_lines)
    block = _truncate_block(block, get_settings().notify_summary_chars)

    body = f"状态：{status_label}\n{block}\n任务：{getattr(task, 'id', '')}"
    return f"{emoji} 任务{status_label}：{title_text[:40]}", body


async def notify_task_finished(task: Any) -> None:
    """任务收尾时推一条「标题 + 状态 + 摘要 + 前 3 条要点」。

    通知永远不能影响任务收尾，所以任何异常都在这里吞掉只记日志。
    """
    try:
        title, body = build_task_notification(task)
        await notify(title, body)
    except Exception as exc:  # noqa: BLE001 - 通知永远不能影响任务收尾
        logger.warning("任务完成通知失败：%s", exc)
