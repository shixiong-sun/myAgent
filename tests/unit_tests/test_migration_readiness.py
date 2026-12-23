"""生产数据库迁移状态门禁测试。"""

from __future__ import annotations

from unittest.mock import AsyncMock, Mock

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

from agent.api import main as api_main
from agent.config.settings import PROJECT_ROOT, Settings
from agent.db import migration_readiness
from agent.db import session as db_session
from agent.db.migration_readiness import _migration_status_from_connection


def _script_directory() -> ScriptDirectory:
    return ScriptDirectory.from_config(Config(str(PROJECT_ROOT / "alembic.ini")))


def _set_revisions(connection: Connection, revisions: list[str]) -> None:
    connection.exec_driver_sql(
        "CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)"
    )
    for revision in revisions:
        connection.exec_driver_sql(
            "INSERT INTO alembic_version (version_num) VALUES (?)",
            (revision,),
        )


def test_missing_alembic_version_table_is_not_ready() -> None:
    engine = create_engine("sqlite://")
    try:
        with engine.connect() as connection:
            status = _migration_status_from_connection(connection)
        assert status["ok"] is False
        assert status["status"] == "missing"
        assert status["current"] == []
        assert status["expected"] == sorted(_script_directory().get_heads())
    finally:
        engine.dispose()


def test_empty_alembic_version_table_is_not_ready() -> None:
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as connection:
            _set_revisions(connection, [])
            status = _migration_status_from_connection(connection)
        assert status["ok"] is False
        assert status["status"] == "empty"
    finally:
        engine.dispose()


def test_database_at_all_migration_heads_is_ready() -> None:
    engine = create_engine("sqlite://")
    try:
        heads = sorted(_script_directory().get_heads())
        with engine.begin() as connection:
            _set_revisions(connection, heads)
            status = _migration_status_from_connection(connection)
        assert status["ok"] is True
        assert status["status"] == "current"
        assert status["current"] == heads
        assert status["expected"] == heads
    finally:
        engine.dispose()


def test_valid_but_old_revision_is_not_ready() -> None:
    scripts = _script_directory()
    heads = set(scripts.get_heads())
    old_revision = next(
        revision.revision
        for revision in scripts.walk_revisions()
        if revision.revision not in heads
    )
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as connection:
            _set_revisions(connection, [old_revision])
            status = _migration_status_from_connection(connection)
        assert status["ok"] is False
        assert status["status"] == "out_of_date"
        assert status["current"] == [old_revision]
    finally:
        engine.dispose()


def test_unknown_revision_is_not_ready() -> None:
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as connection:
            _set_revisions(connection, ["unknown_revision"])
            status = _migration_status_from_connection(connection)
        assert status["ok"] is False
        assert status["status"] == "unknown_revision"
    finally:
        engine.dispose()

@pytest.mark.anyio
async def test_init_db_can_skip_orm_schema_creation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """生产模式只设置连接参数，不得用 create_all 偷偷创建业务表。"""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    settings = Settings(database_url="sqlite+aiosqlite:///:memory:")
    monkeypatch.setattr(db_session, "get_engine", lambda: engine)
    monkeypatch.setattr(
        db_session,
        "get_settings",
        lambda: settings,
    )
    try:
        await db_session.init_db(create_tables=False)
        async with engine.connect() as connection:
            tables = await connection.run_sync(
                lambda sync_connection: inspect(sync_connection).get_table_names()
            )
        assert tables == []
    finally:
        await engine.dispose()



@pytest.mark.anyio
async def test_production_startup_checks_migrations_before_init_db(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """未迁移的生产数据库必须在 init_db/create_all 之前拒绝启动。"""
    settings = Settings(
        app_env="production",
        deepseek_model="test-model",
        database_url="sqlite+aiosqlite:///:memory:",
        api_token="api-token-for-tests-123456",
        device_token="device-token-for-tests-123456",
        notify_channel="log",
    )
    monkeypatch.setattr(api_main, "get_settings", lambda: settings)
    monkeypatch.setattr(api_main, "setup_logging", Mock())
    init_db = AsyncMock()
    monkeypatch.setattr(api_main, "init_db", init_db)

    async def reject_unmigrated_database() -> dict[str, object]:
        raise RuntimeError("migration gate rejected startup")

    monkeypatch.setattr(
        api_main,
        "require_current_migrations",
        reject_unmigrated_database,
    )

    with pytest.raises(RuntimeError, match="migration gate rejected startup"):
        async with api_main.lifespan(api_main.create_app()):
            pytest.fail("production startup must not reach the lifespan yield")

    init_db.assert_not_awaited()



@pytest.mark.anyio
async def test_health_returns_503_when_production_migrations_are_not_current(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """生产运行期间迁移状态失效时，/health 必须退出健康状态。"""
    settings = Settings(
        app_env="production",
        deepseek_model="test-model",
        database_url="sqlite+aiosqlite:///:memory:",
        api_token="api-token-for-tests-123456",
        device_token="device-token-for-tests-123456",
        notify_channel="log",
    )
    monkeypatch.setattr(api_main, "get_settings", lambda: settings)
    monkeypatch.setattr(
        api_main,
        "get_migration_status",
        AsyncMock(
            return_value={
                "ok": False,
                "status": "out_of_date",
                "current": ["old_revision"],
                "expected": ["current_revision"],
            }
        ),
    )
    # 调度指标不可用不应阻止我们验证迁移门禁的 HTTP 状态码。
    monkeypatch.setattr(
        db_session,
        "get_session_factory",
        Mock(side_effect=RuntimeError("database metrics unavailable")),
    )

    app = api_main.create_app()
    health_endpoint = next(
        route.endpoint
        for route in app.routes
        if getattr(route, "path", None) == "/health"
    )
    response = await health_endpoint()

    assert response.status_code == 503
    assert response.body



@pytest.mark.anyio
async def test_missing_alembic_deployment_files_are_configuration_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """缺少 alembic.ini 或 migrations 时，不能误报为数据库 unavailable。"""
    monkeypatch.setattr(
        migration_readiness,
        "_load_script_directory",
        Mock(side_effect=FileNotFoundError("migrations directory missing")),
    )

    status = await migration_readiness.get_migration_status(engine=Mock())

    assert status["ok"] is False
    assert status["status"] == "configuration_error"
    assert status["error"] == "FileNotFoundError"

@pytest.mark.anyio
@pytest.mark.parametrize(
    ("status_name", "current", "expected", "remediation"),
    [
        (
            "out_of_date",
            ["old_revision"],
            ["head_revision"],
            "alembic upgrade head",
        ),
        (
            "configuration_error",
            [],
            [],
            "修复 alembic.ini / migrations 部署文件",
        ),
    ],
)
async def test_require_current_migrations_reports_failure_actionably(
    monkeypatch: pytest.MonkeyPatch,
    status_name: str,
    current: list[str],
    expected: list[str],
    remediation: str,
) -> None:
    """启动门禁失败时保留状态、版本信息和对应处置建议。"""
    monkeypatch.setattr(
        migration_readiness,
        "get_migration_status",
        AsyncMock(
            return_value={
                "ok": False,
                "status": status_name,
                "current": current,
                "expected": expected,
            }
        ),
    )

    with pytest.raises(RuntimeError) as exc_info:
        await migration_readiness.require_current_migrations()

    message = str(exc_info.value)
    assert f"status={status_name}" in message
    assert f"current={current}" in message
    assert f"expected={expected}" in message
    assert remediation in message
    assert "create_all" in message

