"""自动化轮询器（阶段 5）：周期任务到期触发。

与 reminder_scheduler 同款设计：只在主副本跑（由 lifespan 的租约 on_elected/on_lost 控制），
状态在数据库里（next_run_at），进程重启后到期的任务照样会触发，不会丢。
"""

from __future__ import annotations

import asyncio
import contextlib

from agent.config.settings import get_settings
from agent.core.logging import get_logger
from agent.db.session import get_session_factory
from agent.services.automation_manager import AutomationManager

logger = get_logger(__name__)


class AutomationScheduler:
    """周期任务轮询器，一个进程一个实例。"""

    def __init__(self) -> None:
        """等 start() 再起协程。"""
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """启动轮询协程（已启动就忽略）。"""
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._loop(), name="automation-scheduler")
        logger.info("自动化轮询已启动（间隔 %ss）", get_settings().automation_poll_seconds)

    async def stop(self) -> None:
        """停掉轮询协程。"""
        if self._task is None:
            return
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        self._task = None
        logger.info("自动化轮询已停止")

    async def run_once(self) -> int:
        """跑一轮：取到期任务并触发，返回触发数量（测试可直接调）。"""
        count = 0
        factory = get_session_factory()
        async with factory() as session:
            manager = AutomationManager(session)
            due = await manager.due_intervals()
            for record in due:
                await manager.trigger(record, trigger="interval")
                count += 1
        return count

    async def _loop(self) -> None:
        """常驻循环：任何异常都不能让循环退出。"""
        interval = max(1, get_settings().automation_poll_seconds)
        while True:
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 单轮失败不能杀死轮询
                logger.warning("自动化轮询本轮失败：%s", exc)
            await asyncio.sleep(interval)


automation_scheduler = AutomationScheduler()
