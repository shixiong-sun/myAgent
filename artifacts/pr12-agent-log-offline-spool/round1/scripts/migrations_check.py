"""PR #12：Alembic migration b8c9d0e1f2a3 在 SQLite 与 PostgreSQL 上的兼容性 + source_event_id 唯一性。"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO = Path("/Users/sunchangpeng/myAgent-pr12")
OUT = Path("/Users/sunchangpeng/.hermes/cache/scratch/pr12/round1/probes")
PY = str(REPO / ".venv/bin/python")
PG_ADMIN = "pr21_admin"
PG_USER = "pr21"
PG_PASS = "<TEST_PG_PASSWORD>"
PG_HOST = "127.0.0.1"
PG_PORT = 15432
PG_DB = "pr12_mig"
RESULTS: dict[str, Any] = {}


def check(name: str, ok: bool, detail: object = None) -> None:
    RESULTS[name] = {"pass": bool(ok), "detail": detail}


def run_alembic(db_url: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.update(
        {
            "PYTHONPATH": str(REPO / "src"),
            "APP_ENV": "development",
            "DATABASE_URL": db_url,
            "API_TOKEN": "a" * 32,
            "DEVICE_TOKEN": "b" * 32,
            "NOTIFY_CHANNEL": "log",
        }
    )
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        env.pop(k, None)
    return subprocess.run(
        [PY, "-m", "alembic", *args],
        cwd=str(REPO),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )


async def pg_connect(db: str = PG_ADMIN) -> Any:
    import asyncpg

    return await asyncpg.connect(
        user=PG_USER, password=PG_PASS, host=PG_HOST, port=PG_PORT, database=db, timeout=10
    )


def sqlite_checks() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="pr12-mig-sqlite-"))
    db_path = tmp / "mig.db"
    url = f"sqlite+aiosqlite:///{db_path}"

    up = run_alembic(url, "upgrade", "head")
    check("sqlite_upgrade_head", up.returncode == 0, (up.stdout + up.stderr)[-400:])
    if up.returncode != 0:
        return
    con = sqlite3.connect(db_path)
    cols = {r[1] for r in con.execute("PRAGMA table_info(execution_logs)")}
    idx = list(con.execute("PRAGMA index_list(execution_logs)"))
    idx_info = {}
    for row in idx:
        name = row[1]
        unique = row[2]
        cols_in = [r[2] for r in con.execute(f"PRAGMA index_info({name})")]
        idx_info[name] = {"unique": bool(unique), "columns": cols_in}
    check("sqlite_column_present", "source_event_id" in cols, sorted(cols))
    src_idx = [n for n, v in idx_info.items() if v["unique"] and v["columns"] == ["source_event_id"]]
    check("sqlite_unique_index_present", bool(src_idx), idx_info)

    # 插入重复 source_event_id 触发唯一约束；NULL 可重复（向后兼容旧日志）
    con.execute(
        "INSERT INTO execution_logs (task_id, kind, level, message, source_event_id, created_at) "
        "VALUES ('t1','agent_log','info','m1','dup-src',datetime('now'))"
    )
    dup_error = None
    try:
        con.execute(
            "INSERT INTO execution_logs (task_id, kind, level, message, source_event_id, created_at) "
            "VALUES ('t1','agent_log','info','m2','dup-src',datetime('now'))"
        )
        con.commit()
    except sqlite3.IntegrityError as exc:
        dup_error = f"{type(exc).__name__}: {exc}"
    con.rollback()
    check("sqlite_duplicate_source_event_id_rejected", dup_error is not None and "UNIQUE" in dup_error, dup_error)
    con.execute(
        "INSERT INTO execution_logs (task_id, kind, level, message, source_event_id, created_at) "
        "VALUES ('t1','agent_log','info','m',NULL,datetime('now')), "
        "('t1','agent_log','info','m',NULL,datetime('now'))"
    )
    con.commit()
    null_count = con.execute(
        "select count(*) from execution_logs where source_event_id is null"
    ).fetchone()[0]
    check("sqlite_multiple_null_source_event_ids_allowed", null_count == 2, null_count)
    con.close()

    down = run_alembic(url, "downgrade", "a7b8c9d0e1f2")
    con = sqlite3.connect(db_path)
    cols_after_down = {r[1] for r in con.execute("PRAGMA table_info(execution_logs)")}
    con.close()
    check(
        "sqlite_downgrade_drops_column",
        down.returncode == 0 and "source_event_id" not in cols_after_down,
        (down.stdout + down.stderr)[-300:],
    )
    up2 = run_alembic(url, "upgrade", "head")
    check("sqlite_reupgrade_after_downgrade", up2.returncode == 0, (up2.stdout + up2.stderr)[-300:])


async def pg_checks() -> None:
    conn = await pg_connect(PG_ADMIN)
    try:
        await conn.execute(f'DROP DATABASE IF EXISTS "{PG_DB}"')
        await conn.execute(f'CREATE DATABASE "{PG_DB}"')
    finally:
        await conn.close()

    url = f"postgresql+asyncpg://{PG_USER}:{PG_PASS}@{PG_HOST}:{PG_PORT}/{PG_DB}"
    up = run_alembic(url, "upgrade", "head")
    check("pg_upgrade_head", up.returncode == 0, (up.stdout + up.stderr)[-400:])
    if up.returncode != 0:
        return
    conn = await pg_connect(PG_DB)
    try:
        col = await conn.fetchval(
            "select data_type from information_schema.columns "
            "where table_name='execution_logs' and column_name='source_event_id'"
        )
        check("pg_column_present", col is not None, col)
        idx = await conn.fetch(
            "select indexname, indexdef from pg_indexes "
            "where tablename='execution_logs' and indexname='ix_execution_logs_source_event_id'"
        )
        indexdef = idx[0]["indexdef"] if idx else None
        check(
            "pg_unique_index_present",
            bool(indexdef and "UNIQUE" in indexdef and "source_event_id" in indexdef),
            indexdef,
        )
        await conn.execute(
            "insert into execution_logs (task_id, kind, level, message, source_event_id, created_at) "
            "values ('t1','agent_log','info','m','pg-dup',now())"
        )
        dup_err = None
        try:
            await conn.execute(
                "insert into execution_logs (task_id, kind, level, message, source_event_id, created_at) "
                "values ('t1','agent_log','info','m','pg-dup',now())"
            )
        except Exception as exc:  # noqa: BLE001
            dup_err = f"{type(exc).__name__}: {exc}"
        check(
            "pg_duplicate_source_event_id_rejected",
            bool(dup_err and "UniqueViolation" in dup_err),
            dup_err,
        )
        await conn.execute(
            "insert into execution_logs (task_id, kind, level, message, source_event_id, created_at) "
            "values ('t1','agent_log','info','m',NULL,now()), "
            "('t1','agent_log','info','m',NULL,now())"
        )
        null_count = await conn.fetchval(
            "select count(*) from execution_logs where source_event_id is null"
        )
        check("pg_multiple_null_source_event_ids_allowed", null_count == 2, null_count)
    finally:
        await conn.close()

    down = run_alembic(url, "downgrade", "a7b8c9d0e1f2")
    conn = await pg_connect(PG_DB)
    try:
        exists = await conn.fetchval(
            "select count(*) from information_schema.columns "
            "where table_name='execution_logs' and column_name='source_event_id'"
        )
    finally:
        await conn.close()
    check(
        "pg_downgrade_drops_column",
        down.returncode == 0 and exists == 0,
        (down.stdout + down.stderr)[-300:],
    )
    up2 = run_alembic(url, "upgrade", "head")
    check("pg_reupgrade_after_downgrade", up2.returncode == 0, (up2.stdout + up2.stderr)[-300:])
    conn = await pg_connect(PG_ADMIN)
    try:
        await conn.execute(f'DROP DATABASE IF EXISTS "{PG_DB}"')
    finally:
        await conn.close()


if __name__ == "__main__":
    sqlite_checks()
    asyncio.run(pg_checks())
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "migrations.json").write_text(json.dumps(RESULTS, ensure_ascii=False, indent=2), encoding="utf-8")
    for k, v in RESULTS.items():
        print("PASS" if v["pass"] else "FAIL", k, "" if v["pass"] else str(v["detail"])[:300])


