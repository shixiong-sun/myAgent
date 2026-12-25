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
    TaskStatus.CANCELLING.value,
}


class TaskReconciler:
    """主副本上的任务恢复轮询器，一个进程一个实例。"""

    def __init__(self, session_factory: Any | None = None) -> None:
        """等 start() 再起协程。

        Args:
            session_factory: 可注入的会话工厂（测试用独立临时库）；留空用全局单例。
        """
        self._task: asyncio.Task[None] | None = None
        # 正在由本进程调度的 task_id：避免轮询器和 dispatcher 抢同一个任务
        self._inflight: set[str] = set()
        self._session_factory = session_factory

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

                if task.status == TaskStatus.CANCELLING.value:
                    # 取消中的任务不能回到 approved 重跑；只能恢复停止请求与回执对账。
                    if await self._acquire_cancel_and_spawn(task, instance_id, now):
                        recovered.append(task.id)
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

    async def _acquire_cancel_and_spawn(
        self, task: Task, instance_id: str, now: datetime
    ) -> bool:
        """只抢占过期 cancelling 租约，并恢复取消流程；绝不重置子任务或重新执行。"""
        ttl = max(30, get_settings().task_reconcile_stale_seconds * 2)
        factory = self._session_factory or get_session_factory()
        async with factory() as session:
            result = await session.execute(
                update(Task)
                .where(
                    Task.id == task.id,
                    Task.status == TaskStatus.CANCELLING.value,
                    or_(Task.lease_expires_at.is_(None), Task.lease_expires_at <= now),
                )
                .values(
                    lease_owner=instance_id,
                    lease_expires_at=now + timedelta(seconds=ttl),
                    heartbeat_at=now,
                    updated_at=now,
                )
            )
            await session.commit()
            if int(getattr(result, "rowcount", 0) or 0) != 1:
                return False

        from agent.services.dispatcher import dispatcher

        self.mark_inflight(task.id)
        dispatcher.spawn_cancel_recovery(task.id)
        return True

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
        factory = self._session_factory or get_session_factory()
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

        # 延迟导入，避免 services ↔ api 的循环依赖
        from agent.services.dispatcher import dispatcher

        if resume_running:
            # 先处理「Host 结果已落库并 ACK、但云端尚未收口子任务」的崩溃窗口。
            # 必须先走正常 P6 验证，再重置剩余真正中断的子任务，避免重复副作用。
            await dispatcher.recover_persisted_host_results(
                task.id, session_factory=factory
            )
            await service.session.refresh(task)
            if task.status == TaskStatus.CANCELLING.value:
                # 持久化 Host 结果缺少停止证明：不能重入队，立即恢复取消对账。
                self.mark_inflight(task.id)
                dispatcher.spawn_cancel_recovery(task.id)
                return True
            await service.requeue_interrupted(task)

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
                logger.warning("任务恢复轮询本轮失败：%s", exc)
            await asyncio.sleep(interval)


def _as_aware(value: datetime) -> datetime:
    """把可能 naive 的时间补上 UTC 时区，避免和 aware 的 now 比较报错。"""
    if value.tzinfo is None:
        from datetime import timezone

        return value.replace(tzinfo=timezone.utc)
    return value


task_reconciler = TaskReconciler()
