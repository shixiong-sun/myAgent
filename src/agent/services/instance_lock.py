"""实例租约（选主）：多副本部署时只让一个进程跑「进程内调度器」。

为什么需要它：
    `reminder_scheduler` / `health_scheduler` / 启动对账都是进程内协程。
    部署两个副本后，每个副本都会各跑一份 —— 同一条提醒被推两次、
    同一个半路任务被两个进程同时判定失败。README 里「单副本假设」这条限制
    拖住了「上服务器多实例 + 滚动重启」，这个模块就是来把它去掉的。

为什么用数据库而不是 Redis / 文件锁：
    现有部署形态是「一个云主机 + 一个 SQLite 或 PostgreSQL」，没有 Redis；
    为了一把锁多运维一个中间件不划算。文件锁只能管同一台机器，
    挡不住「两台机器跑同一个库」这种最常见的扩容方式。

原子性（这是本模块最要紧的约束）：
    抢主 = 一条 ``UPDATE ... WHERE expires_at <= now``，rowcount 必须是 1；
    行不存在时 INSERT，靠主键唯一约束仲裁并发。
    **全程没有「先 SELECT 再 UPDATE」**：两个副本之间没有共享事务，
    先读后写之间那一小段时间足够另一个副本把主位拿走。

时钟是可注入的（``clock`` 参数）：
    「租约过期」这种逻辑用真实时间测就只能 sleep，既慢又不稳；
    测试里传一个可以拨动的假时钟，就能在毫秒级验证 TTL 语义。
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent.config.settings import Settings, get_settings
from agent.core.logging import get_logger
from agent.core.utils import utcnow
from agent.db.models import InstanceLock

logger = get_logger(__name__)

# 默认锁名：同一套数据库里只有一把「主」锁
DEFAULT_LOCK_NAME = "xiaoxiao-main"

Clock = Callable[[], datetime]


class InstanceLockService:
    """一张 ``instance_locks`` 行的读写封装（无后台协程，全部方法都是单次事务）。"""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        instance_id: str,
        name: str = DEFAULT_LOCK_NAME,
        ttl_seconds: float = 90,
        heartbeat_seconds: float = 20,
        clock: Clock = utcnow,
    ) -> None:
        """保存连接工厂与租约参数。

        Args:
            session_factory: 数据库会话工厂（测试里传自己的临时库）。
            instance_id: 本实例标识，写进 holder 列。
            name: 锁名，一般保持默认。
            ttl_seconds: 租约时长；到期未续约即可被抢占。
            heartbeat_seconds: 心跳间隔；内部会压到 TTL 的 1/3 以内，
                否则一次数据库抖动就会把主位白送出去。
            clock: 取当前时间的函数（默认 UTC now，测试可替换）。
        """
        self._session_factory = session_factory
        self.instance_id = instance_id
        self.name = name
        self.ttl_seconds = max(0.05, float(ttl_seconds))
        # 心跳必须明显快于 TTL：至少留三次续约机会
        self.heartbeat_seconds = max(
            0.01, min(float(heartbeat_seconds), self.ttl_seconds / 3)
        )
        self._clock = clock

    @classmethod
    def from_settings(
        cls,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings | None = None,
    ) -> InstanceLockService:
        """按全局配置构造（``INSTANCE_*`` 系列环境变量）。"""
        cfg = settings or get_settings()
        return cls(
            session_factory,
            instance_id=cfg.resolved_instance_id,
            name=cfg.instance_lock_name,
            ttl_seconds=cfg.instance_lock_ttl_seconds,
            heartbeat_seconds=cfg.instance_heartbeat_seconds,
        )

    # ------------------------------------------------------------------ 抢 / 续 / 放

    async def try_acquire(self, now: datetime | None = None) -> bool:
        """尝试成为主；返回是否抢到。

        两段式，都不带「先读」：
            1. 条件 UPDATE 抢「已过期」的行 —— 抢到 rowcount=1；
            2. 行还不存在（首次启动）时 INSERT，并发由主键唯一约束仲裁。
        """
        moment = now or self._clock()
        expires = moment + timedelta(seconds=self.ttl_seconds)
        async with self._session_factory() as session:
            result = await session.execute(
                update(InstanceLock)
                .where(
                    InstanceLock.name == self.name,
                    InstanceLock.expires_at <= moment,
                )
                .values(
                    holder=self.instance_id,
                    acquired_at=moment,
                    heartbeat_at=moment,
                    expires_at=expires,
                    fence=InstanceLock.fence + 1,
                )
            )
            if int(getattr(result, "rowcount", 0) or 0) == 1:
                await session.commit()
                logger.info("实例 %s 抢到租约 %s", self.instance_id, self.name)
                return True

            # 行可能不存在（全新库），也可能被别人持有 —— 交给主键唯一约束裁决
            session.add(
                InstanceLock(
                    name=self.name,
                    holder=self.instance_id,
                    acquired_at=moment,
                    heartbeat_at=moment,
                    expires_at=expires,
                    fence=1,
                )
            )
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                return False
            logger.info("实例 %s 创建并持有租约 %s", self.instance_id, self.name)
            return True

    async def renew(self, now: datetime | None = None) -> bool:
        """续约；返回 False 表示已不是主（被别人接管或自己已过期）。

        条件里同时要求「holder 是我」和「还没过期」：
        只看 holder 会掩盖「我的租约已经过期、别人随时可以接手」这个危险窗口。
        """
        moment = now or self._clock()
        expires = moment + timedelta(seconds=self.ttl_seconds)
        async with self._session_factory() as session:
            result = await session.execute(
                update(InstanceLock)
                .where(
                    InstanceLock.name == self.name,
                    InstanceLock.holder == self.instance_id,
                    InstanceLock.expires_at > moment,
                )
                .values(heartbeat_at=moment, expires_at=expires)
            )
            await session.commit()
            return int(getattr(result, "rowcount", 0) or 0) == 1

    async def release(self, now: datetime | None = None) -> bool:
        """主动退场：把 expires_at 拨到现在，别的副本不用等 TTL 就能接。

        不删行：保留 fence 与最后一次 holder，出问题时日志和库对得上。
        仍然用条件 UPDATE（只在 holder 是自己时生效），
        避免「我已经不是主了，却把新主的租约按成过期」。
        """
        moment = now or self._clock()
        async with self._session_factory() as session:
            result = await session.execute(
                update(InstanceLock)
                .where(
                    InstanceLock.name == self.name,
                    InstanceLock.holder == self.instance_id,
                )
                .values(expires_at=moment, heartbeat_at=moment)
            )
            await session.commit()
            return int(getattr(result, "rowcount", 0) or 0) == 1

    async def current(self) -> InstanceLock | None:
        """读当前锁行（给 /health、排障用；不参与判断主位）。"""
        async with self._session_factory() as session:
            return await session.get(InstanceLock, self.name)


class LeaderLease:
    """把 InstanceLockService 变成「持有主位 + 后台续约 + 失位回调」的长驻对象。

    生命周期与 FastAPI lifespan 对齐：
        - ``start()`` 先同步抢一次（单副本时立刻成为主，行为与没有锁时一致），
          抢到就跑 ``on_elected``，然后进入后台循环续约；
        - 没抢到时后台循环每 ``heartbeat_seconds`` 试一次，主挂了就接管；
        - 续约失败（被接管 / 自己已过期）就置 ``is_leader=False`` 并跑 ``on_lost``，
          让上层把提醒轮询之类的协程停掉，避免「两个人同时干活」。
    """

    def __init__(
        self,
        service: InstanceLockService,
        *,
        on_elected: Callable[[], Awaitable[None]] | None = None,
        on_lost: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """保存租约服务与两个回调（都可以为 None，便于单测只测租约本身）。"""
        self._service = service
        self._on_elected = on_elected
        self._on_lost = on_lost
        self._task: asyncio.Task[None] | None = None
        self._held = False

    @property
    def is_leader(self) -> bool:
        """当前是否持有主位（心跳失败后立即变 False，不等到 TTL）。"""
        return self._held

    @property
    def instance_id(self) -> str:
        """本实例标识（日志用）。"""
        return self._service.instance_id

    async def start(self) -> bool:
        """同步尝试抢主，然后启动后台续约/跟随循环；返回启动时是否为主。"""
        if self._task is not None and not self._task.done():
            return self._held
        if await self._service.try_acquire():
            await self._become_leader()
        self._task = asyncio.create_task(
            self._loop(), name=f"leader-lease-{self._service.instance_id}"
        )
        return self._held

    async def stop(self, *, release: bool = True) -> None:
        """停掉后台循环；默认主动让出主位（滚动重启时下一个副本立刻能接）。"""
        was_leader = self._held
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._held = False
        if release and was_leader:
            try:
                await self._service.release()
                logger.info("实例 %s 主动让出租约", self._service.instance_id)
            except Exception as exc:  # noqa: BLE001 - 关停阶段不能把退出流程弄崩
                logger.warning("让出租约失败（库可能已关闭）：%s", exc)

    async def _become_leader(self) -> None:
        """置位并执行「成为主之后要做的事」。"""
        self._held = True
        logger.info("实例 %s 成为主（租约 %s）", self._service.instance_id, self._service.name)
        if self._on_elected is not None:
            await self._on_elected()

    async def _step_down(self, reason: str) -> None:
        """让位并通知上层停掉只在主位运行的协程。"""
        self._held = False
        logger.warning("实例 %s 失去主位：%s", self._service.instance_id, reason)
        if self._on_lost is not None:
            await self._on_lost()

    async def tick_once(self) -> None:
        """执行一次「主位续约 / 从位抢主」。

        单独抽出来是为了可测：后台循环与测试走的是同一段逻辑，
        测试直接驱动本方法，不再依赖「真实 sleep 多久后才轮到它」。

        Raises:
            asyncio.CancelledError: 取消照常向上传。
            其它异常原样抛出：调用方（循环）决定是否吞掉重试。
        """
        if self._held:
            if await self._service.renew():
                return
            await self._step_down("续约失败（已被接管或租约已过期）")
        elif await self._service.try_acquire():
            await self._become_leader()

    async def _loop(self) -> None:
        """常驻循环：主位续约；从位轮询抢主。数据库抖动只告警，不退出。"""
        while True:
            await asyncio.sleep(self._service.heartbeat_seconds)
            try:
                await self.tick_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 数据库抖一下不能让租约停摆
                logger.warning("租约心跳异常（下一轮重试）：%s", exc)
