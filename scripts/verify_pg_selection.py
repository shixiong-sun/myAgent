#!/usr/bin/env python3
r"""在真实 PostgreSQL 上验证条件 UPDATE 选主语义。

这是验证 PostgreSQL READ COMMITTED 行锁与 WHERE 重评估语义的运维验收脚本，
不是 pytest 单测。脚本会复用产品的 ``InstanceLockService.try_acquire()``，
观察两个或三个并发事务争抢同一条已过期租约时，是否只有一个事务拿到 rowcount=1。

用法：
    DATABASE_URL='postgresql+asyncpg://user@127.0.0.1:55432/dbname' \\
        uv run python scripts/verify_pg_selection.py
    uv run python scripts/verify_pg_selection.py \\
        --dsn 'postgresql+asyncpg://user@127.0.0.1:55432/dbname'

前置条件：
    - PostgreSQL 已在本机 55432 端口监听，连接串中的库已经存在。
    - 连接用户有权 CREATE SCHEMA 和 DROP SCHEMA。
    - 脚本只操作本次运行创建的独立 schema，结束时将其 CASCADE 删除；
      不会创建、修改或删除 public schema 下的业务表。

退出码 0 表示全部语义断言通过；断言失败或数据库异常均返回非 0。
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from time import perf_counter
from typing import Any

from sqlalchemy import Connection, event
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.schema import CreateSchema, DropSchema

from agent.config.settings import get_settings
from agent.core.utils import utcnow
from agent.db.models import InstanceLock
from agent.services.instance_lock import InstanceLockService

LOCK_NAME = "verify-pg-selection"
TTL_SECONDS = 30.0


class VerificationError(RuntimeError):
    """表示 PG 选主语义的一项验收断言失败。"""


@dataclass(frozen=True)
class AttemptResult:
    """一次 ``try_acquire()`` 的可观测结果。"""

    instance_id: str
    acquired: bool
    elapsed_ms: float


@dataclass(frozen=True)
class LockSnapshot:
    """隔离 schema 中锁行的关键字段。"""

    holder: str
    fence: int
    expires_at: datetime


class RowcountRecorder:
    """记录产品代码实际执行的租约 UPDATE 的 DBAPI rowcount。"""

    def __init__(self) -> None:
        """初始化空记录。"""
        self._values: list[int] = []

    def clear(self) -> None:
        """清空上一轮记录。"""
        self._values.clear()

    def record(self, rowcount: int) -> None:
        """记录一条 UPDATE rowcount。"""
        self._values.append(rowcount)

    def snapshot(self) -> tuple[int, ...]:
        """返回当前 rowcount 快照。"""
        return tuple(self._values)


def _check(condition: bool, message: str, actual: str) -> None:
    """断言验收条件，失败时附带实际值。"""
    if not condition:
        raise VerificationError(f"{message}；实际值：{actual}")


def _resolve_dsn(cli_dsn: str | None) -> str:
    """按 --dsn、DATABASE_URL、项目配置的顺序解析 PostgreSQL 连接串。"""
    dsn = cli_dsn or os.getenv("DATABASE_URL") or get_settings().db_url
    url = make_url(dsn)
    if url.drivername != "postgresql+asyncpg":
        raise SystemExit(
            "需要 postgresql+asyncpg 连接串；"
            f"实际 driver={url.drivername!r}。请通过 --dsn 或 DATABASE_URL 指定。"
        )
    if not url.database:
        raise SystemExit("PostgreSQL 连接串缺少数据库名")
    return dsn


def _make_schema_name() -> str:
    """生成只在本次运行使用的安全 schema 名。"""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
    return f"verify_pg_{stamp}_{os.getpid()}"


def _create_instance_lock_table(connection: Connection) -> None:
    """只创建 InstanceLock 对应的表及其索引。"""
    InstanceLock.__table__.create(connection, checkfirst=False)


def _install_rowcount_recorder(engine: AsyncEngine) -> RowcountRecorder:
    """旁路观察产品 UPDATE 的 rowcount，不替代产品 SQL。"""
    recorder = RowcountRecorder()

    @event.listens_for(engine.sync_engine, "after_cursor_execute")
    def _capture_rowcount(
        dbapi_connection: Any,
        cursor: Any,
        statement: str,
        parameters: Any,
        execution_context: Any,
        executemany: bool,
    ) -> None:
        normalized = " ".join(statement.upper().split())
        if normalized.startswith("UPDATE INSTANCE_LOCKS ") and "FENCE" in normalized:
            recorder.record(int(getattr(cursor, "rowcount", 0) or 0))

    return recorder


async def _set_lock_state(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    holder: str,
    fence: int,
    expires_at: datetime,
    moment: datetime,
) -> None:
    """把隔离 schema 中的唯一锁行设置成指定状态。"""
    async with session_factory() as session:
        row = await session.get(InstanceLock, LOCK_NAME)
        if row is None:
            session.add(
                InstanceLock(
                    name=LOCK_NAME,
                    holder=holder,
                    acquired_at=moment,
                    heartbeat_at=moment,
                    expires_at=expires_at,
                    fence=fence,
                )
            )
        else:
            row.holder = holder
            row.acquired_at = moment
            row.heartbeat_at = moment
            row.expires_at = expires_at
            row.fence = fence
        await session.commit()


async def _read_lock(
    session_factory: async_sessionmaker[AsyncSession],
) -> LockSnapshot:
    """读取当前锁行，供 holder/fence 验收。"""
    async with session_factory() as session:
        row = await session.get(InstanceLock, LOCK_NAME)
        if row is None:
            raise VerificationError("隔离 schema 中找不到 instance_locks 验收行")
        return LockSnapshot(
            holder=row.holder,
            fence=row.fence,
            expires_at=row.expires_at,
        )


async def _attempt_concurrently(
    services: list[InstanceLockService],
    moment: datetime,
) -> list[AttemptResult]:
    """用启动门闸让所有 try_acquire 同时放行，再等待全部事务结束。"""
    ready = asyncio.Event()
    gate = asyncio.Event()
    ready_count = 0

    async def attempt(service: InstanceLockService) -> AttemptResult:
        nonlocal ready_count
        ready_count += 1
        if ready_count == len(services):
            ready.set()
        await gate.wait()
        started = perf_counter()
        acquired = await service.try_acquire(now=moment)
        elapsed_ms = (perf_counter() - started) * 1000
        return AttemptResult(
            instance_id=service.instance_id,
            acquired=acquired,
            elapsed_ms=elapsed_ms,
        )

    tasks = [
        asyncio.create_task(
            attempt(service),
            name=f"verify-pg-{service.instance_id}",
        )
        for service in services
    ]
    await ready.wait()
    gate.set()
    return await asyncio.gather(*tasks)


def _make_services(
    session_factory: async_sessionmaker[AsyncSession],
    round_name: str,
    count: int,
) -> list[InstanceLockService]:
    """为同一轮创建彼此独立的 InstanceLockService。"""
    return [
        InstanceLockService(
            session_factory,
            instance_id=f"verify-{round_name}-{index}",
            name=LOCK_NAME,
            ttl_seconds=TTL_SECONDS,
            heartbeat_seconds=TTL_SECONDS / 3,
        )
        for index in range(1, count + 1)
    ]


def _single_winner(results: list[AttemptResult], label: str) -> AttemptResult:
    """断言恰好一个实例抢到，并返回赢家。"""
    winners = [result for result in results if result.acquired]
    actual = ", ".join(
        f"{result.instance_id}: acquired={result.acquired}" for result in results
    )
    _check(len(winners) == 1, f"{label}必须恰好一个赢家", actual)
    return winners[0]


def _check_expired_rowcounts(
    rowcounts: tuple[int, ...],
    attempt_count: int,
    label: str,
) -> None:
    """断言已过期行的并发 UPDATE 恰好产生一个 1。"""
    actual = repr(rowcounts)
    _check(
        len(rowcounts) == attempt_count,
        f"{label}应记录 {attempt_count} 次产品 UPDATE",
        actual,
    )
    _check(
        all(rowcount in {0, 1} for rowcount in rowcounts),
        f"{label}rowcount 异常",
        actual,
    )
    _check(
        rowcounts.count(1) == 1,
        f"{label}必须恰好一次 rowcount=1",
        actual,
    )


def _print_attempts(
    label: str,
    results: list[AttemptResult],
    rowcounts: tuple[int, ...],
) -> None:
    """打印并发结果、rowcount 与每个事务耗时。"""
    details = ", ".join(
        f"{result.instance_id}: acquired={result.acquired}, {result.elapsed_ms:.2f}ms"
        for result in results
    )
    print(f"{label}：{details}；产品 UPDATE rowcount 实测={list(rowcounts)}")


async def _verify_expired_round(
    session_factory: async_sessionmaker[AsyncSession],
    recorder: RowcountRecorder,
    *,
    round_name: str,
    attempt_count: int,
) -> None:
    """验证一条已过期租约在 N 路并发下只有一个赢家。"""
    reset_moment = utcnow()
    await _set_lock_state(
        session_factory,
        holder="seed-holder",
        fence=1,
        expires_at=reset_moment - timedelta(seconds=10),
        moment=reset_moment - timedelta(seconds=10),
    )
    before = await _read_lock(session_factory)
    print(
        f"{round_name} 初始行：holder={before.holder}, fence={before.fence}, "
        f"expires_at={before.expires_at.isoformat()}（已过期 10s）"
    )

    services = _make_services(session_factory, round_name, attempt_count)
    recorder.clear()
    results = await _attempt_concurrently(services, utcnow())
    rowcounts = recorder.snapshot()
    _print_attempts(f"{round_name} {attempt_count} 路并发", results, rowcounts)

    winner = _single_winner(results, round_name)
    _check_expired_rowcounts(rowcounts, attempt_count, round_name)
    after = await _read_lock(session_factory)
    _check(
        after.holder == winner.instance_id,
        f"{round_name}数据库 holder 必须等于赢家",
        f"holder={after.holder!r}, winner={winner.instance_id!r}",
    )
    _check(
        after.fence == 2,
        f"{round_name}fence 必须只从 1 增加到 2",
        f"fence={after.fence}",
    )
    print(
        f"{round_name} 通过：winner={winner.instance_id}, holder={after.holder}, "
        f"fence={after.fence}, rowcount={list(rowcounts)}"
    )


async def _verify_unexpired_control(
    session_factory: async_sessionmaker[AsyncSession],
    recorder: RowcountRecorder,
) -> None:
    """验证未过期租约会让两个并发尝试都返回 False。"""
    control_moment = utcnow()
    await _set_lock_state(
        session_factory,
        holder="preexisting-holder",
        fence=7,
        expires_at=control_moment + timedelta(seconds=60),
        moment=control_moment,
    )
    before = await _read_lock(session_factory)
    print(
        f"反向对照初始行：holder={before.holder}, fence={before.fence}, "
        f"expires_at={before.expires_at.isoformat()}（未过期）"
    )

    services = _make_services(session_factory, "control", 2)
    recorder.clear()
    results = await _attempt_concurrently(services, control_moment)
    rowcounts = recorder.snapshot()
    _print_attempts("反向对照 2 路并发", results, rowcounts)

    actual = ", ".join(
        f"{result.instance_id}: acquired={result.acquired}" for result in results
    )
    _check(
        all(not result.acquired for result in results),
        "未过期租约下两个并发尝试必须全部返回 False",
        actual,
    )
    _check(
        len(rowcounts) == 2 and all(rowcount == 0 for rowcount in rowcounts),
        "未过期租约下两次产品 UPDATE 的 rowcount 必须都为 0",
        repr(rowcounts),
    )
    after = await _read_lock(session_factory)
    _check(
        after.holder == before.holder and after.fence == before.fence,
        "未过期租约的 holder/fence 不得被失败尝试修改",
        f"before=(holder={before.holder!r}, fence={before.fence}), "
        f"after=(holder={after.holder!r}, fence={after.fence})",
    )
    print(
        f"反向对照通过：两个尝试均为 False, holder={after.holder}, "
        f"fence={after.fence}, rowcount={list(rowcounts)}"
    )


async def _run(dsn: str) -> None:
    """创建隔离 schema，执行全部 PG 选主语义验收。"""
    schema_name = _make_schema_name()
    engine = create_async_engine(
        dsn,
        connect_args={"server_settings": {"search_path": schema_name}},
    )
    recorder = _install_rowcount_recorder(engine)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    schema_created = False

    try:
        async with engine.begin() as connection:
            await connection.execute(CreateSchema(schema_name))
            schema_created = True
            await connection.run_sync(_create_instance_lock_table)
            current_schema = (
                await connection.exec_driver_sql("SELECT current_schema()")
            ).scalar_one()
        _check(
            current_schema == schema_name,
            "产品表必须建立在隔离 schema 中",
            f"current_schema={current_schema!r}, expected={schema_name!r}",
        )
        print(f"隔离 schema 已创建：{schema_name}")

        # 这里验的是 PostgreSQL 对产品条件 UPDATE 的并发语义，不是 SQLite 单测。
        # 两个 service 由同一个连接池提供各自 session/连接，启动门闸确保同时发起。
        await _verify_expired_round(
            session_factory,
            recorder,
            round_name="第一轮",
            attempt_count=2,
        )
        await _verify_expired_round(
            session_factory,
            recorder,
            round_name="第二轮",
            attempt_count=3,
        )
        await _verify_unexpired_control(session_factory, recorder)
        print("验证成功：PostgreSQL 条件 UPDATE 的并发选主语义符合预期")
    finally:
        if schema_created:
            async with engine.begin() as connection:
                await connection.execute(
                    DropSchema(schema_name, cascade=True, if_exists=True)
                )
            print(f"隔离 schema 已删除：{schema_name}")
        await engine.dispose()


def main() -> None:
    """解析参数并运行 PostgreSQL 选主语义验收。"""
    parser = argparse.ArgumentParser(
        description="在真实 PostgreSQL 上验证 InstanceLockService 的条件 UPDATE 选主语义"
    )
    parser.add_argument(
        "--dsn",
        help="postgresql+asyncpg 连接串；未提供时读 DATABASE_URL 或项目配置",
    )
    args = parser.parse_args()
    dsn = _resolve_dsn(args.dsn)
    try:
        asyncio.run(_run(dsn))
    except VerificationError as error:
        print(f"验证失败：{error}", file=sys.stderr)
        raise SystemExit(1) from error


if __name__ == "__main__":
    main()
