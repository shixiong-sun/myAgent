"""数据库会话管理：全局一个 engine，按需开 session。

为什么用 async：
    执行器是 WebSocket 长连接，等待 Mac 回传结果时不能阻塞事件循环，
    所以从 ORM 到 API 全链路都用 async。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
from sqlalchemy import text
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


def _run_alembic_stamp_head() -> None:
    """将已由旧版 create_all 补齐的 SQLite 数据库标记为当前迁移头。"""
    command.stamp(_alembic_config(), "head")


async def _sqlite_has_legacy_schema(engine: AsyncEngine) -> tuple[bool, bool]:
    """返回（有应用表、有 Alembic 版本记录）。"""
    async with engine.connect() as conn:
        rows = (
            await conn.exec_driver_sql(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        ).fetchall()
        tables = {str(row[0]) for row in rows}
        has_version = False
        if "alembic_version" in tables:
            version = await conn.scalar(text("SELECT version_num FROM alembic_version LIMIT 1"))
            has_version = bool(version)
        app_tables = tables - {"alembic_version"}
        return bool(app_tables), has_version


async def init_db() -> None:
    """使用 Alembic 管理正式 schema，并兼容旧版 SQLite create_all 数据库。

    - 新 SQLite / PostgreSQL：执行 Alembic upgrade head。
    - 已有 Alembic 版本：只执行后续迁移。
    - 旧 SQLite（有业务表、无版本记录）：create_all 补表、补齐历史新增列后 stamp head。
    - 旧 PostgreSQL（有业务表、无版本记录）：拒绝猜测 schema 版本，避免重复建表或漏列。
    - SQLite 内存库：保留 create_all，供隔离测试使用。
    """
    engine = get_engine()
    settings = get_settings()
    is_sqlite = engine.dialect.name == "sqlite"

    if is_sqlite:
        async with engine.begin() as conn:
            await conn.exec_driver_sql("PRAGMA journal_mode=WAL")
            await conn.exec_driver_sql("PRAGMA busy_timeout=30000")

        if ":memory:" in settings.db_url:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            logger.info("内存数据库表结构已就绪（测试模式）")
            return

        has_app_tables, has_version = await _sqlite_has_legacy_schema(engine)
        if has_app_tables and not has_version:
            # 旧版 create_all 数据库没有迁移版本；先按当前模型补表，再补迁移中新增的列。
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
                await _ensure_sqlite_columns(conn)
            await asyncio.to_thread(_run_alembic_stamp_head)
            logger.warning("旧 SQLite schema 已补齐并登记 Alembic head")
        else:
            await asyncio.to_thread(_run_alembic_upgrade)
    else:
        async with engine.connect() as conn:
            version_table = await conn.scalar(text("SELECT to_regclass('alembic_version')"))
            has_app_tables = await conn.scalar(
                text(
                    "SELECT EXISTS (SELECT 1 FROM information_schema.tables "
                    "WHERE table_schema = current_schema() AND table_name <> 'alembic_version')"
                )
            )
            version = None
            if version_table:
                version = await conn.scalar(text("SELECT version_num FROM alembic_version LIMIT 1"))
        if has_app_tables and not version:
            raise RuntimeError(
                "检测到旧 PostgreSQL 数据库没有有效 alembic_version。"
                "为避免重复建表或漏列，服务已停止；请先备份数据库并完成一次性 schema adoption。"
            )
        await asyncio.to_thread(_run_alembic_upgrade)

    logger.info("Alembic 数据库迁移已完成")


# 老库补列：create_all 只建缺失的表，**不会给已有表加列**。
# 新版本给 agents 加了 permission_ceiling / active_runs，
# 用户手里的 data/jarvis.db 是 create_all 时代建的，不补列就会在
# 第一次抢并发名额时报「no such column: agents.active_runs」。
# Alembic 仍是正式迁移通道（migrations/versions/c1d2e3f4a5b6），这里只是兜底。
_SQLITE_ADDED_COLUMNS: dict[str, dict[str, str]] = {
    "tasks": {
        "orchestrator_mode": "VARCHAR(16) NOT NULL DEFAULT 'agents'",
        "aggregate": "JSON",
        "result_summary": "TEXT",
        "working_directory": "VARCHAR(1024)",
    },
    "agents": {
        "permission_ceiling": "JSON NOT NULL DEFAULT '{}'",
        "active_runs": "INTEGER NOT NULL DEFAULT 0",
    },
    "execution_logs": {
        "kind": "VARCHAR(32) NOT NULL DEFAULT 'log'",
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
