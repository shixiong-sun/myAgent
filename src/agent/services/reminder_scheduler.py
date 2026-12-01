"""提醒轮询器：后台常驻，到点就把提醒推出去。

为什么用轮询而不是 APScheduler / 系统 cron：
    1. 只有一张 reminders 表，每 15 秒查一次 `due_at <= now AND status='pending'`
       足够准，也不引入新依赖；
    2. 状态在数据库里，进程重启后 pending 的提醒照样会被推（不会丢）；
    3. cron 装在用户机器上，换机器就没了；这张表跟着数据库走。
"""

from __future__ import annotations

import asyncio
import contextlib

from agent.config.settings import get_settings
from agent.core.logging import get_logger
from agent.core.utils import utcnow
from agent.db.session import get_session_factory
from agent.services.monitor import task_event_bus
from agent.services.notifier import notify

logger = get_logger(__name__)


class ReminderScheduler:
    """一个进程一个实例，随 FastAPI lifespan 启停。"""

    def __init__(self) -> None:
        """什么都不做，等 start() 再起协程。"""
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """启动轮询协程（已启动就忽略）。"""
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._loop(), name="reminder-scheduler")
        logger.info("提醒轮询已启动（间隔 %ss）", get_settings().reminder_poll_seconds)

    async def stop(self) -> None:
        """停掉轮询协程。"""
        if self._task is None:
            return
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        self._task = None
        logger.info("提醒轮询已停止")

    async def _loop(self) -> None:
        """常驻循环：查到期 → 推送 → 标记。任何异常都不能让循环退出。"""
        interval = max(5, get_settings().reminder_poll_seconds)
        while True:
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 轮询必须活下去
                logger.warning("提醒轮询异常（下一轮继续）：%s", exc)
            await asyncio.sleep(interval)

    async def _tick(self) -> None:
        """处理一次「已到期的提醒」。"""
        from agent.services.task_service import TaskService

        session_factory = get_session_factory()
        async with session_factory() as session:
            service = TaskService(session)
            due = await service.due_reminders(utcnow())
            for reminder in due:
                await notify("⏰ 提醒", reminder.text, channel=reminder.channel or None)
                await service.mark_reminder_fired(reminder.id)
                # 同时推到全局事件流：手机端在后台挂一条 SSE 就能收到，
                # 不依赖 macOS 通知或 webhook（那是这台 Mac 本机的事）。
                task_event_bus.publish(
                    f"reminder:{reminder.id}", "reminder", reminder.text
                )
                logger.info("提醒已推送：%s（%s）", reminder.id, reminder.text[:40])


reminder_scheduler = ReminderScheduler()
