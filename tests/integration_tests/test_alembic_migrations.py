"""Alembic 必须能初始化新库，也必须接管旧版 create_all 数据库。"""

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from agent.config.settings import get_settings
from agent.db.models import Base
from agent.db import session as db_session


async def _run_migrations(monkeypatch: pytest.MonkeyPatch, database_url: str) -> str:
    engine = create_async_engine(database_url)
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("APP_ENV", "test")
    cache_clear = getattr(get_settings, "cache_clear", None)
    if callable(cache_clear):
        cache_clear()
    monkeypatch.setattr(db_session, "get_engine", lambda: engine)
    monkeypatch.setattr(db_session, "get_settings", lambda: type("Settings", (), {"db_url": database_url})())
    try:
        await db_session.init_db()
        await db_session.init_db()  # 第二次启动必须是 no-op，不得重复建表/加列。
        async with engine.connect() as conn:
            version = await conn.scalar(text("SELECT version_num FROM alembic_version LIMIT 1"))
        assert version
        return str(version)
    finally:
        await engine.dispose()
        if callable(cache_clear):
            cache_clear()


@pytest.mark.anyio
async def test_alembic_initializes_new_sqlite_database(tmp_path, monkeypatch) -> None:
    database_url = f"sqlite+aiosqlite:///{tmp_path / 'fresh.db'}"
    version = await _run_migrations(monkeypatch, database_url)
    assert version == "f6a7b8c9d0e1"


@pytest.mark.anyio
async def test_alembic_adopts_legacy_create_all_database(tmp_path, monkeypatch) -> None:
    database_url = f"sqlite+aiosqlite:///{tmp_path / 'legacy.db'}"
    engine = create_async_engine(database_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await engine.dispose()

    version = await _run_migrations(monkeypatch, database_url)
    assert version == "f6a7b8c9d0e1"
