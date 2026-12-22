"""任务恢复轮询器（阶段 3）：让「该跑却没在跑」的任务重新入队。

为什么必须有这一层：
    dispatcher 用 ``asyncio.create_task`` 把调度挂在进程内存里 —— 进程一死，
    事件循环一起消失，停在 approved/running 的任务没人再推进。重启时
    启动对账会把旧链路或尚未形成完整计划的任务收尾；agents 模式的
    approved/running/aggregating 则保留给本轮询器，在租约过期且心跳陈旧后恢复。

本模块补的是后者：主副本按固定间隔扫数据库，把
    1. ``approved`` 但还没有活动运行的 agents 任务 → 重新 spawn 调度；
    2. ``running`` 但心跳陈旧 / 租约过期、且本进程没有在跑的 run 的任务
       → 先把遗留的 running 子任务与 open run 收尾，再重新入队。
只有**主副本**跑（由 lifespan 的租约 on_elected/on_lost 控制），
所以不会出现「两个副本同时把同一个任务重新拉起来」。

不重复执行的保证：
    - 重新入队前用数据库条件 UPDATE 抢占已过期的任务租约；
    - 真正的派发仍走 ``claim_for_dispatch`` 的 approved→running 原子抢占；
    - 两次都失败的任务不会被 spawn 两次。
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, or_, select, update

from agent.config.settings import get_settings
from agent.core.logging import get_logger
from agent.core.utils import utcnow
from agent.db.models import Task
from agent.db.session import get_session_factory
from agent.schemas.enums import TaskStatus
from agent.services.task_service import TaskService

logger = get_logger(__name__)

# 处于这些状态的任务「可能还没干完」，需要恢复轮询器关注
_RECONCILABLE_STATUSES = {
    TaskStatus.APPROVED.value,
    TaskStatus.RUNNING.value,
    TaskStatus.AGGREGATING.value,
}


class TaskReconciler:
    """主副本上的任务恢复轮询器，一个进程一个实例。"""

    def __init__(
        self,
        session_factory: Any | None = None,
        agent_registry: Any | None = None,
    ) -> None:
        """等 start() 再起协程。

        Args:
            session_factory: 可注入的会话工厂（测试用独立临时库）；留空用全局单例。
            agent_registry: 可注入的 Agent 注册表（用来同步内存并发名额计数）；
                留空时使用全局注册表单例。
        """
        self._task: asyncio.Task[None] | None = None
        # 正在由本进程调度的 task_id：避免轮询器和 dispatcher 抢同一个任务
        self._inflight: set[str] = set()
        self._session_factory = session_factory
        self._agent_registry = agent_registry

    async def start(self) -> None:
        """启动轮询协程（已启动就忽略）。"""
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._loop(), name="task-reconciler")
        logger.info(
            "任务恢复轮询已启动（间隔 %ss）", get_settings().task_reconcile_seconds
        )

    async def stop(self) -> None:
        """停掉轮询协程。"""
        if self._task is None:
            return
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        self._task = None
        logger.info("任务恢复轮询已停止")

    def mark_inflight(self, task_id: str) -> None:
        """登记「本进程正在调度这个任务」，轮询器会跳过它。"""
        self._inflight.add(task_id)

    def clear_inflight(self, task_id: str) -> None:
        """任务收尾后取消登记。"""
        self._inflight.discard(task_id)

    async def run_once(self) -> list[str]:
        """跑一轮恢复扫描，返回被重新入队的 task_id 列表（测试可直接调）。"""
        settings = get_settings()
        instance_id = settings.resolved_instance_id
        now = utcnow()
        stale_before = now - timedelta(seconds=max(1, settings.task_reconcile_stale_seconds))
        recovered: list[str] = []

        factory = self._session_factory or get_session_factory()
        # 先恢复「已持久化但业务还没收尾」的终态结果回执（云端重启后的收口），
        # 再清理已终态任务的遗留重试意图，最后扫描任务；顺序很重要：否则
        # requeue_interrupted 会把已完成的 run 判失败。
        try:
            from agent.services.result_receipts import reconcile_pending_receipts

            recovered_receipts = await reconcile_pending_receipts(factory)
            if recovered_receipts:
                logger.warning(
                    "终态结果回执恢复对账：处理 %d 条", recovered_receipts
                )
        except Exception as exc:  # noqa: BLE001 - 回执对账失败不能拖垮任务恢复
            logger.exception("终态结果回执恢复对账失败（本轮将重试）：%s", exc)
        # Phase 3：清理「任务/子任务已终态」的遗留恢复重试意图（取消、其他路径收尾等），
        # 避免它们永远挂在待启动、让任务迟迟不汇总。仍可继续的意图保持不动。
        try:
            from agent.services.retry_intents import RetryIntentService

            reaped = await RetryIntentService(factory).reap_terminal()
            if reaped:
                logger.warning("恢复重试意图清理：处理 %d 条", reaped)
        except Exception as exc:  # noqa: BLE001 - 清理失败不能拖垮任务恢复
            logger.exception("恢复重试意图清理失败（本轮将重试）：%s", exc)
        async with factory() as session:
            service = TaskService(session)
            rows = (
                await session.scalars(
                    select(Task).where(
                        Task.status.in_(_RECONCILABLE_STATUSES),
                        Task.orchestrator_mode == "agents",
                    )
                )
            ).all()

            for task in rows:
                if task.id in self._inflight:
                    continue
                # 只要租约仍有效就不能接管，包括「同一实例 ID」：
                # 同一实例的原调度协程可能仍在运行，不能因为心跳暂时陈旧就重置它。
                if (
                    task.lease_expires_at is not None
                    and _as_aware(task.lease_expires_at) > now
                ):
                    continue

                if task.status == TaskStatus.APPROVED.value:
                    # 已批准但从没真正开跑：直接抢租约 + 重新入队
                    if await self._acquire_and_spawn(service, task, instance_id, now):
                        recovered.append(task.id)
                    continue

                # running：只有「心跳陈旧」才认定没人推进；刚入队的不抢
                heartbeat = task.heartbeat_at or task.updated_at or task.created_at
                if heartbeat is not None and _as_aware(heartbeat) > stale_before:
                    continue
                if await self._acquire_and_spawn(
                    service, task, instance_id, now, resume_running=True
                ):
                    recovered.append(task.id)

        if recovered:
            logger.warning(
                "任务恢复轮询：重新入队 %d 个任务（%s）",
                len(recovered),
                "、".join(recovered[:5]),
            )
        return recovered

    async def _acquire_and_spawn(
        self,
        service: TaskService,
        task: Task,
        instance_id: str,
        now: datetime,
        *,
        resume_running: bool = False,
    ) -> bool:
        """抢任务租约并把任务交给 dispatcher（不 await 调度，避免阻塞轮询）。"""
        ttl = max(30, get_settings().task_reconcile_stale_seconds * 2)
        # 数据库级条件更新：只有租约为空或已过期，且状态/心跳仍符合扫描结果才拿得到
        conditions = [
            Task.id == task.id,
            Task.status == task.status,
            or_(
                Task.lease_expires_at.is_(None),
                Task.lease_expires_at <= now,
            ),
        ]
        if resume_running:
            stale_before = now - timedelta(
                seconds=max(1, get_settings().task_reconcile_stale_seconds)
            )
            conditions.append(
                or_(
                    Task.heartbeat_at <= stale_before,
                    and_(
                        Task.heartbeat_at.is_(None),
                        Task.updated_at <= stale_before,
                    ),
                )
            )
        result = await service.session.execute(
            update(Task)
            .where(*conditions)
            .execution_options(synchronize_session=False)
            .values(
                lease_owner=instance_id,
                lease_expires_at=now + timedelta(seconds=ttl),
                heartbeat_at=now,
                updated_at=now,
            )
        )
        await service.session.commit()
        if int(getattr(result, "rowcount", 0) or 0) != 1:
            return False

        if resume_running:
            # 把上一任进程留下的 running 子任务 / open run 收尾，再重新入队；
            # 已完成的子任务保留结果，不重跑。requeue 在同一事务归还被收尾 run 的
            # 数据库名额，并通过回调同步内存计数，避免本进程仍把 Agent 当成已满。
            registry = self._agent_registry or _default_agent_registry()
            callback = (
                registry.note_run_finished if registry is not None else None
            )
            await service.requeue_interrupted(task, on_slot_released=callback)

        # 延迟导入，避免 services ↔ api 的循环依赖
        from agent.services.dispatcher import dispatcher

        self.mark_inflight(task.id)
        dispatcher.spawn_orchestrated(task.id)
        return True

    async def _loop(self) -> None:
        """常驻循环：任何异常都不能让循环退出。"""
        interval = max(1, get_settings().task_reconcile_seconds)
        while True:
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 单轮失败不能杀死轮询
                logger.exception("任务恢复轮询本轮失败（下一轮继续）：%s", exc)
            await asyncio.sleep(interval)


def _as_aware(value: datetime) -> datetime:
    """把可能 naive 的时间补上 UTC 时区，避免和 aware 的 now 比较报错。"""
    if value.tzinfo is None:
        from datetime import timezone

        return value.replace(tzinfo=timezone.utc)
    return value


def _default_agent_registry() -> Any | None:
    """延迟取全局 Agent 注册表，避免 services ↔ agents 导入环。"""
    try:
        from agent.agents.registry import agent_registry as registry

        return registry
    except Exception:  # noqa: BLE001 - 取不到就不做内存同步（数据库名额仍已归还）
        logger.exception("获取 AgentRegistry 失败，恢复后内存名额需后续同步")
        return None


task_reconciler = TaskReconciler()
