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

写入可靠性（比「尽力而为」多做了三件事，缺一条都会静默丢数据）：
    1. 批量写失败重试 3 次（0.2s / 0.5s / 1s 退避）；仍失败计入 write_failed，不静默；
    2. 关闭信号走独立的 Event（不占队列位置）：writer 把「正在写的那批 + 队列剩余」
       刷完后自行退出，只有超时才强制取消（计 forced_stops）；
    3. dropped / write_failed / written / queue_depth 全部可从 /health 看到。

断线补投的口径：
    - 带 after（或 Last-Event-ID）→ 按页循环回放 id > after 的全部事件，直到追上最新；
    - 不带 after → 回放最近一页（默认 200 条），再接实时流（新客户端也能看到历史）；
    - 全局流（scope="global"）只回放 GLOBAL_EVENT_KINDS 白名单：
      普通执行日志（kind=log / run_log）属于排障信息，不该推给手机。
    实时事件本身不携带 id（id 只有入库后才确定），所以客户端重连时用
    「最后一次回放看到的 id」续订。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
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
# 单次 replay 查询的条数上限（跨页由 iter_replay 负责，不靠放大单页）
_PAGE_MAX = 1000
# 一次补投最多回放多少条：超过就发一条 replay_truncated 让客户端知道
MAX_REPLAY_EVENTS = 20_000
# 批量写失败重试次数与退避（秒）
_WRITE_ATTEMPTS = 3
_RETRY_BACKOFF = (0.2, 0.5, 1.0)
# 关闭时等 writer 刷完的上限（秒）；超时才强制取消
_STOP_FLUSH_TIMEOUT = 5.0
# 按天清理时保留的审计行：AgentRun 摘要与逐行原始日志。
_KEEP_KINDS = ("agent_run", "agent_log", "agent_progress")
# 「这是坏消息」的事件类型 → 日志级别
_ERROR_KINDS = {"subtask_failed", "task_failed", "subtask_timeout"}

# 全局事件流（手机推送）只回放这些 kind。
# run_log / log 是排障信息，混进来会让手机收到一屏「第 3 行输出」之类的噪声。
GLOBAL_EVENT_KINDS = frozenset(
    {
        "task_status",
        "subtask_started",
        "subtask_completed",
        "subtask_failed",
        "subtask_blocked",
        "subtask_timeout",
        "reminder",
        "replay_truncated",
    }
)


def level_for(kind: str, level: str | None = None) -> str:
    """事件 → 日志级别（显式给了就用给的）。"""
    if level:
        return level
    if kind in _ERROR_KINDS:
        return "error"
    return "info"


