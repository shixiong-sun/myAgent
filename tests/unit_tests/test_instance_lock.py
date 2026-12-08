"""R1-T2 单副本假设：DB 级实例租约（选主）。

为什么这些用例必须能红：
    租约的唯一价值是「两个副本里只有一个干活」。任何一条断言被去掉，
    重复派发就会在部署两个副本时静默回归 —— 提醒被推两次、半路任务被
    两个进程同时判死，而且日志看起来一切正常。所以三条核心语义都要有
    会失败的用例兜着：
        1. 并发抢主只有一个赢；
        2. 停止心跳后租约过期、另一个实例能接管（且栅栏号递增）；
        3. 接管后启动对账（recover_interrupted）只跑一次。

用临时 SQLite **文件库** 而不是内存库：并发与 WAL 语义要和真实部署一致。
时钟用可拨动的假时钟：TTL 语义不靠 sleep 验证，毫秒级跑完且不抖。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from agent.db.models import Base, Task
from agent.schemas.enums import TaskStatus
from agent.services.instance_lock import InstanceLockService, LeaderLease
from agent.services.task_service import TaskService

pytestmark = pytest.mark.anyio


class MutableClock:
    """可拨动的时钟：`advance()` 往前走，`__call__` 满足 Clock 接口。"""

    def __init__(self, start: datetime | None = None) -> None:
        """以固定时间点起步（默认 2026-01-01T00:00:00Z）。"""
        self.now = start or datetime(2026, 1, 1, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        """返回当前假时间。"""
        return self.now

    def advance(self, seconds: float) -> None:
        """把假时间往前拨。"""
        self.now += timedelta(seconds=seconds)


async def _make_factory(
    tmp_path: Path, name: str = "lock.db"
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """建一个独立 SQLite 文件库（WAL）并建表，返回会话工厂。"""
    engine: AsyncEngine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / name}",
        connect_args={"timeout": 30},
    )
    async with engine.begin() as conn:
        await conn.exec_driver_sql("PRAGMA journal_mode=WAL")
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


def _service(
    factory: async_sessionmaker[AsyncSession],
    instance_id: str,
    clock: MutableClock,
    *,
    ttl: float = 30.0,
    heartbeat: float = 5.0,
) -> InstanceLockService:
    """造一个租约服务（参数显式传，不读全局配置）。"""
    return InstanceLockService(
        factory,
        instance_id=instance_id,
        ttl_seconds=ttl,
        heartbeat_seconds=heartbeat,
        clock=clock,
    )


async def _wait_until(predicate: Callable[[], bool], timeout: float = 3.0) -> None:
    """轮询等待条件成立；超时直接失败（比 sleep 固定时间更稳）。"""
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("等待条件超时")
        await asyncio.sleep(0.01)


# ------------------------------------------------------------------ 配置注入


async def test_from_settings_injects_config(tmp_path: Path) -> None:
    """INSTANCE_* 配置原样注入服务；心跳间隔被压到 TTL 的 1/3 以内。

    默认值（TTL 90 / 心跳 20）在单机下不改变现有行为：只有一个实例时
    启动即抢到，下面这条断言保证「注入」不是摆设。
    """
    from agent.config.settings import Settings

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'cfg.db'}")
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        cfg = Settings(
            instance_id="node-2",
            instance_lock_name="env-x",
            instance_lock_ttl_seconds=9,
            instance_heartbeat_seconds=5,
        )
        assert cfg.resolved_instance_id == "node-2"

        service = InstanceLockService.from_settings(factory, cfg)
        assert service.instance_id == "node-2"
        assert service.name == "env-x"
        assert service.ttl_seconds == 9
        assert service.heartbeat_seconds == 3.0  # 5 被压到 9/3

        defaults = Settings(instance_id="")
        assert ":" in defaults.resolved_instance_id  # hostname:pid
        assert Settings.model_fields["instance_lock_enabled"].default is True
    finally:
        await engine.dispose()


# ------------------------------------------------------------------ 抢主


async def test_concurrent_acquire_has_exactly_one_winner(
    tmp_path: Path,
) -> None:
    """两个实例同时抢主：每轮恰好一个赢，库里的 holder 就是赢家。

    连跑 6 轮：第一轮走「行不存在 → INSERT 仲裁」，后面走
    「行已过期 → 条件 UPDATE 仲裁」，两条路径都要覆盖。
    """
    clock = MutableClock()
    async for factory in _make_factory(tmp_path):
        a = _service(factory, "instance-a", clock)
        b = _service(factory, "instance-b", clock)

        for round_no in range(6):
            if round_no:
                # 让上一轮的租约过期，两边重新抢
                clock.advance(31)
            results = await asyncio.gather(a.try_acquire(), b.try_acquire())
            assert sum(results) == 1, f"第 {round_no} 轮抢主结果：{results}"

            row = await a.current()
            assert row is not None
            winner = "instance-a" if results[0] else "instance-b"
            assert row.holder == winner
            # 栅栏号每易主一次 +1
            assert row.fence == round_no + 1


async def test_holder_blocks_other_instance_until_expiry(tmp_path: Path) -> None:
    """持有者在租约内，另一个实例抢不到；库里的心跳时间不被它改写。"""
    clock = MutableClock()
    async for factory in _make_factory(tmp_path, "one.db"):
        a = _service(factory, "instance-a", clock, ttl=30)
        b = _service(factory, "instance-b", clock, ttl=30)

        assert await a.try_acquire() is True
        before = await a.current()
        assert before is not None

        clock.advance(10)  # 还在 30 秒租约内
        assert await b.try_acquire() is False

        after = await a.current()
        assert after is not None
        assert after.holder == "instance-a"
        assert after.heartbeat_at == before.heartbeat_at
        assert after.fence == before.fence


# ------------------------------------------------------------------ 续约 / 过期 / 接管


async def test_renew_extends_lease_and_requires_ownership(tmp_path: Path) -> None:
    """续约把 expires_at 往后推；不是持有者时续约必须失败。"""
    clock = MutableClock()
    async for factory in _make_factory(tmp_path, "renew.db"):
        a = _service(factory, "instance-a", clock, ttl=30)
        b = _service(factory, "instance-b", clock, ttl=30)

        assert await a.try_acquire() is True
        first = await a.current()
        assert first is not None

        clock.advance(20)
        assert await a.renew() is True
        renewed = await a.current()
        assert renewed is not None
        assert renewed.expires_at > first.expires_at
        assert renewed.heartbeat_at > first.heartbeat_at

        # 续约不会换主、也不消耗栅栏号
        assert renewed.holder == "instance-a"
        assert renewed.fence == first.fence

        # 从位续约必须失败（否则两个副本都以为自己是主）
        assert await b.renew() is False


async def test_expired_lease_can_be_taken_over(tmp_path: Path) -> None:
    """持有者停止心跳 → 租约过期 → 另一实例接管，旧持有者续约失败。"""
    clock = MutableClock()
    async for factory in _make_factory(tmp_path, "takeover.db"):
        a = _service(factory, "instance-a", clock, ttl=30)
        b = _service(factory, "instance-b", clock, ttl=30)

        assert await a.try_acquire() is True
        clock.advance(31)  # A 死了，没有任何心跳

        assert await b.try_acquire() is True
        row = await b.current()
        assert row is not None
        assert row.holder == "instance-b"
        assert row.fence == 2  # 易主一次

        # 旧持有者醒来：续约失败、release 也不能把新主的租约按成过期
        assert await a.renew() is False
        assert await a.release() is False
        still = await b.current()
        assert still is not None
        assert still.holder == "instance-b"
        # SQLite 读回来是 naive datetime（库里统一存 UTC），比较前补上时区
        assert still.expires_at.replace(tzinfo=timezone.utc) > clock()


async def test_expired_holder_cannot_renew_itself_back(tmp_path: Path) -> None:
    """租约过期后，原持有者不能靠 renew 悄悄续上 —— 必须重新走抢主（栅栏 +1）。

    只按 holder 匹配的 renew 会掩盖「我已经过期、别人随时能接手」这个窗口：
    两边都以为自己是主，重复派发就回来了。
    """
    clock = MutableClock()
    async for factory in _make_factory(tmp_path, "self-renew.db"):
        a = _service(factory, "instance-a", clock, ttl=30)
        assert await a.try_acquire() is True

        clock.advance(31)
        assert await a.renew() is False
        assert await a.try_acquire() is True
        row = await a.current()
        assert row is not None
        assert row.fence == 2


# ------------------------------------------------------------------ 选主 + 对账


async def test_leader_lease_fails_over_and_runs_recovery_once(
    tmp_path: Path,
) -> None:
    """A 先当选并跑对账；A 停止心跳后 B 接管，对账不会在 A 上重跑。

    这就是「部署两个副本只有一个人收尾半路任务」的直接验证。
    """
    clock = MutableClock()
    async for factory in _make_factory(tmp_path, "failover.db"):
        # 造一个「上个进程留下的 running 任务」，谁当选谁负责收尾
        async with factory() as session:
            session.add(
                Task(
                    id="task_stuck",
                    conversation_id="conv_x",
                    user_id="owner",
                    user_input="半路任务",
                    title="半路任务",
                    status=TaskStatus.RUNNING.value,
                    orchestrator_mode="local",
                )
            )
            await session.commit()

        elected: list[str] = []
        lost: list[str] = []

        def make_callbacks(name: str) -> tuple[Callable[[], Awaitable[None]], Callable[[], Awaitable[None]]]:
            async def on_elected() -> None:
                async with factory() as session:
                    recovered = await TaskService(session).recover_interrupted()
                elected.append(f"{name}:{len(recovered)}")

            async def on_lost() -> None:
                lost.append(name)

            return on_elected, on_lost

        a_elected, a_lost = make_callbacks("a")
        b_elected, b_lost = make_callbacks("b")
        service_a = _service(factory, "instance-a", clock, ttl=0.6, heartbeat=0.2)
        service_b = _service(factory, "instance-b", clock, ttl=0.6, heartbeat=0.2)
        lease_a = LeaderLease(
            service_a,
            on_elected=a_elected,
            on_lost=a_lost,
        )
        lease_b = LeaderLease(
            service_b,
            on_elected=b_elected,
            on_lost=b_lost,
        )

        # 全程不依赖真实 sleep：两条租约都不起后台循环，直接驱动 `tick_once()`。
        # 老版本靠 `_wait_until(lambda: lease_b.is_leader)` 配 heartbeat=0.2s 的真实
        # 时序，机器一有负载就 1/5~1/6 概率假红（REALCHAIN §6 记的就是这个）。
        try:
            await lease_a.tick_once()
            assert lease_a.is_leader is True
            assert elected == ["a:1"], "只有主副本跑对账，且只跑一次"

            await lease_b.tick_once()
            assert lease_b.is_leader is False, "A 还持有时 B 抢不到"

            # A 进程挂掉：不再心跳（不调 tick）、也没有机会主动 release
            clock.advance(1.0)

            await lease_b.tick_once()
            assert lease_b.is_leader is True
            assert elected == ["a:1", "b:0"], (
                "B 接管后对账只会跑一次（任务已被 A 收尾，B 再跑不应有命中）"
            )

            # A 复活后 tick 一次：续约必失败 → 让位回调；绝不重跑对账
            await lease_a.tick_once()
            assert lease_a.is_leader is False
            assert lost == ["a"]
            assert elected == ["a:1", "b:0"], "让位不应触发第二次对账"
        finally:
            await lease_a.stop(release=False)
            await lease_b.stop()

        row = await service_b.current()
        assert row is not None
        assert row.fence == 2
