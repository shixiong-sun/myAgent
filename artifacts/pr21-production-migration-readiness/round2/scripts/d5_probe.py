"""D5：迁移状态分类矩阵（直接调用 get_migration_status / require_current_migrations）。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import tempfile
from pathlib import Path

REPO = Path("/Users/sunchangpeng/myAgent-pr21")
ART = REPO / "artifacts/pr21-production-migration-readiness/round2/probes/d5"

import sys  # noqa: E402

sys.path.insert(0, str(REPO / "src"))

os.environ["APP_ENV"] = "production"
os.environ.setdefault("API_TOKEN", "a" * 32)
os.environ.setdefault("DEVICE_TOKEN", "b" * 32)
os.environ.setdefault("NOTIFY_CHANNEL", "log")

import agent.db.migration_readiness as mr  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402


def make_tree(name: str, *, ini: bool, migrations: bool, versions: bool = True) -> Path:
    base = Path(tempfile.mkdtemp(prefix=f"pr21-d5-{name}-"))
    if ini:
        shutil.copy2(REPO / "alembic.ini", base / "alembic.ini")
    if migrations:
        (base / "migrations").mkdir()
        shutil.copy2(REPO / "migrations/env.py", base / "migrations/env.py")
        shutil.copy2(REPO / "migrations/script.py.mako", base / "migrations/script.py.mako")
        (base / "migrations/versions").mkdir()
        if versions:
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


def async_status(engine: object | None = None) -> dict:
    mr._load_script_directory.cache_clear()
    return asyncio.run(mr.get_migration_status(engine=engine))


def main() -> None:
    ART.mkdir(parents=True, exist_ok=True)
    results: dict[str, object] = {}

    # 1) alembic.ini 缺失
    mr.PROJECT_ROOT = make_tree("no_ini", ini=False, migrations=True)
    results["config_missing_ini"] = async_status()

    # 2) migrations 目录缺失
    mr.PROJECT_ROOT = make_tree("no_migrations", ini=True, migrations=False)
    results["config_missing_migrations_dir"] = async_status()

    # 3) migrations 目录存在但没有任何 head（versions 为空）
    mr.PROJECT_ROOT = make_tree("no_heads", ini=True, migrations=True, versions=False)
    results["config_no_heads"] = async_status()

    # 恢复真实树
    mr.PROJECT_ROOT = REPO
    mr._load_script_directory.cache_clear()

    from sqlalchemy.ext.asyncio import create_async_engine  # noqa: PLC0415

    # 4) 数据库无法连接（unreachable PG）
    bad_engine = create_async_engine("postgresql+asyncpg://u:p@127.0.0.1:1/none")
    results["db_unreachable"] = async_status(bad_engine)
    asyncio.run(bad_engine.dispose())

    # 5-9) SQLite 内存库
    results["version_table_missing"] = sqlite_status(None, create_table=False)
    results["version_table_empty"] = sqlite_status([])
    results["revision_unknown"] = sqlite_status(["deadbeefdeadbeef"])
    results["revision_out_of_date"] = sqlite_status(["c9d0e1f2a3b4"])
    head = mr._load_script_directory().get_heads()[0]
    results["revision_current"] = sqlite_status([head])

    # 门禁异常消息（require_current_migrations）：配置错误 vs 落后
    async def gate_case(tree: Path, label: str) -> dict[str, object]:
        mr.PROJECT_ROOT = tree
        mr._load_script_directory.cache_clear()
        try:
            await mr.require_current_migrations()
            return {"label": label, "raised": None}
        except BaseException as exc:  # noqa: BLE001
            return {"label": label, "raised": type(exc).__name__, "message": str(exc)}

    async def gate_all() -> dict[str, object]:
        out = {}
        out["gate_config_error"] = await gate_case(make_tree("gate_cfg", ini=False, migrations=True), "config")
        # 落后：真实树 + 指向旧 revision 的 sqlite 引擎 => 用全局 engine，因此改为文件库
        mr.PROJECT_ROOT = REPO
        mr._load_script_directory.cache_clear()
        tmpdb = Path(tempfile.mkdtemp()) / "old.db"
        con = sqlite3.connect(tmpdb)
        con.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
        con.execute("INSERT INTO alembic_version VALUES ('c9d0e1f2a3b4')")
        con.commit()
        con.close()
        os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:////{tmpdb}"
        from agent.config.settings import get_settings  # noqa: PLC0415
        get_settings.cache_clear()
        from agent.db import session as db_session  # noqa: PLC0415
        await db_session.close_db()
        db_session._engine = None
        db_session._session_factory = None
        try:
            await mr.require_current_migrations()
            out["gate_out_of_date"] = {"raised": None}
        except BaseException as exc:  # noqa: BLE001
            out["gate_out_of_date"] = {"raised": type(exc).__name__, "message": str(exc)}
        finally:
            await db_session.close_db()
            db_session._engine = None
            db_session._session_factory = None
        mr.PROJECT_ROOT = REPO
        mr._load_script_directory.cache_clear()
        return out

    results.update(asyncio.run(gate_all()))

    (ART / "matrix.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    for k, v in results.items():
        if isinstance(v, dict):
            print(k, "=>", {kk: v.get(kk) for kk in ("status", "ok", "raised", "error", "message") if kk in v})


if __name__ == "__main__":
    main()
