"""测试用假 Agent 适配器：不启动子进程，直接返回编排好的结果。

覆盖调度器需要的全部行为：
    - 成功 / 失败 / 超时结果按脚本顺序返回；
    - delay 控制运行时长，便于验证并发重叠；
    - cancel() 唤醒等待中的 run，返回 cancelled。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from agent.agents.base import AgentRequest, AgentResult
from agent.schemas.enums import AgentRunStatus


class FakeAdapter:
    """可编排结果的假适配器。"""

    def __init__(
        self,
        results: list[AgentResult] | None = None,
        delay: float = 0.0,
        cancel_confirmed: bool = True,
    ) -> None:
        self.results = list(results or [])
        self.delay = delay
        self.cancel_confirmed = cancel_confirmed
        self.calls: list[AgentRequest] = []
        self.active = 0
        self.max_active = 0
        self.cancelled: list[str] = []
        self._cancelled: set[str] = set()
        self._events: dict[str, asyncio.Event] = {}
        self._finished: set[str] = set()

    async def health(self) -> dict[str, Any]:
        """假健康检查：永远在线。"""
        return {"ok": True, "status": "online"}

    async def run(
        self,
        req: AgentRequest,
        on_event: Callable[[str, str], None] | None = None,
    ) -> AgentResult:
        """等待 delay（可被 cancel 提前唤醒），然后返回脚本里的下一条结果。"""
        self.calls.append(req)
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        event = asyncio.Event()
        self._events[req.run_id] = event
        try:
            if self.delay > 0:
                try:
                    await asyncio.wait_for(event.wait(), timeout=self.delay)
                except asyncio.TimeoutError:
                    pass
            if req.run_id in self._cancelled:
                return AgentResult(
                    status=AgentRunStatus.CANCELLED, output="", error="运行已取消"
                )
            if self.results:
                return self.results.pop(0)
            return AgentResult(
                status=AgentRunStatus.COMPLETED,
                output=f"完成：{req.subtask_id}",
                exit_code=0,
            )
        finally:
            self.active -= 1
            self._events.pop(req.run_id, None)
            self._finished.add(req.run_id)

    async def cancel(self, run_id: str) -> bool:
        """标记取消；已自然结束的运行也能提供真实停止证据。"""
        self.cancelled.append(run_id)
        if run_id in self._finished:
            return True
        if not self.cancel_confirmed:
            return False
        self._cancelled.add(run_id)
        event = self._events.get(run_id)
        if event is not None:
            event.set()
        return True

    async def stopped(self, run_id: str) -> bool:
        """只有运行协程已结束，才报告底层执行已停止。"""
        return run_id in self._finished
