"""D7 第三轮：6 种迁移状态分类 + require_current_migrations 拒绝启动消息验证。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import warnings
from pathlib import Path

REPO = Path("/Users/sunchangpeng/myAgent-pr21")
OUT = Path("/Users/sunchangpeng/.hermes/cache/scratch/pr21/round3/probes/d7")
sys.path.insert(0, str(REPO / "src"))

os.environ["APP_ENV"] = "production"
os.environ.setdefault("API_TOKEN", "a" * 32)
os.environ.setdefault("DEVICE_TOKEN", "b" * 32)
os.environ.setdefault("NOTIFY_CHANNEL", "log")

import logging  # noqa: E402

logging.disable(logging.CRITICAL)  # 关闭 logger.exception 的 traceback 噪声（预期路径）
import agent.db.migration_readiness as mr  # noqa: E402
from agent.config.settings import get_settings  # noqa: E402
from agent.db import session as db_session  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402


def make_tree(name: str, *, ini: bool, migrations: bool) -> Path:
    base = Path(tempfile.mkdtemp(prefix=f"pr21-d7-{name}-"))
    if ini:
        shutil.copy2(REPO / "alembic.ini", base / "alembic.ini")
    if migrations:
        (base / "migrations").mkdir()
        shutil.copy2(REPO / "migrations/env.py", base / "migrations/env.py")
        shutil.copy2(REPO / "migrations/script.py.mako", base / "migrations/script.py.mako")
        (base / "migrations/versions").mkdir()
        for f in (REPO / "migrations/versions").glob("*.py"):
            shutil.copy2(f, base / "migrations/versions" / f.name)
    return base


def sqlite_status(revs: list[str] | None, *, create_table: bool = True) -> dict:
    eng = create_engine("sqlite://")
    with eng.begin() as c:
        if create_table:
            c.exec_driver_sql("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
            for r in revs or []:
                c.exec_driver_sql("INSERT INTO alembic_version (version_num) VALUES (?)", (r,))
        s = mr._migration_status_from_connection(c)
    eng.dispose()
    return s


def sqlite_file(revs: list[str] | None, *, create_table: bool = True) -> Path:
    path = Path(tempfile.mkdtemp(prefix="pr21-d7-db-")) / "probe.db"
    con = sqlite3.connect(path)
    if create_table:
        con.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        for r in revs or []:
            con.execute("INSERT INTO alembic_version VALUES (?)", (r,))
    con.commit()
    con.close()
    return path


async def reset_db(url: str) -> None:
    os.environ["DATABASE_URL"] = url
    get_settings.cache_clear()
    await db_session.close_db()
    db_session._engine = None
    db_session._session_factory = None


async def gate_for(label: str, setup) -> dict:
    """setup: awaitable that makes get_migration_status() return the target state."""
    await setup()
    status = await mr.get_migration_status()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        try:
            await mr.require_current_migrations()
            result: dict = {"label": label, "raised": None, "status": status}
        except BaseException as exc:  # noqa: BLE001
            result = {
                "label": label,
                "raised": type(exc).__name__,
                "message": str(exc),
                "status": status,
                "warnings": [f"{w.category.__name__}: {w.message}" for w in caught],
            }
    msg = result.get("message", "")
    is_cfg = status["status"] == "configuration_error"
    result["checks"] = {
        "raised_RuntimeError": result["raised"] == "RuntimeError",
        "no_TypeError": "not callable" not in msg and result["raised"] != "TypeError",
        "message_has_status": f"status={status['status']}" in msg,
        "message_has_current": f"current={status['current']}" in msg,
        "message_has_expected": f"expected={status['expected']}" in msg,
        "remediation_correct": (
            ("修复 alembic.ini / migrations 部署文件" in msg and "备份数据库" not in msg)
            if is_cfg
            else ("备份数据库" in msg and "alembic upgrade head" in msg)
        ),
        "message_has_create_all_hint": "create_all" in msg,
        "no_syntax_warning_at_runtime": not result.get("warnings"),
    }
    result["message"] = msg
    return result


async def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    out: dict = {}

    # 0) import 阶段 SyntaxWarning 捕获（重新编译模块）
    with warnings.catch_warnings(record=True) as import_warnings:
        warnings.simplefilter("always")
        src = (REPO / "src/agent/db/migration_readiness.py").read_text(encoding="utf-8")
        compile(src, "migration_readiness.py", "exec")
    out["compile_syntax_warnings"] = [
        f"{w.category.__name__}: {w.message}" for w in import_warnings
    ]

    # 1) 状态分类矩阵（真实对象）
    out["classification"] = {
        "missing": sqlite_status(None, create_table=False),
        "empty": sqlite_status([]),
        "unknown_revision": sqlite_status(["deadbeefdeadbeef"]),
        "out_of_date": sqlite_status(["c9d0e1f2a3b4"]),
        "current": sqlite_status([mr._load_script_directory().get_heads()[0]]),
    }

    # 2) 6 种状态的拒绝启动路径
    gates: dict[str, dict] = {}

    async def cfg_error() -> None:
        mr.PROJECT_ROOT = make_tree("gate_cfg", ini=False, migrations=True)
        mr._load_script_directory.cache_clear()

    gates["configuration_error"] = await gate_for("configuration_error", cfg_error)
    mr.PROJECT_ROOT = REPO
    mr._load_script_directory.cache_clear()

    async def missing() -> None:
        await reset_db(f"sqlite+aiosqlite:////{sqlite_file(None, create_table=False)}")

    gates["missing"] = await gate_for("missing", missing)

    async def empty() -> None:
        await reset_db(f"sqlite+aiosqlite:////{sqlite_file([])}")

    gates["empty"] = await gate_for("empty", empty)

    async def out_of_date() -> None:
        await reset_db(f"sqlite+aiosqlite:////{sqlite_file(['c9d0e1f2a3b4'])}")

    gates["out_of_date"] = await gate_for("out_of_date", out_of_date)

    async def unknown() -> None:
        await reset_db(f"sqlite+aiosqlite:////{sqlite_file(['deadbeefdeadbeef'])}")

    gates["unknown_revision"] = await gate_for("unknown_revision", unknown)

    async def unavailable() -> None:
        # sqlite 无法创建的目录 -> 连接阶段报错 -> unavailable
        await reset_db("sqlite+aiosqlite:////nonexistent_pr21_dir_xyz/none.db")

    gates["unavailable"] = await gate_for("unavailable", unavailable)
    await reset_db(f"sqlite+aiosqlite:////{sqlite_file(None, create_table=False)}")
    await db_session.close_db()

    out["gates"] = gates

    # 3) current 状态不抛异常
    head = mr._load_script_directory().get_heads()
    await reset_db(f"sqlite+aiosqlite:////{sqlite_file(head)}")
    out["gate_current_returns"] = await mr.require_current_migrations()
    await db_session.close_db()

    (OUT / "d7_matrix.json").write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: v.get("checks") for k, v in gates.items()}, ensure_ascii=False, indent=2))
    print("classification:", {k: v["status"] for k, v in out["classification"].items()})
    print("compile_syntax_warnings:", out["compile_syntax_warnings"])
    print("gate_current_ok:", out["gate_current_returns"]["ok"], out["gate_current_returns"]["status"])
    all_pass = all(all(v["checks"].values()) for v in gates.values()) and not out["compile_syntax_warnings"]
    print("ALL_D7_GATE_CHECKS_PASS=", all_pass)


if __name__ == "__main__":
    asyncio.run(main())
