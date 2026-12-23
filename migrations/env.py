"""Alembic 环境配置：连接串与表结构都从项目自身取，不在这里写死。

为什么这么写：
    1. 连接串统一走 agent.config.settings（和运行时完全一致），
       `.env` 改一次，迁移和 API 同时生效，不会出现「迁移连 A 库、服务连 B 库」；
    2. target_metadata 指向项目的 Base.metadata —— 这样 `alembic revision
       --autogenerate` 才能对比出差异；
    3. 用 async 引擎跑迁移（SQLite 是 aiosqlite，PostgreSQL 是 asyncpg），
       与业务代码同一条驱动路径，少一类「本地能跑、线上报错」的差异。
"""

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from agent.config.settings import get_settings
from agent.db.models import Base

# Alembic 的 Config 对象（读 alembic.ini）
config = context.config

# 把 ini 里的日志配置接上（迁移日志也能按项目风格输出）
if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

# 表结构的唯一真理来源
target_metadata = Base.metadata

# 连接串：优先用环境变量 DATABASE_URL，其次 .env，最后默认 data/jarvis.db
config.set_main_option("sqlalchemy.url", get_settings().db_url)


def run_migrations_offline() -> None:
    """离线模式：只生成 SQL，不连库（CI 里产出迁移脚本用）。"""
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    """在给定连接上执行迁移（由 async 引擎 run_sync 调进来）。"""
    context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """建一个 async 引擎，把迁移跑完再关闭。"""
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    """在线模式：真正连库执行。"""
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
