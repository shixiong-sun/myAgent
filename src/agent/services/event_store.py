"""任务事件持久化：SSE 只负责「推」，历史事件落库（复用 execution_logs）。

为什么复用 execution_logs 而不是再建一张 task_events：
    一次任务里「用户看到的进度」和「排障要的日志」本来就是同一批事实。
    两张表会出现「事件表有、日志表没有」的双份真相，还得对账去重。
    所以给 execution_logs 补 subtask_id / agent_id 两列，让它同时承担两个角色：
        - kind=agent_run / log：面向排障的审计日志（长期保留）；
        - kind=subtask_started/subtask_completed/...：面向进度界面的事件流（按天清理）。

为什么写入是异步批量：
    publish() 是同步方法，被调度器在热路径上调用（每条子任务状态都会发一条）。
    每次事件一次 commit 会把调度循环拖慢，所以先入有界队列，由一个 writer 协程
    批量插入。队列满时丢最旧的并计数 —— 进度事件可以丢，调度不能被拖垮。

断线补投的口径：
    - 带 after（或 Last-Event-ID）→ 回放 id > after 的事件，再接实时流；
    - 不带 after → 回放该任务最近 N 条，再接实时流（新客户端也能看到历史）。
    实时事件本身不携带 id（id 只有入库后才确定），所以客户端重连时用
    「最后一次回放看到的 id」续订：可能重复几条，但不会漏。
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent.core.logging import get_logger
from agent.core.utils import utcnow
from agent.db.models import ExecutionLog

logger = get_logger(__name__)

# 一次批量写入的行数上限
_BATCH_SIZE = 200
# 队列上限：满了丢最旧的一条（进度事件可以丢，调度不能被拖）
_QUEUE_MAX = 5000
# 客户端没给 after 时回放多少条
DEFAULT_REPLAY_LIMIT = 200
# 按天清理时保留的审计行（agent_run 是审计，不跟着事件一起清）
_KEEP_KINDS = ("agent_run",)
# 「这是坏消息」的事件类型 → 日志级别
_ERROR_KINDS = {"subtask_failed", "task_failed", "subtask_timeout"}


def level_for(kind: str, level: str | None = None) -> str:
    """事件 → 日志级别（显式给了就用给的）。"""
    if level:
        return level
    if kind in _ERROR_KINDS:
        return "error"
    if kind in {"task_status", "subtask_blocked"}:
        return "info"
    return "info"


class EventStore:
    """把事件总线上的事件批量落库，并提供回放/清理。全进程一个实例。"""

    def __init__(
        self, session_factory: async_sessionmaker[AsyncSession] | None = None
    ) -> None:
        """初始化空的队列与 writer 句柄（测试可注入独立 session 工厂）。"""
        self._queue: asyncio.Queue[dict[str, Any]] | None = None
        self._writer: asyncio.Task[None] | None = None
        self._session_factory = session_factory
        self.dropped = 0

    def _factory(self) -> async_sessionmaker[AsyncSession]:
        """取 session 工厂（默认全局懒加载；测试可替换）。"""
        if self._session_factory is not None:
            return self._session_factory
        from agent.db.session import get_session_factory

        return get_session_factory()

    # ---------------------------------------------------------------- 生命周期
    async def start(self) -> None:
        """启动 writer。没启动时 record() 静默跳过（单元测试不需要落库）。"""
        if self._writer is not None and not self._writer.done():
            return
        self._queue = asyncio.Queue(maxsize=_QUEUE_MAX)
        self._writer = asyncio.create_task(self._run(), name="event-store-writer")
        logger.info("事件持久化已启动（批量 %d 条/次）", _BATCH_SIZE)

    async def stop(self) -> None:
        """停 writer，并把队列里剩下的事件刷进库（进程退出不丢尾巴）。"""
        writer, self._writer = self._writer, None
        queue, self._queue = self._queue, None
        if writer is not None:
            writer.cancel()
            try:
                await writer
            except asyncio.CancelledError:
                pass
        if queue is not None:
            pending: list[dict[str, Any]] = []
            while not queue.empty():
                pending.append(queue.get_nowait())
            if pending:
                try:
                    await self._write_batch(pending)
                except Exception as exc:  # noqa: BLE001 - 退出路径不能再抛
                    logger.warning("退出时刷事件失败：%s（丢 %d 条）", exc, len(pending))

    # ---------------------------------------------------------------- 写入
    def record(
        self,
        *,
        task_id: str,
        kind: str,
        message: str,
        subtask_id: str | None = None,
        agent_id: str | None = None,
        level: str | None = None,
        at: Any = None,
    ) -> None:
        """记一条事件（非阻塞）。writer 没启动时直接丢弃，只保留实时推送。"""
        queue = self._queue
        if queue is None:
            return
        payload = {
            "task_id": task_id,
            "kind": kind,
            "message": message,
            "subtask_id": subtask_id,
            "agent_id": agent_id,
            "level": level_for(kind, level),
            "at": at,
        }
        while True:
            try:
                queue.put_nowait(payload)
                return
            except asyncio.QueueFull:
                # 丢最旧的一条，保证最新的进度一定能落库
                try:
                    queue.get_nowait()
                    self.dropped += 1
                except asyncio.QueueEmpty:
                    continue

    async def _run(self) -> None:
        """一直取事件、批量写库；单批失败不退出。"""
        while True:
            queue = self._queue
            if queue is None:
                return
            first = await queue.get()
            batch = [first]
            while len(batch) < _BATCH_SIZE:
                try:
                    batch.append(queue.get_nowait())
                except asyncio.QueueEmpty:
                    break
            try:
                await self._write_batch(batch)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 落库失败不能带走调度
                logger.warning("事件落库失败（%d 条）：%s", len(batch), exc)

    async def _write_batch(self, events: list[dict[str, Any]]) -> None:
        """一批事件一次事务写入。"""
        async with self._factory()() as session:
            for event in events:
                session.add(
                    ExecutionLog(
                        task_id=str(event["task_id"]),
                        kind=str(event["kind"]),
                        level=str(event["level"]),
                        message=str(event["message"]),
                        subtask_id=event.get("subtask_id"),
                        agent_id=event.get("agent_id"),
                        created_at=event.get("at") or utcnow(),
                    )
                )
            await session.commit()

    # ---------------------------------------------------------------- 读回
    async def replay(
        self,
        *,
        task_id: str | None = None,
        after_id: int = 0,
        limit: int = DEFAULT_REPLAY_LIMIT,
    ) -> list[dict[str, Any]]:
        """回放事件：after_id>0 取其后的事件；否则取最近 limit 条。"""
        limit = max(1, min(int(limit), 1000))
        async with self._factory()() as session:
            query = select(ExecutionLog).where(
                ExecutionLog.kind.not_in(_KEEP_KINDS)
            )
            if task_id:
                query = query.where(ExecutionLog.task_id == task_id)
            if after_id > 0:
                rows = list(
                    (
                        await session.scalars(
                            query.where(ExecutionLog.id > after_id)
                            .order_by(ExecutionLog.id)
                            .limit(limit)
                        )
                    ).all()
                )
            else:
                rows = list(
                    (
                        await session.scalars(
                            query.order_by(ExecutionLog.id.desc()).limit(limit)
                        )
                    ).all()
                )
                rows.reverse()
        return [
            {
                "id": row.id,
                "task_id": row.task_id,
                "subtask_id": row.subtask_id,
                "agent_id": row.agent_id,
                "kind": row.kind,
                "level": row.level,
                "message": row.message,
                "at": row.created_at.isoformat() if row.created_at else None,
            }
            for row in rows
        ]

    async def purge(self, *, days: int) -> int:
        """清理超过 days 天的事件行（审计行 kind=agent_run 保留）。"""
        if days <= 0:
            return 0
        cutoff = utcnow() - timedelta(days=days)
        async with self._factory()() as session:
            result = await session.execute(
                delete(ExecutionLog).where(
                    ExecutionLog.created_at < cutoff,
                    ExecutionLog.kind.not_in(_KEEP_KINDS),
                )
            )
            await session.commit()
            removed = int(getattr(result, "rowcount", 0) or 0)
        if removed:
            logger.info("事件清理：删除 %d 条超过 %d 天的记录", removed, days)
        return removed


# 全进程单例：总线 publish 往里写，SSE 路由从这里回放
event_store = EventStore()
