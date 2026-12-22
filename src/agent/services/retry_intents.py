"""恢复重试意图（Phase 3）：把「恢复出来的终态结果要不要重试」落成数据库事实。

为什么需要这一层（与 Phase 2 回执的关系）：
    Phase 2 的持久化回执（``agent_result_receipts``）只解决「结果不丢」；
    云端重启后 ``reconcile_receipt`` 把结果应用到 AgentRun/Subtask 时，实时链路
    原来在内存里的重试循环已经消失。本模块把「决定重试」持久化为一条
    ``agent_retry_intents`` 行：预算在同一事务里扣减、计划 attempt / 原 Agent /
    退避窗口 / 是否允许换 Agent 都写进库，之后由既有调度入口（TaskReconciler →
    dispatch_orchestrated → `_launch_retry_intent`）反复发现并继续执行。

不变量：
    - ``result_id`` 唯一：一条终态回执最多产生一条重试意图，重复对账不会重复决策 /
      重复扣预算；
    - 新 run 的唯一性由 ``agent_runs.idempotency_key``（subtask_id:attempt）仲裁；
    - 状态只从 pending → launched → done/aborted；
    - 意图进入 launched/done/aborted 后才把对应回执标成已处理——设备离线、无可用
      Agent 或退避窗口未到时，回执保持未收尾、意图保持 pending，状态可恢复。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError

from agent.core.logging import get_logger
from agent.core.utils import new_id, utcnow
from agent.db.models import AgentRetryIntent, Subtask, Task
from agent.schemas.enums import SubtaskStatus, TaskStatus

logger = get_logger(__name__)

INTENT_PENDING = "pending"
INTENT_LAUNCHED = "launched"
INTENT_DONE = "done"
INTENT_ABORTED = "aborted"

# 还没走完生命周期的意图（对账/调度都要关注）
ACTIVE_INTENT_STATUSES = (INTENT_PENDING, INTENT_LAUNCHED)

_TASK_TERMINAL_STATUSES = {
    TaskStatus.SUCCEEDED.value,
    TaskStatus.PARTIAL.value,
    TaskStatus.FAILED.value,
    TaskStatus.REJECTED.value,
    TaskStatus.CANCELLED.value,
}

_SUBTASK_TERMINAL_STATUSES = {
    SubtaskStatus.FAILED.value,
    SubtaskStatus.TIMEOUT.value,
    SubtaskStatus.CANCELLED.value,
    SubtaskStatus.BLOCKED.value,
}


def _as_aware(value: datetime | None) -> datetime | None:
    """SQLite 读回的时间可能没有 tzinfo，统一补 UTC 再比较。"""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _snapshot(row: AgentRetryIntent) -> dict[str, Any]:
    """把 ORM 意图转成脱离 session 的普通 dict。"""
    return {
        "id": row.id,
        "task_id": row.task_id,
        "subtask_id": row.subtask_id,
        "result_id": row.result_id,
        "source_run_id": row.source_run_id,
        "previous_agent_id": row.previous_agent_id,
        "attempt": int(row.attempt or 1),
        "reason": row.reason or "",
        "switchable": bool(row.switchable),
        "backoff_seconds": float(row.backoff_seconds or 0.0),
        "not_before": _as_aware(row.not_before),
        "budget_remaining": row.budget_remaining,
        "status": row.status,
        "agent_id": row.agent_id,
        "served_capability": row.served_capability or "",
        "switched": bool(row.switched),
        "new_run_id": row.new_run_id,
        "error": row.error,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
        "launched_at": row.launched_at,
        "finished_at": row.finished_at,
    }


async def _mark_receipt(
    factory: Any, result_id: str, error: str | None = None
) -> None:
    """把重试意图对应的终态回执标成已处理（失败只记日志，不影响重试主流程）。"""
    try:
        from agent.services.result_receipts import ResultReceiptService

        await ResultReceiptService(factory).mark_reconciled(result_id, error=error)
    except Exception as exc:  # noqa: BLE001 - 回执标记失败不阻塞调度，但必须可诊断
        logger.warning(
            "标记重试意图对应回执失败（后续对账将重试）：result=%s error=%s",
            result_id,
            exc,
            exc_info=True,
        )


class RetryIntentService:
    """重试意图仓储与决策落库（可注入 session 工厂，方便测试隔离库）。"""

    def __init__(self, session_factory: Any | None = None) -> None:
        """session_factory 留空使用全局 session 工厂。"""
        self._session_factory = session_factory

    def _factory(self) -> Any:
        if self._session_factory is not None:
            return self._session_factory
        from agent.db.session import get_session_factory

        return get_session_factory()

    async def get(self, intent_id: str) -> dict[str, Any] | None:
        """按 ID 读取意图快照。"""
        factory = self._factory()
        async with factory() as session:
            row = await session.get(AgentRetryIntent, intent_id)
            return _snapshot(row) if row is not None else None

    async def get_by_result(self, result_id: str) -> dict[str, Any] | None:
        """按终态回执的 result_id 读取对应意图（幂等判据）。"""
        factory = self._factory()
        async with factory() as session:
            row = await session.scalar(
                select(AgentRetryIntent).where(
                    AgentRetryIntent.result_id == result_id
                )
            )
            return _snapshot(row) if row is not None else None

    async def pending_for_subtask(self, subtask_id: str) -> dict[str, Any] | None:
        """取该子任务最早一条待启动意图（调度循环每次只处理一条）。"""
        factory = self._factory()
        async with factory() as session:
            row = await session.scalar(
                select(AgentRetryIntent)
                .where(
                    AgentRetryIntent.subtask_id == subtask_id,
                    AgentRetryIntent.status == INTENT_PENDING,
                )
                .order_by(AgentRetryIntent.created_at, AgentRetryIntent.id)
                .limit(1)
            )
            return _snapshot(row) if row is not None else None

    async def pending_for_task(self, task_id: str) -> list[dict[str, Any]]:
        """取任务下所有待启动意图（调度循环据此等待退避 / 不提前收口）。"""
        factory = self._factory()
        async with factory() as session:
            rows = (
                await session.scalars(
                    select(AgentRetryIntent)
                    .where(
                        AgentRetryIntent.task_id == task_id,
                        AgentRetryIntent.status == INTENT_PENDING,
                    )
                    .order_by(AgentRetryIntent.created_at, AgentRetryIntent.id)
                )
            ).all()
            return [_snapshot(row) for row in rows]

    async def list_for_subtask(self, subtask_id: str) -> list[dict[str, Any]]:
        """列出子任务的全部意图（按创建时间）。"""
        factory = self._factory()
        async with factory() as session:
            rows = (
                await session.scalars(
                    select(AgentRetryIntent)
                    .where(AgentRetryIntent.subtask_id == subtask_id)
                    .order_by(AgentRetryIntent.created_at, AgentRetryIntent.id)
                )
            ).all()
            return [_snapshot(row) for row in rows]

    async def decide(
        self,
        *,
        task_id: str,
        subtask_id: str,
        source_run_id: str,
        result_id: str,
        previous_agent_id: str,
        attempt: int,
        reason: str,
        switchable: bool,
        backoff_seconds: float,
        max_retries: int,
    ) -> tuple[str | None, str]:
        """在一个事务里落库「恢复重试决策」：条件扣减任务预算 + 写意图行。

        预算扣减与任务状态校验放在同一条条件 UPDATE 里：任务已被取消/失败/汇总时
        rowcount=0，预算不会被扣掉，也不会写出重试意图。

        Returns:
            (intent_id, 说明)。intent_id 为 None 表示当前不允许重试
            （状态已变化 / 预算耗尽 / 写入冲突）。若子任务已有不属于 source_run_id
            的活动意图，会返回冲突说明；调用方必须保留回执待恢复，不能收尾子任务。
        """
        factory = self._factory()
        now = utcnow()
        limit = max(1, int(max_retries))
        backoff = max(0.0, float(backoff_seconds))
        async with factory() as session:
            # PostgreSQL 由 FOR UPDATE 锁定 Subtask；SQLite 不支持行级锁，
            # 必须在任何读取之前取得 RESERVED 写锁，将「检查活动意图 + 扣预算
            # + 插入意图」串行化。否则两个 Session 都可能读到空集合并双扣预算。
            if session.get_bind().dialect.name == "sqlite":
                await session.execute(text("BEGIN IMMEDIATE"))
            existing = await session.scalar(
                select(AgentRetryIntent).where(
                    AgentRetryIntent.result_id == result_id
                )
            )
            if existing is not None:
                return existing.id, "已存在重试意图（幂等）"
            # 同一子任务的决策必须串行化。PostgreSQL 使用行锁；SQLite 由写事务
            # 的串行化保证最终只有一个活动意图能够通过后续预算更新/提交。
            subtask = await session.scalar(
                select(Subtask)
                .where(Subtask.id == subtask_id)
                .with_for_update()
            )
            if subtask is None or subtask.status != SubtaskStatus.RUNNING.value:
                return (
                    None,
                    f"子任务状态不允许重试（{subtask.status if subtask else '不存在'}）",
                )
            active_rows = (
                await session.scalars(
                    select(AgentRetryIntent)
                    .where(
                        AgentRetryIntent.subtask_id == subtask_id,
                        AgentRetryIntent.status.in_(ACTIVE_INTENT_STATUSES),
                    )
                    .order_by(AgentRetryIntent.created_at, AgentRetryIntent.id)
                    .with_for_update()
                )
            ).all()
            # 仅允许「当前 source_run 正是上一条 launched 意图创建的新 run」
            # 顺接下一次重试。其他 pending/launched 意图仍拥有该子任务，不能被
            # 不相关的 result_id 覆盖或提前标 done。
            if active_rows:
                can_advance = (
                    len(active_rows) == 1
                    and active_rows[0].status == INTENT_LAUNCHED
                    and active_rows[0].new_run_id == source_run_id
                )
                if not can_advance:
                    return None, (
                        "子任务已有其他活动重试意图，拒绝覆盖："
                        + ",".join(row.id for row in active_rows)
                    )
            budget = await session.execute(
                update(Task)
                .where(
                    Task.id == task_id,
                    Task.status == TaskStatus.RUNNING.value,
                    Task.retry_count < limit,
                )
                .values(retry_count=Task.retry_count + 1)
            )
            if int(getattr(budget, "rowcount", 0) or 0) != 1:
                await session.rollback()
                return None, "任务级重试预算已耗尽或任务状态已变化"
            retry_count = int(
                await session.scalar(
                    select(Task.retry_count).where(Task.id == task_id)
                )
                or 0
            )
            intent_id = new_id("rtry")
            # 只关闭由当前 source_run 派生的那一条 launched 意图；
            # 不按 subtask_id 批量关闭其他 pending/launched 意图。
            if active_rows:
                active_rows[0].status = INTENT_DONE
                active_rows[0].error = "对应的新 run 已产生后续重试决策"
                active_rows[0].updated_at = now
                active_rows[0].finished_at = now
            intent = AgentRetryIntent(
                id=intent_id,
                task_id=task_id,
                subtask_id=subtask_id,
                result_id=result_id,
                source_run_id=source_run_id,
                previous_agent_id=previous_agent_id or "",
                attempt=max(1, int(attempt)),
                reason=reason[:4000],
                switchable=bool(switchable),
                backoff_seconds=backoff,
                not_before=now + timedelta(seconds=backoff),
                budget_remaining=max(0, limit - retry_count),
                status=INTENT_PENDING,
                created_at=now,
                updated_at=now,
            )
            session.add(intent)
            try:
                await session.commit()
            except IntegrityError:
                # 并发对账同时决策同一回执：回滚后按已有意图幂等返回
                await session.rollback()
                existing = await session.scalar(
                    select(AgentRetryIntent).where(
                        AgentRetryIntent.result_id == result_id
                    )
                )
                if existing is not None:
                    return existing.id, "并发决策已存在重试意图（幂等）"
                return None, "重试意图写入冲突"
            logger.info(
                "恢复重试决策已持久化：intent=%s task=%s subtask=%s 原run=%s result=%s "
                "计划attempt=%d 原Agent=%s 允许换Agent=%s 退避=%.1fs 预算剩余=%d",
                intent_id,
                task_id,
                subtask_id,
                source_run_id,
                result_id,
                attempt,
                previous_agent_id,
                bool(switchable),
                backoff,
                max(0, limit - retry_count),
            )
            return intent_id, "created"

    async def mark_launched(
        self,
        intent_id: str,
        *,
        new_run_id: str,
        agent_id: str,
        served_capability: str,
        switched: bool,
        attempt: int,
    ) -> bool:
        """Pending → launched（条件更新，只有赢家算启动成功）；并标回执已处理。"""
        factory = self._factory()
        now = utcnow()
        async with factory() as session:
            result = await session.execute(
                update(AgentRetryIntent)
                .where(
                    AgentRetryIntent.id == intent_id,
                    AgentRetryIntent.status == INTENT_PENDING,
                )
                .values(
                    status=INTENT_LAUNCHED,
                    new_run_id=new_run_id,
                    agent_id=agent_id,
                    served_capability=served_capability,
                    switched=bool(switched),
                    attempt=max(1, int(attempt)),
                    launched_at=now,
                    updated_at=now,
                    error=None,
                )
            )
            await session.commit()
            claimed = int(getattr(result, "rowcount", 0) or 0) == 1
            row = await session.get(
                AgentRetryIntent, intent_id, populate_existing=True
            )
        if not claimed or row is None:
            return False
        await _mark_receipt(factory, row.result_id)
        logger.info(
            "恢复重试已启动：intent=%s subtask=%s 新run=%s agent=%s attempt=%d 切换=%s",
            intent_id,
            row.subtask_id,
            new_run_id,
            agent_id,
            attempt,
            bool(switched),
        )
        return True

    async def mark_subtask_done(
        self, subtask_id: str, error: str | None = None
    ) -> int:
        """子任务已由调度链路收尾：关闭它的未完成意图（pending→aborted / launched→done）。"""
        factory = self._factory()
        now = utcnow()
        changed: list[tuple[str, str | None]] = []
        async with factory() as session:
            rows = (
                await session.scalars(
                    select(AgentRetryIntent).where(
                        AgentRetryIntent.subtask_id == subtask_id,
                        AgentRetryIntent.status.in_(ACTIVE_INTENT_STATUSES),
                    )
                )
            ).all()
            for row in rows:
                if row.status == INTENT_PENDING:
                    row.status = INTENT_ABORTED
                    row.error = error or "子任务已由其他路径收尾，不再重试"
                    changed.append((row.result_id, row.error))
                else:
                    row.status = INTENT_DONE
                    row.error = error
                    changed.append((row.result_id, None))
                row.updated_at = now
                row.finished_at = now
            if rows:
                await session.commit()
        for result_id, err in changed:
            await _mark_receipt(factory, result_id, err)
        if changed:
            logger.info(
                "子任务 %s 已收尾，关闭 %d 条重试意图", subtask_id, len(changed)
            )
        return len(changed)

    async def abort_for_task(self, task_id: str, error: str) -> int:
        """任务取消/失败兜底：该任务下所有未完成意图作废（不覆盖业务状态）。"""
        factory = self._factory()
        now = utcnow()
        async with factory() as session:
            rows = (
                await session.scalars(
                    select(AgentRetryIntent).where(
                        AgentRetryIntent.task_id == task_id,
                        AgentRetryIntent.status.in_(ACTIVE_INTENT_STATUSES),
                    )
                )
            ).all()
            result_ids = [row.result_id for row in rows]
            for row in rows:
                row.status = INTENT_ABORTED
                row.error = error[:4000]
                row.updated_at = now
                row.finished_at = now
            if rows:
                await session.commit()
        for result_id in result_ids:
            await _mark_receipt(factory, result_id, error)
        if result_ids:
            logger.warning(
                "任务 %s 作废 %d 条未完成重试意图：%s", task_id, len(result_ids), error
            )
        return len(result_ids)

    async def abort(self, intent_id: str, error: str) -> bool:
        """只作废指定意图，避免旧调度帧误作废同子任务的新意图。"""
        factory = self._factory()
        now = utcnow()
        async with factory() as session:
            row = await session.scalar(
                select(AgentRetryIntent)
                .where(AgentRetryIntent.id == intent_id)
                .with_for_update()
            )
            if row is None or row.status not in ACTIVE_INTENT_STATUSES:
                return False
            result = await session.execute(
                update(AgentRetryIntent)
                .where(
                    AgentRetryIntent.id == intent_id,
                    AgentRetryIntent.status.in_(ACTIVE_INTENT_STATUSES),
                )
                .values(
                    status=INTENT_ABORTED,
                    error=error[:4000],
                    updated_at=now,
                    finished_at=now,
                )
            )
            if int(getattr(result, "rowcount", 0) or 0) != 1:
                await session.rollback()
                return False
            result_id = row.result_id
            await session.commit()
        await _mark_receipt(factory, result_id, error)
        logger.warning("指定重试意图已作废：intent=%s result=%s reason=%s", intent_id, result_id, error)
        return True

    async def abort_for_subtask(self, subtask_id: str, error: str) -> int:
        """子任务状态已不允许启动时的兜底作废。"""
        factory = self._factory()
        now = utcnow()
        async with factory() as session:
            rows = (
                await session.scalars(
                    select(AgentRetryIntent).where(
                        AgentRetryIntent.subtask_id == subtask_id,
                        AgentRetryIntent.status.in_(ACTIVE_INTENT_STATUSES),
                    )
                )
            ).all()
            result_ids = [row.result_id for row in rows]
            for row in rows:
                row.status = INTENT_ABORTED
                row.error = error[:4000]
                row.updated_at = now
                row.finished_at = now
            if rows:
                await session.commit()
        for result_id in result_ids:
            await _mark_receipt(factory, result_id, error)
        return len(result_ids)

    async def reap_terminal(self) -> int:
        """清理「任务/子任务已终态」的遗留意图；返回处理条数。

        为什么需要：取消、其他路径收尾或预算以外的状态变化可能让意图永远等不到
        启动条件；对账轮把它们标成 aborted/done 并同步回执，避免永远挂在待恢复。
        """
        factory = self._factory()
        now = utcnow()
        changed: list[tuple[str, str | None]] = []
        async with factory() as session:
            rows = (
                await session.scalars(
                    select(AgentRetryIntent).where(
                        AgentRetryIntent.status.in_(ACTIVE_INTENT_STATUSES)
                    )
                )
            ).all()
            for row in rows:
                task = await session.get(Task, row.task_id, populate_existing=True)
                subtask = await session.get(
                    Subtask, row.subtask_id, populate_existing=True
                )
                abort_reason: str | None = None
                if task is None or task.status in _TASK_TERMINAL_STATUSES:
                    abort_reason = (
                        f"任务已是终态（{task.status if task else '不存在'}），不再重试"
                    )
                elif subtask is None:
                    abort_reason = "子任务不存在，不再重试"
                elif subtask.status == SubtaskStatus.COMPLETED.value:
                    row.status = INTENT_DONE
                    row.error = None
                    row.updated_at = now
                    row.finished_at = now
                    changed.append((row.result_id, None))
                    continue
                elif subtask.status in _SUBTASK_TERMINAL_STATUSES:
                    abort_reason = f"子任务已收尾（{subtask.status}），不再重试"
                if abort_reason is None:
                    continue
                row.status = INTENT_ABORTED
                row.error = abort_reason
                row.updated_at = now
                row.finished_at = now
                changed.append((row.result_id, abort_reason))
            if changed:
                await session.commit()
        for result_id, err in changed:
            await _mark_receipt(factory, result_id, err)
        if changed:
            logger.warning("重试意图清理：处理 %d 条（任务/子任务已终态）", len(changed))
        return len(changed)


# 全进程单例；测试可替换其 _session_factory 指向临时库
retry_intent_service = RetryIntentService()
