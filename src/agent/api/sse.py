"""SSE 公共小工具：断点续订参数解析 + 事件文本格式化。

为什么要单独抽出来：
    任务级流（/api/tasks/{id}/events）和全局流（/api/events）都要支持
    「断线重连后从上次位置继续」，两处各写一遍容易出现「一个有 id 一个没有」，
    客户端就得为两条流写两套续订逻辑。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from fastapi import Request


def resolve_after(request: Request, after: int = 0) -> int:
    """解析「从哪条之后开始补」：查询参数优先，其次 SSE 标准头 Last-Event-ID。"""
    if after and after > 0:
        return after
    header = request.headers.get("last-event-id") or request.headers.get("Last-Event-ID")
    if header and header.strip().isdigit():
        return int(header.strip())
    return 0


def format_event(event: dict[str, Any]) -> str:
    """把事件格式化成 SSE 帧。

    带 ``id`` 的事件（来自库回放）会写入 ``id:`` 行，
    浏览器 EventSource 会自动记住它，并在重连时以 Last-Event-ID 发回来。
    实时事件还没有库 id（要等批量写库），所以不带 id —— 这不影响续订：
    客户端用的是「最后一次回放看到的 id」，实时事件随后也会落库。
    """
    lines: list[str] = []
    event_id = event.get("id")
    if isinstance(event_id, int):
        lines.append(f"id: {event_id}")
    lines.append(f"data: {json.dumps(event, ensure_ascii=False)}")
    return "\n".join(lines) + "\n\n"


def event_epoch(event: dict[str, Any]) -> float:
    """事件时间的 epoch 秒（解析不了给 0）。

    用途只有一个：回放结束后拿「最后一条回放事件的时刻」当水位，
    把实时队列里那些**已经被回放覆盖过**的事件丢掉。
    订阅必须早于回放（否则有窗口），代价就是这段时间的事件可能既在回放里
    又在实时队列里；用同一时刻做水位去重，既不漏也不重复。
    前提是 publish() 里实时事件的 ``at`` 与入库的 ``created_at`` 取同一个时间点。
    """
    value = event.get("at")
    if not isinstance(value, str):
        return 0.0
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return 0.0
    if parsed.tzinfo is None:
        # 库里存的是 naive UTC，统一按 UTC 解释，避免和带 tz 的字符串比较时错 8 小时
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()