class EventStore:
    """把事件总线上的事件批量落库，并提供回放/清理。全进程一个实例。

    构造参数里的 batch_size / queue_max / replay_page_size / max_replay_events
    都是为了**测试能跨越边界**而存在的：这些值写死成模块常量时，测试只能覆盖
    「5 条事件」这种 happy path，分页、队列丢弃、分批写入全都测不到。
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
        *,
        batch_size: int | None = None,
        queue_max: int | None = None,
        replay_page_size: int | None = None,
        max_replay_events: int | None = None,
        stop_timeout: float | None = None,
    ) -> None:
        """初始化空的队列与 writer 句柄（测试可注入独立 session 工厂与容量）。"""
        self._queue: asyncio.Queue[dict[str, Any]] | None = None
        self._writer: asyncio.Task[None] | None = None
        # 关闭信号与队列容量解耦：队列满时哨兵塞不进去，会退化成超时强杀丢数据
        self._stop_event: asyncio.Event | None = None
        self._session_factory = session_factory
        self._batch_size = max(1, batch_size or _BATCH_SIZE)
        self._queue_max = max(1, queue_max or _QUEUE_MAX)
        self._replay_page_size = max(1, replay_page_size or DEFAULT_REPLAY_LIMIT)
        self._max_replay_events = max(1, max_replay_events or MAX_REPLAY_EVENTS)
        self._stop_timeout = _STOP_FLUSH_TIMEOUT if stop_timeout is None else stop_timeout
        # 指标：/health 直接暴露这几个数，别再靠日志猜
        self.dropped = 0
        self.write_failed = 0
        self.written = 0
        self.forced_stops = 0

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
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=self._queue_max)
        stop_event = asyncio.Event()
        self._queue = queue
        self._stop_event = stop_event
        self._writer = asyncio.create_task(
            self._run(queue, stop_event), name="event-store-writer"
        )
        logger.info(
            "事件持久化已启动（批 %d 条/次，队列上限 %d）",
            self._batch_size,
            self._queue_max,
        )

    async def stop(self) -> None:
        """停 writer：先发停止信号，再等它把已接收的事件全部刷完（超时才强杀）。

        为什么用独立 Event 而不是往队列里塞 None 哨兵：
            哨兵要占一个队列位置。队列满时 ``put_nowait(None)`` 会抛 QueueFull，
            关闭信号根本送不进去，writer 只能等满超时被强杀；强杀时它手上正在写的
            那批已经从队列取走，既不在队列里也没入库 —— 正常关闭反倒丢数据。
            把「停止」与队列容量解耦后，无论队列多满，writer 都会把已接收的事件
            刷完再退出，stop() 也在刷完后立刻返回，不再固定等满超时。

        为什么不再直接 ``writer.cancel()``：cancel 会在 ``await self._write_batch()``
        处抛 CancelledError，而那一批事件已经 ``queue.get_nowait()`` 从队列取走了，
        既不在队列里（后面捞不到）也没入库 —— 服务正常关闭也会丢数据。
        """
        writer, self._writer = self._writer, None
        self._queue = None
        stop_event, self._stop_event = self._stop_event, None
        if writer is None:
            return
        # 1) 先停收：_queue 已置 None，record() 直接 return，不会再有新事件
        # 2) 再发停止信号：writer 把队列取空、当前批刷完后自行退出
        if stop_event is not None:
            stop_event.set()
        try:
            await asyncio.wait_for(writer, timeout=self._stop_timeout)
        except asyncio.TimeoutError:
            writer.cancel()
            await asyncio.gather(writer, return_exceptions=True)
            self.forced_stops += 1
            logger.warning(
                "事件 writer 未在 %.1fs 内刷完，已强制取消（forced_stops=%d）",
                self._stop_timeout,
                self.forced_stops,
            )
        except asyncio.CancelledError:
            writer.cancel()
            await asyncio.gather(writer, return_exceptions=True)
            raise

    # ---------------------------------------------------------------- 写入
    def record(
        self,
        *,
        task_id: str,
        kind: str,
        message: str,
        subtask_id: str | None = None,
        agent_id: str | None = None,
        run_id: str | None = None,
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
            "run_id": run_id,
            "level": level_for(kind, level),
            "at": at,
        }
        while True:
            try:
                queue.put_nowait(payload)
                return
            except asyncio.QueueFull:
                # 只淘汰最旧的普通进度事件，绝不挤掉 Agent 原始审计日志。
                preserved: list[dict[str, Any]] = []
                dropped_progress = False
                for _ in range(queue.qsize()):
                    try:
                        existing = queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    if (
                        not dropped_progress
                        and str(existing.get("kind") or "") not in _KEEP_KINDS
                    ):
                        dropped_progress = True
                        continue
                    preserved.append(existing)
                for existing in preserved:
                    queue.put_nowait(existing)
                self.dropped += 1
                if not dropped_progress:
                    # 队列全是审计记录：宁可丢这条新进度，也不丢排障证据。
                    return

    async def record_audit(
        self,
        *,
        task_id: str,
        run_id: str,
        message: str,
        kind: str = "agent_log",
        subtask_id: str | None = None,
        agent_id: str | None = None,
        device_id: str | None = None,
        source_event_id: str | None = None,
        level: str | None = None,
        at: Any = None,
    ) -> None:
        """持久化 Agent 原始日志；队列满时施加背压，不采用进度事件的丢旧策略。

        普通进度事件允许丢旧保新；Agent stderr/stdout 是排障证据，不应因为队列满
        被静默挤掉。writer 未启动或已退出时走直接写库路径。
        """
        payload: dict[str, Any] = {
            "task_id": task_id,
            "run_id": run_id,
            "source_event_id": source_event_id,
            "subtask_id": subtask_id,
            "agent_id": agent_id,
            "device_id": device_id,
            "kind": kind,
            "message": message,
            "level": level_for(kind, level),
            "at": at,
        }
        queue = self._queue
        writer = self._writer
        if queue is None or writer is None or writer.done():
            try:
                await self._write_batch([payload])
            except Exception:
                self.write_failed += 1
                logger.exception("Agent 原始日志直接落库失败：task=%s run=%s", task_id, run_id)
                raise
            self.written += 1
            return

        if source_event_id:
            # 离线 spool 只有在云端事务提交后才收到 ACK，避免 ACK 先到、DB 后丢。
            ack = asyncio.get_running_loop().create_future()
            payload["_ack"] = ack
            await queue.put(payload)
            await ack
            return

        # 旧版 Host 没有 source_event_id：保持兼容，入队成功后继续实时结算。
        await queue.put(payload)

    async def _run(
        self, queue: asyncio.Queue[dict[str, Any]], stop_event: asyncio.Event
    ) -> None:
        """一直取事件、批量写库；单批失败不退出，停止信号到达且队列取空才收工。

        等待用 ``wait_for(..., 0.2)`` 轮询而不是一直阻塞在 ``queue.get()``：
            停止信号是独立 Event，不会进入队列；writer 死等在 get() 上时收不到
            任何通知，所以要定期醒来检查。0.2s 是「关闭延迟」与「空转唤醒频率」
            的折中 —— 正常关闭最多多等 0.2 秒，而不是旧实现固定等满超时。
        """
        try:
            while True:
                if stop_event.is_set() and queue.empty():
                    return
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=0.2)
                except asyncio.TimeoutError:
                    continue
                batch: list[dict[str, Any]] = [item]
                while len(batch) < self._batch_size:
                    try:
                        batch.append(queue.get_nowait())
                    except asyncio.QueueEmpty:
                        break
                await self._flush(batch)
        except asyncio.CancelledError:
            # stop() 超时强制关闭 writer 时，队列里尚未写库的 ACK 等待者必须被唤醒；
            # 否则 WebSocket handler 会永久挂起，而本地 spool 也无法及时重试。
            while True:
                try:
                    pending = queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                self._cancel_audit_acks([pending])
            raise

    async def _flush(self, events: list[dict[str, Any]]) -> None:
        """写一批；失败按退避重试，仍失败计入 write_failed（不抛给调用方）。"""
        if not events:
            return
        for attempt in range(1, _WRITE_ATTEMPTS + 1):
            try:
                await self._write_batch(events)
            except asyncio.CancelledError:
                self._cancel_audit_acks(events)
                raise
            except Exception as exc:  # noqa: BLE001 - 落库失败不能带走调度
                if attempt >= _WRITE_ATTEMPTS:
                    self.write_failed += len(events)
                    logger.error(
                        "事件落库失败（%d 条，已重试 %d 次，放弃）：%s",
                        len(events),
                        _WRITE_ATTEMPTS,
                        exc,
                    )
                    for event in events:
                        ack = event.get("_ack")
                        if isinstance(ack, asyncio.Future) and not ack.done():
                            ack.set_exception(RuntimeError("Agent 日志落库失败"))
                    return
                delay = _RETRY_BACKOFF[min(attempt - 1, len(_RETRY_BACKOFF) - 1)]
                logger.warning(
                    "事件落库失败（第 %d 次，%d 条），%.1fs 后重试：%s",
                    attempt,
                    len(events),
                    delay,
                    exc,
                )
                await asyncio.sleep(delay)
            else:
                self.written += len(events)
                for event in events:
                    ack = event.get("_ack")
                    if isinstance(ack, asyncio.Future) and not ack.done():
                        ack.set_result(None)
                return

    @staticmethod
    def _cancel_audit_acks(events: list[dict[str, Any]]) -> None:
        """Writer 无法完成持久化时，取消等待 ACK 的 Future，禁止调用方无限等待。"""
        for event in events:
            ack = event.get("_ack")
            if isinstance(ack, asyncio.Future) and not ack.done():
                ack.cancel()

    async def _write_batch(self, events: list[dict[str, Any]]) -> None:
        """一批事件一次事务写入。"""
        async with self._factory()() as session:
            source_ids = [
                str(event["source_event_id"])
                for event in events
                if event.get("source_event_id")
            ]
            existing_ids: set[str] = set()
            if source_ids:
                existing = await session.scalars(
                    select(ExecutionLog.source_event_id).where(
                        ExecutionLog.source_event_id.in_(source_ids)
                    )
                )
                existing_ids = {str(value) for value in existing.all() if value}

            seen_ids: set[str] = set()
            for event in events:
                source_event_id = str(event.get("source_event_id") or "")
                if source_event_id and (
                    source_event_id in existing_ids or source_event_id in seen_ids
                ):
                    continue
                if source_event_id:
                    seen_ids.add(source_event_id)
                session.add(
                    ExecutionLog(
                        task_id=str(event["task_id"]),
                        kind=str(event["kind"]),
                        level=str(event["level"]),
                        message=str(event["message"]),
                        subtask_id=event.get("subtask_id"),
                        agent_id=event.get("agent_id"),
                        device_id=event.get("device_id"),
                        run_id=event.get("run_id"),
                        source_event_id=source_event_id or None,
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
        limit: int | None = None,
        scope: str = "task",
    ) -> list[dict[str, Any]]:
        """回放一页事件：after_id>0 取其后的事件；否则取最近 limit 条。

        Args:
            task_id: 只回放该任务（None = 全部任务）。
            after_id: 只取 id 更大的（断线补投用）；0 = 取尾部。
            limit: 单页条数，默认 ``replay_page_size``，上限 1000。
            scope: ``task``（任务级流，回放全部进度事件）或
                ``global``（全局流，只回放 GLOBAL_EVENT_KINDS 白名单）。
        """
        if scope not in {"task", "global"}:
            raise ValueError(f"未知的回放范围：{scope}")
        page = self._replay_page_size if limit is None else int(limit)
        page = max(1, min(page, _PAGE_MAX))
        async with self._factory()() as session:
            query = select(ExecutionLog).where(ExecutionLog.kind.not_in(_KEEP_KINDS))
            if scope == "global":
                query = query.where(ExecutionLog.kind.in_(GLOBAL_EVENT_KINDS))
            if task_id:
                query = query.where(ExecutionLog.task_id == task_id)
            if after_id > 0:
                rows = list(
                    (
                        await session.scalars(
                            query.where(ExecutionLog.id > after_id)
                            .order_by(ExecutionLog.id)
                            .limit(page)
                        )
                    ).all()
                )
            else:
                rows = list(
                    (
                        await session.scalars(
                            query.order_by(ExecutionLog.id.desc()).limit(page)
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

    async def iter_replay(
        self,
        *,
        task_id: str | None = None,
        after_id: int = 0,
        scope: str = "task",
    ) -> AsyncIterator[dict[str, Any]]:
        """分页把 after_id 之后的事件全部吐出来，直到追上最新一条。

        不分页的话，手机离线期间攒了 1500 条事件，一次只补 1000 条就会静默丢掉 500 条。
        超过 ``max_replay_events`` 时补一条 kind=replay_truncated 说明截断，
        让客户端知道「不是没有更多，是补不动了」。
        """
        cursor = max(0, int(after_id))
        page_size = self._replay_page_size
        emitted = 0
        while True:
            page = await self.replay(
                task_id=task_id, after_id=cursor, limit=page_size, scope=scope
            )
            if not page:
                return
            for item in page:
                cursor = int(item["id"])
                emitted += 1
                yield item
            if emitted >= self._max_replay_events:
                # 先探一眼是否真的还有下一条：页正好满、事件总数又正好等于上限时，
                # 无条件发 replay_truncated 会让客户端误以为历史没补完。
                # 只有库里确实还有（after cursor 非空）才算截断。
                if await self.replay(
                    task_id=task_id, after_id=cursor, limit=1, scope=scope
                ):
                    yield self._truncated_event(task_id, cursor, emitted)
                return
            if len(page) < page_size:
                return

    @staticmethod
    def _truncated_event(
        task_id: str | None, cursor: int, emitted: int
    ) -> dict[str, Any]:
        """超过补投上限时的说明事件（id 沿用最后一条，续订游标仍然连续）。"""
        hint = f"/api/tasks/{task_id}/logs" if task_id else "/api/tasks/{id}/logs"
        return {
            "id": cursor,
            "task_id": task_id or "",
            "subtask_id": None,
            "agent_id": None,
            "kind": "replay_truncated",
            "level": "warning",
            "message": f"历史事件超过 {emitted} 条补投上限，只补到这里；完整记录见 {hint}",
            "at": utcnow().isoformat(),
        }

    def stats(self) -> dict[str, int]:
        """写入侧指标（/health 用）。queue_depth 反映 writer 是否跟得上。"""
        return {
            "written": self.written,
            "dropped": self.dropped,
            "write_failed": self.write_failed,
            "forced_stops": self.forced_stops,
            "queue_depth": self._queue.qsize() if self._queue is not None else 0,
        }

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
