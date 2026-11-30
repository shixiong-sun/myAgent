"""数据库会话管理：全局一个 engine，按需开 session。

为什么用 async：
    执行器是 WebSocket 长连接，等待 Mac 回传结果时不能阻塞事件循环，
    所以从 ORM 到 API 全链路都用 async。
"""

from __future__ import annotations

from collections.abc import AsyncIterator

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
        logger.info("数据库已连接：%s", url)
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    """懒加载全局 session 工厂。expire_on_commit=False：commit 后对象仍可读。"""
    global _session_factory
    if _session_factory is None:
        _session_factory = async_sessionmaker(get_engine(), expire_on_commit=False)
    return _session_factory


async def init_db() -> None:
    """建表（幂等）。

    V1 用 create_all 而不是 Alembic：表结构还在快速变化期，
    等结构稳定了再上迁移工具，否则每天都在写迁移脚本。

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
        await conn.run_sync(Base.metadata.create_all)
    logger.info("数据表已就绪")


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
