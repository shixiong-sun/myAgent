"""SSE 公共小工具：断点续订参数解析 + 事件文本格式化 + 回放水位去重。

为什么要单独抽出来：
    任务级流（/api/tasks/{id}/events）和全局流（/api/events）都要支持
    「断线重连后从上次位置继续」，两处各写一遍容易出现「一个有 id 一个没有」，
    客户端就得为两条流写两套续订逻辑。水位去重同理：两条流各写一份，
    迟早会有一边漏掉「同一时刻不同事件」的边界。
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

    用途只有回放水位去重：订阅必须早于回放（否则有窗口），代价就是这段时间的
    事件可能既在回放里又在实时队列里；用水位判断「是否已被回放覆盖」。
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


def _fingerprint(event: dict[str, Any]) -> tuple[str, str, str]:
    """事件的「内容级唯一 ID」：同一任务 + 同一类型 + 同一正文。"""
    return (
        str(event.get("task_id") or ""),
        str(event.get("kind") or ""),
        str(event.get("message") or ""),
    )


class ReplayWatermark:
    """回放水位：用「时刻 + 指纹」判断实时事件是否已经被回放覆盖。

    为什么不能只比时刻：
        时间戳精确到微秒也不保证唯一。同一微秒里可能产生两条不同事件，
        回放覆盖了 A，实时队列里来的是 B；只比 ``at <= 水位`` 会把 B 当重复丢掉。
    为什么水位时刻要配一整个指纹集合，而不是只记最后一条：
        同一时刻可能有多条回放事件（批量写入 / 一次发布多条），它们都属于
        「已被覆盖」；漏记任何一条都会导致重连后重复推送。
    为什么不用「加 event_uid 列 / uuid」：
        加列要写 alembic 迁移，还得在 ``_ensure_sqlite_columns`` 里给老库补列，
        代价大于收益；(task_id, kind, message) 在同一时刻的等价性，
        已经足以充当内容级唯一 ID —— 同一微秒、同一任务再发一条内容完全相同
        的事件，对客户端来说本来就和前一条没有区别。

    用法：回放时逐条 ``observe()``，实时阶段对每条 ``is_duplicate()``。
    """

    def __init__(self) -> None:
        """初始水位为空：还没回放过任何事件，实时事件一律不算重复。"""
        self._at: float | None = None
        self._fingerprints: set[tuple[str, str, str]] = set()

    def observe(self, event: dict[str, Any]) -> None:
        """登记一条已回放事件（``iter_replay`` 每吐一条调用一次）。"""
        at = event_epoch(event)
        fingerprint = _fingerprint(event)
        if self._at is None or at > self._at:
            # 水位前进：旧时刻的指纹全部作废，只保留新水位上的
            self._at = at
            self._fingerprints = {fingerprint}
        elif at == self._at:
            self._fingerprints.add(fingerprint)

    def is_duplicate(self, event: dict[str, Any]) -> bool:
        """实时事件是否已被回放覆盖：早于水位，或同刻且同指纹。"""
        if self._at is None:
            return False
        at = event_epoch(event)
        if at < self._at:
            return True
        if at > self._at:
            return False
        return _fingerprint(event) in self._fingerprints
