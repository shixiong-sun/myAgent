"""生产数据库迁移状态门禁测试。"""

from __future__ import annotations

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine

from agent.config.settings import PROJECT_ROOT
from agent.db.migration_readiness import _migration_status_from_connection


def _script_directory() -> ScriptDirectory:
    return ScriptDirectory.from_config(Config(str(PROJECT_ROOT / "alembic.ini")))


def _set_revisions(connection, revisions: list[str]) -> None:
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
