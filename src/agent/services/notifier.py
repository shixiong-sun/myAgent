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
import sys
from typing import Any

import httpx

from agent.config.settings import get_settings
from agent.core.logging import get_logger

logger = get_logger(__name__)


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
    """按配置推一条通知，返回是否推送成功（失败不抛异常）。"""
    settings = get_settings()
    chosen = (channel or settings.notify_channel or "log").strip().lower()
    logger.info("通知[%s] %s：%s", chosen, title, body.replace("\n", " ")[:200])

    if chosen == "macos":
        return await _send_macos(title, body)
    if chosen == "webhook":
        if not settings.notify_webhook_url.strip():
            logger.warning("NOTIFY_CHANNEL=webhook 但 NOTIFY_WEBHOOK_URL 为空，退化为只写日志")
            return False
        return await _send_webhook(settings.notify_webhook_url.strip(), title, body)
    # log 以及任何未知值都只写日志（不因为配置写错就炸）
    return True


async def notify_task_finished(task: Any) -> None:
    """任务收尾时推一条「结果通知」。

    内容刻意只放标题 + 状态 + 汇报首行：通知栏放不下全文，
    而且用户点开终端就能 `xiaoxiao show <task_id>` 看完整内容。
    """
    try:
        status = getattr(task, "status", "") or ""
        title_text = getattr(task, "title", "") or "任务"
        report = (getattr(task, "report", "") or getattr(task, "error", "") or "").strip()
        first_line = report.splitlines()[0][:120] if report else ""
        emoji = "✅" if status == "succeeded" else ("⚠️" if status == "partial" else "❌")
        await notify(
            f"{emoji} 任务{status}：{title_text[:40]}",
            f"{first_line or '（无汇报）'}\n任务：{getattr(task, 'id', '')}",
        )
    except Exception as exc:  # noqa: BLE001 - 通知永远不能影响任务收尾
        logger.warning("任务完成通知失败：%s", exc)
