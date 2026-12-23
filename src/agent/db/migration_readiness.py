"""生产环境数据库迁移状态检查。

Alembic 是生产数据库结构的唯一权威来源。不能用 ORM create_all
把缺失的迁移伪装成健康数据库。
"""

from __future__ import annotations

from functools import lru_cache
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


@lru_cache(maxsize=1)
def _load_script_directory() -> ScriptDirectory:
    """加载仓库迁移脚本；配置或目录缺失属于部署配置错误。"""
    config_path = PROJECT_ROOT / "alembic.ini"
    migrations_path = PROJECT_ROOT / "migrations"
    if not config_path.is_file() or not migrations_path.is_dir():
        raise FileNotFoundError(
            f"Alembic 配置缺失：config={config_path.is_file()}，"
            f"migrations={migrations_path.is_dir()}"
        )
    return ScriptDirectory.from_config(Config(str(config_path)))


def _migration_status_from_connection(
    connection: Connection,
    scripts: ScriptDirectory | None = None,
) -> dict[str, Any]:
    """在同步 SQLAlchemy 连接上比较数据库版本与仓库迁移头。"""
    scripts = scripts or _load_script_directory()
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
    try:
        scripts = _load_script_directory()
        expected = sorted(scripts.get_heads())
        if not expected:
            return {
                "ok": False,
                "status": "configuration_error",
                "current": [],
                "expected": [],
            }
    except Exception as exc:  # noqa: BLE001
        logger.exception("Alembic 迁移配置加载失败")
        return {
            "ok": False,
            "status": "configuration_error",
            "current": [],
            "expected": [],
            "error": type(exc).__name__,
        }

    try:
        selected_engine = engine or get_engine()
        async with selected_engine.connect() as connection:
            return await connection.run_sync(
                lambda sync_connection: _migration_status_from_connection(
                    sync_connection, scripts
                )
            )
    except Exception as exc:  # noqa: BLE001 - 健康检查需给出明确的不可用状态
        logger.exception("数据库迁移状态检查失败")
        return {
            "ok": False,
            "status": "unavailable",
            "current": [],
            "expected": expected,
            "error": type(exc).__name__,
        }


async def require_current_migrations() -> dict[str, Any]:
    """生产启动门禁：数据库必须已经迁移到当前代码的全部 Alembic heads。"""
    status = await get_migration_status()
    if not status["ok"]:
        remediation = (
            "请修复 alembic.ini / migrations 部署文件。"
            if status["status"] == "configuration_error"
            else "请先备份数据库，再执行 alembic upgrade head。"
        )
        message = (
            "生产数据库迁移检查未通过，拒绝启动 API："
            f"status={status['status']}，current={status['current']}，"
            f"expected={status['expected']}。"
            f"{remediation}"
            "不要依赖应用启动时的 create_all 自动补表。"
        )
        raise RuntimeError(message)
    return status
