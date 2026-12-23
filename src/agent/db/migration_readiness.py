"""生产环境数据库迁移状态检查。

Alembic 是生产数据库结构的唯一权威来源。不能用 ORM create_all
把缺失的迁移伪装成健康数据库。
"""

from __future__ import annotations

from typing import Any

from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import inspect
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine

from agent.config.settings import PROJECT_ROOT
from agent.core.logging import get_logger
from agent.db.session import get_engine

logger = get_logger(__name__)


def _migration_status_from_connection(connection: Connection) -> dict[str, Any]:
    """在同步 SQLAlchemy 连接上比较数据库版本与仓库迁移头。"""
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    scripts = ScriptDirectory.from_config(config)
    expected = sorted(scripts.get_heads())
    if not expected:
        return {
            "ok": False,
            "status": "configuration_error",
            "current": [],
            "expected": [],
        }

    has_version_table = inspect(connection).has_table("alembic_version")
    current = sorted(MigrationContext.configure(connection).get_current_heads())

    unknown_revisions: list[str] = []
    for revision in current:
        try:
            known_revision = scripts.get_revision(revision)
        except Exception:  # noqa: BLE001 - Alembic 对未知 revision 可能抛 ResolutionError
            known_revision = None
        if known_revision is None:
            unknown_revisions.append(revision)

    if not has_version_table:
        status = "missing"
    elif not current:
        status = "empty"
    elif unknown_revisions:
        status = "unknown_revision"
    elif current != expected:
        status = "out_of_date"
    else:
        status = "current"

    return {
        "ok": status == "current",
        "status": status,
        "current": current,
        "expected": expected,
    }


async def get_migration_status(
    engine: AsyncEngine | None = None,
) -> dict[str, Any]:
    """读取数据库 Alembic 版本；异常时返回不可用状态，不掩盖错误。"""
    selected_engine = engine or get_engine()
    try:
        async with selected_engine.connect() as connection:
            return await connection.run_sync(_migration_status_from_connection)
    except Exception as exc:  # noqa: BLE001 - 健康检查需给出明确的不可用状态
        logger.exception("数据库迁移状态检查失败")
        return {
            "ok": False,
            "status": "unavailable",
            "current": [],
            "expected": [],
            "error": type(exc).__name__,
        }


async def require_current_migrations() -> dict[str, Any]:
    """生产启动门禁：数据库必须已经迁移到当前代码的全部 Alembic heads。"""
    status = await get_migration_status()
    if not status["ok"]:
        raise RuntimeError(
            "生产数据库迁移检查未通过，拒绝启动 API："
            f"status={status['status']}，current={status['current']}，"
            f"expected={status['expected']}。"
            "请先备份数据库，再执行 alembic upgrade head；"
            "不要依赖应用启动时的 create_all 自动补表。"
        )
    return status
