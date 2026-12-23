"""数据库会话管理：全局一个 engine，按需开 session。

为什么用 async：
    执行器是 WebSocket 长连接，等待 Mac 回传结果时不能阻塞事件循环，
    所以从 ORM 到 API 全链路都用 async。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from agent.config.settings import get_settings
from agent.core.logging import get_logger
from agent.db.models import Base

logger = get_logger(__name__)

_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def get_engine() -> AsyncEngine:
    """懒加载全局 engine。"""
    global _engine
    if _engine is None:
        settings = get_settings()
        settings.ensure_dirs()
        url = settings.db_url
        if url.startswith("sqlite"):
            # check_same_thread=False：SQLite 默认禁止跨线程用同一连接
            # timeout=30：抢不到写锁时最多等 30 秒再报 "database is locked"
            connect_args: dict[str, object] = {"check_same_thread": False, "timeout": 30}
        else:
            connect_args = {}
        _engine = create_async_engine(url, echo=False, connect_args=connect_args)
        logger.info("数据库已连接：%s", make_url(url).render_as_string(hide_password=True))
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    """懒加载全局 session 工厂。expire_on_commit=False：commit 后对象仍可读。"""
    global _session_factory
    if _session_factory is None:
        _session_factory = async_sessionmaker(get_engine(), expire_on_commit=False)
    return _session_factory


async def init_db(*, create_tables: bool = True) -> None:
    """初始化数据库连接设置。

    开发/测试默认使用 create_all 和 SQLite 旧库补列兜底。
    生产环境必须先通过 Alembic 版本门禁，并以 create_tables=False
    调用本函数；生产表结构只能由部署步骤执行 Alembic 迁移。

    顺便把 SQLite 的 PRAGMA 打开：
        WAL        —— 读写不互相阻塞，API 和调度器并发写时不会锁库
        busy_timeout —— 抢不到锁时等待而不是立刻报错
    注意不要用 event.listens_for(engine.sync_engine, "connect") 来做这件事：
    aiosqlite 的 connect 事件拿到的是异步连接对象，cursor() 返回协程，
    写在那里会报 "coroutine 'Connection.cursor' was never awaited"。
    """
    engine = get_engine()
    async with engine.begin() as conn:
        if get_settings().db_url.startswith("sqlite"):
            await conn.exec_driver_sql("PRAGMA journal_mode=WAL")
            await conn.exec_driver_sql("PRAGMA busy_timeout=30000")
        if create_tables:
            await conn.run_sync(Base.metadata.create_all)
            if get_settings().db_url.startswith("sqlite"):
                await _ensure_sqlite_columns(conn)
    logger.info(
        "数据库初始化完成（%s）",
        "ORM create_all" if create_tables else "Alembic 管理表结构",
    )


# 老库补列：create_all 只建缺失的表，**不会给已有表加列**。
# 新版本给 agents 加了 permission_ceiling / active_runs，
# 用户手里的 data/jarvis.db 是 create_all 时代建的，不补列就会在
# 第一次抢并发名额时报「no such column: agents.active_runs」。
# Alembic 仍是正式迁移通道（migrations/versions/c1d2e3f4a5b6），这里只是兜底。
_SQLITE_ADDED_COLUMNS: dict[str, dict[str, str]] = {
    "agents": {
        "permission_ceiling": "JSON NOT NULL DEFAULT '{}'",
        "active_runs": "INTEGER NOT NULL DEFAULT 0",
    },
    "execution_logs": {
        "subtask_id": "VARCHAR(64)",
        "agent_id": "VARCHAR(64)",
    },
    # 阶段 3：设备资料扩展列（老库没跑 Alembic 时兜底）
    "devices": {
        "system_info": "JSON NOT NULL DEFAULT '{}'",
        "agent_ids": "JSON NOT NULL DEFAULT '[]'",
        "permission_ceiling": "JSON NOT NULL DEFAULT '{}'",
        "supports_workspaces": "BOOLEAN NOT NULL DEFAULT 0",
        "active_runs": "JSON NOT NULL DEFAULT '[]'",
    },
    # 阶段 4：记忆来源与遗忘机制
    "memories": {
        "source": "VARCHAR(32) NOT NULL DEFAULT 'explicit'",
        "confidence": "FLOAT NOT NULL DEFAULT 1.0",
        "expires_at": "DATETIME",
        "last_confirmed_at": "DATETIME",
    },
    # 无人值守：任务级租约与预算（Alembic 是正式通道，这里给旧 SQLite 兜底）
    "tasks": {
        "lease_owner": "VARCHAR(128)",
        "lease_expires_at": "DATETIME",
        "retry_count": "INTEGER NOT NULL DEFAULT 0",
        "heartbeat_at": "DATETIME",
    },
    # 终态结果回执：run 实际下发到的设备（老库补列兜底）
    "agent_runs": {
        "device_id": "VARCHAR(64)",
    },
}


async def _ensure_sqlite_columns(conn: Any) -> None:
    """给已有 SQLite 表补上新增列（幂等）。"""
    for table, columns in _SQLITE_ADDED_COLUMNS.items():
        rows = (await conn.exec_driver_sql(f"PRAGMA table_info({table})")).fetchall()
        if not rows:
            continue  # 表还不存在，create_all 已经建好了完整结构
        existing = {str(row[1]) for row in rows}
        for name, ddl in columns.items():
            if name in existing:
                continue
            await conn.exec_driver_sql(
                f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"
            )
            logger.warning("数据库补列：%s.%s", table, name)


async def close_db() -> None:
    """关闭连接池（服务退出时调用）。"""
    global _engine, _session_factory
    if _engine is not None:
        await _engine.dispose()
        _engine = None
        _session_factory = None


async def session_dep() -> AsyncIterator[AsyncSession]:
    """FastAPI 依赖注入用的 session 生成器，每个请求一个 session。"""
    async with get_session_factory()() as session:
        yield session
