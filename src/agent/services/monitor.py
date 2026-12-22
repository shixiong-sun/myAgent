"""任务监控：进程内事件总线 + 子任务超时看门狗。

两个职责刻意放在一起：
    1. TaskEventBus 让 API 的 SSE 能实时看到「子任务开始/结束/失败、Agent 日志、任务状态」；
    2. watchdog 兜底超时：即使适配器自己没按约定结束，调度中心也能把子任务收成 timeout。

内存约束：
    订阅者集合按 task_id 分组，最后一个订阅者离开时整组删除；
    close_task() 用哨兵唤醒现有订阅者并标记任务已关闭。
    没人订阅时 publish() 直接返回，不创建任何队列 —— 不会因为跑了任务就漏内存。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import suppress
from typing import Any

from sqlalchemy import select

from agent.agents.base import AgentResult
from agent.core.logging import get_logger
from agent.core.utils import ensure_utc, format_duration, utcnow
from agent.db.models import AgentRun
from agent.db.session import get_session_factory
from agent.schemas.enums import AgentRunStatus, StateTransitionError, SubtaskStatus

logger = get_logger(__name__)

# 单个订阅者的队列上限：慢客户端不能拖垮调度器，满了就丢最旧事件。
_SUBSCRIBER_QUEUE_SIZE = 1000
# 已关闭任务的墓碑上限：避免长期运行时 close_task 的结果无限增长。
_CLOSED_TASK_LIMIT = 256


async def _empty_stream() -> AsyncGenerator[dict[str, Any], None]:
    """已关闭任务的事件流：立即结束。"""
    return
    yield {}  # pragma: no cover - 让函数保持异步生成器语义


class TaskEventBus:
    """按 task_id 广播的进程内事件总线（单进程、单事件循环）。"""

    # 全局主题：订阅它就能收到所有任务的事件（手机端主动推送用）。
    # 设计取舍：不做「全量广播」开关，而是把 "*" 当成一个普通 topic，
    # 订阅/退订/清理逻辑完全复用，少一套并发路径。
    GLOBAL_TOPIC = "*"

    def __init__(self) -> None:
        """初始化空订阅表。"""
        self._subscribers: dict[str, set[asyncio.Queue[dict[str, Any] | None]]] = {}
        self._closed: dict[str, None] = {}

    # ---------------------------------------------------------------- 发布
    def publish(
        self,
        task_id: str,
        kind: str,
        message: str = "",
        *,
        subtask_id: str | None = None,
        agent_id: str | None = None,
    ) -> None:
        """发布一条事件：先落库（异步批量），再推给订阅者。

        注意顺序和「没有订阅者也要落库」：
            以前没有订阅者就直接 return —— 用户没打开进度页时事件全部丢失。
            现在 record() 一定先执行，SSE 只是「实时的那一份」。

        Args:
            task_id: 事件所属任务。
            kind: subtask_started / subtask_completed / subtask_failed / run_log / task_status。
            message: 给用户看的中文描述。
            subtask_id: 关联子任务（任务级事件可为空）。
            agent_id: 关联 Agent（任务级事件可为空）。
        """
        # 时间只取一次：实时事件的 at 与落库的 created_at 必须是同一个值。
        # SSE 断线补投靠它做「回放水位去重」—— 取两次 utcnow() 会差几微秒，
        # 水位比对就会把刚发布的事件误判成「已回放过」而丢掉。
        now = utcnow()
        at = now.isoformat()
        # 落库交给 EventStore：SSE 只负责实时推送，历史/断线补投都从库里回放
        from agent.services.event_store import event_store

        event_store.record(
            task_id=task_id,
            kind=kind,
            message=message,
            subtask_id=subtask_id,
            agent_id=agent_id,
            at=now,
        )

        queues = set(self._subscribers.get(task_id, ())) | set(
            self._subscribers.get(self.GLOBAL_TOPIC, ())
        )
        if not queues:
            return
        event: dict[str, Any] = {
            "at": at,
            "task_id": task_id,
            "subtask_id": subtask_id,
            "agent_id": agent_id,
            "kind": kind,
            "message": message,
        }
        for queue in queues:
            self._offer(queue, event)

    @staticmethod
    def _offer(
        queue: asyncio.Queue[dict[str, Any] | None],
        event: dict[str, Any] | None,
    ) -> None:
        """向队列投放一条事件；满了先丢最旧的一条，保证客户端还能看到最新状态。"""
        while True:
            try:
                queue.put_nowait(event)
                return
            except asyncio.QueueFull:
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    # 队列在两次操作之间被清空：再尝试一次投放
                    continue

    # ---------------------------------------------------------------- 订阅
    def subscribe(self, task_id: str) -> AsyncGenerator[dict[str, Any], None]:
        """订阅某个任务的事件流；取消/退出 `async for` 时自动退订。

        刻意写成普通方法（内部返回异步生成器）：订阅在调用时就登记，
        避免「调用 subscribe 后立刻 publish」的竞态丢事件。

        Returns:
            事件 dict 的异步生成器；任务被 close_task() 关闭时正常结束。
        """
        if task_id in self._closed:
            return _empty_stream()

        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(
            maxsize=_SUBSCRIBER_QUEUE_SIZE
        )
        self._subscribers.setdefault(task_id, set()).add(queue)
        logger.debug("SSE 订阅任务 %s（当前 %d 个）", task_id, self.subscriber_count(task_id))

        async def _iterator() -> AsyncGenerator[dict[str, Any], None]:
            try:
                while True:
                    event = await queue.get()
                    if event is None:
                        return
                    yield event
            finally:
                self._unsubscribe(task_id, queue)

        return _iterator()

    def _unsubscribe(
        self, task_id: str, queue: asyncio.Queue[dict[str, Any] | None]
    ) -> None:
        """移除订阅者；最后一个离开时删掉整个 topic，防止内存泄漏。"""
        queues = self._subscribers.get(task_id)
        if queues is None:
            return
        queues.discard(queue)
        if not queues:
            self._subscribers.pop(task_id, None)
            logger.debug("任务 %s 已无 SSE 订阅者", task_id)

    def close_task(self, task_id: str) -> None:
        """结束某任务的所有事件流，并记住它已关闭（后来的订阅立即结束）。"""
        self._closed[task_id] = None
        while len(self._closed) > _CLOSED_TASK_LIMIT:
            oldest = next(iter(self._closed))
            self._closed.pop(oldest, None)

        queues = self._subscribers.pop(task_id, set())
        for queue in queues:
            self._offer(queue, None)

    def subscriber_count(self, task_id: str) -> int:
        """该任务当前订阅者数量（测试与排障用）。"""
        return len(self._subscribers.get(task_id, set()))

    def is_closed(self, task_id: str) -> bool:
        """任务事件流是否已经关闭。"""
        return task_id in self._closed

    def reset(self) -> None:
        """清空全部订阅与关闭标记（只给测试用）。"""
        self._subscribers.clear()
        self._closed.clear()


# 全进程单例：dispatcher 发布、API 订阅、TaskService 迁移都往这里写
task_event_bus = TaskEventBus()


# ---------------------------------------------------------------- 超时看门狗
async def watchdog(
    task_id: str,
    timeout_seconds: float,
    *,
    subtask_id: str | None = None,
    cancel: Callable[[str], Awaitable[None]] | None = None,
) -> None:
    """监控子任务是否超时；超时则取消运行并把子任务收成 timeout。

    阈值口径（与 ARCHITECTURE §7 一致）：
        subtask.started_at + agent.timeout_seconds + run_timeout_grace_seconds。
        dispatcher 负责把后两项相加后作为 timeout_seconds 传进来。

    Args:
        task_id: 所属任务。
        timeout_seconds: 从子任务开始算起允许的最长秒数。
        subtask_id: 只监控这个子任务；为空则监控该任务所有 running 子任务。
        cancel: 取消适配器运行的异步回调（通常是 adapter.cancel）。

    说明：
        这个函数是兜底，不替代适配器自身的超时；两者同时触发时先落库的一方为准。
        任务或子任务已离开 running（完成/取消/进程重启）时直接退出，不写任何状态。
    """
    # 延迟导入：task_service 需要引用本模块的事件总线，顶层导入会成环
    from agent.services.task_service import TaskService

    interval = max(0.01, min(1.0, float(timeout_seconds) / 10))
    while True:
        await asyncio.sleep(interval)
        session_factory = get_session_factory()
        timed_out: list[str] = []
        active_found = False

        async with session_factory() as session:
            service = TaskService(session)
            if subtask_id is not None:
                subtask = await service.get_subtask(subtask_id)
                subtasks = [subtask] if subtask is not None else []
            else:
                subtasks = await service.list_subtasks(task_id)

            now = utcnow()
            for subtask in subtasks:
                if subtask is None or subtask.status != SubtaskStatus.RUNNING.value:
                    continue
                started = ensure_utc(subtask.started_at)
                if started is None:
                    continue
                if (now - started).total_seconds() < float(timeout_seconds):
                    continue

                runs = list(
                    (
                        await session.scalars(
                            select(AgentRun).where(
                                AgentRun.subtask_id == subtask.id,
                                AgentRun.status == AgentRunStatus.RUNNING.value,
                            )
                        )
                    ).all()
                )
                if not runs:
                    # 运行已经结束，只是调度协程还没把子任务收尾：交给正常收尾路径
                    continue
                active_found = True

                error = f"子任务超时（超过 {format_duration(timeout_seconds)}）"
                from agent.agents.registry import agent_registry as _agent_registry

                for run in runs:
                    if cancel is not None:
                        try:
                            await cancel(run.id)
                        except Exception:  # noqa: BLE001 - 取消失败必须留痕，继续执行超时收尾
                            logger.exception(
                                "超时看门狗取消 Agent 进程失败：task=%s run=%s",
                                task_id,
                                run.id,
                            )
                    await service.finish_run(
                        run.id,
                        AgentResult(
                            status=AgentRunStatus.TIMEOUT,
                            output="",
                            error=error,
                        ),
                        on_slot_released=_agent_registry.note_run_finished,
                    )
                try:
                    await service.transition_subtask(
                        subtask.id, SubtaskStatus.TIMEOUT, error=error
                    )
                except StateTransitionError as exc:
                    logger.warning("子任务 %s 超时收尾失败：%s", subtask.id, exc)
                    continue

                timed_out.append(subtask.id)
                task_event_bus.publish(
                    task_id,
                    "subtask_failed",
                    f"子任务「{subtask.title}」{error}",
                    subtask_id=subtask.id,
                    agent_id=subtask.assigned_agent_id,
                )
                logger.warning("子任务 %s 超时（阈值 %s）", subtask.id, timeout_seconds)

        if subtask_id is not None:
            # 单子任务模式：只有「已超时收尾」或「已离开 running」才退出，
            # 否则继续等（第一次检查时通常还没到截止时间）。
            current = next(
                (row for row in subtasks if row is not None and row.id == subtask_id),
                None,
            )
            if subtask_id in timed_out:
                return
            if current is None or current.status != SubtaskStatus.RUNNING.value:
                return
            continue
        if timed_out:
            # 任务级模式：超时处理后继续监控其余运行中的子任务
            continue
        if not active_found:
            # 任务已经没有任何 running 子任务（可能都结束了），看门狗退出
            async with session_factory() as session:
                remaining = [
                    row
                    for row in await TaskService(session).list_subtasks(task_id)
                    if row.status == SubtaskStatus.RUNNING.value
                ]
            if not remaining:
                return
