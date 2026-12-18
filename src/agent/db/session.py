"""数据库会话管理：全局一个 engine，按需开 session。

为什么用 async：
    执行器是 WebSocket 长连接，等待 Mac 回传结果时不能阻塞事件循环，
    所以从 ORM 到 API 全链路都用 async。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

from alembic import command
from alembic.config import Config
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


def _alembic_config() -> Config:
    """定位项目根目录并构造 Alembic 配置。"""
    candidates = (Path.cwd(), Path(__file__).resolve().parents[3])
    for root in candidates:
        ini = root / "alembic.ini"
        if ini.is_file() and (root / "migrations").is_dir():
            return Config(str(ini))
    raise RuntimeError("找不到 alembic.ini / migrations；生产镜像必须包含迁移文件")


def _run_alembic_upgrade() -> None:
    """在独立线程中运行 Alembic upgrade，避免在 FastAPI 事件循环里调用 asyncio.run。"""
    command.upgrade(_alembic_config(), "head")


async def init_db() -> None:
    """使用 Alembic 作为正式 schema 的唯一迁移入口。

    文件型 SQLite 兼容旧版 create_all 数据库：迁移脚本本身具备表、列和索引存在性检查，
    因此可以从没有 alembic_version 的旧库安全补迁移；内存 SQLite 仅用于测试，仍使用 create_all。
    """
    engine = get_engine()
    settings = get_settings()

    if engine.dialect.name == "sqlite":
        async with engine.begin() as conn:
            await conn.exec_driver_sql("PRAGMA journal_mode=WAL")
            await conn.exec_driver_sql("PRAGMA busy_timeout=30000")
        if ":memory:" in settings.db_url:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            logger.info("内存数据库表结构已就绪（测试模式）")
            return

    await asyncio.to_thread(_run_alembic_upgrade)
    logger.info("Alembic 数据库迁移已完成")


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
