"""PR #12：PostgreSQL 上的迁移兼容性核对。

1) 基线 a2ff482 与 PR HEAD 在全新 PG 库上 `alembic upgrade head` 都因既有 boolean 默认值迁移失败（确认与本 PR 无关）。
2) 隔离验证 PR #12 新增迁移 b8c9d0e1f2a3 在 PG 上的 upgrade/downgrade/唯一约束行为。
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO = Path("/Users/sunchangpeng/myAgent-pr12")
BASE = Path("/Users/sunchangpeng/myAgent-pr12-base")
OUT = Path("/Users/sunchangpeng/.hermes/cache/scratch/pr12/round1/probes")
PY = str(REPO / ".venv/bin/python")
PG_ADMIN = "pr21_admin"
PG_USER = "pr21"
PG_PASS = "<TEST_PG_PASSWORD>"
PG_HOST = "127.0.0.1"
PG_PORT = 15432
RESULTS: dict[str, Any] = {}


def check(name: str, ok: bool, detail: object = None) -> None:
    RESULTS[name] = {"pass": bool(ok), "detail": detail}


async def pg_admin(sql: str) -> None:
    import asyncpg

    conn = await asyncpg.connect(user=PG_USER, password=PG_PASS, host=PG_HOST, port=PG_PORT, database=PG_ADMIN, timeout=10)
    try:
        await conn.execute(sql)
    finally:
        await conn.close()


async def pg_connect(db: str) -> Any:
    import asyncpg

    return await asyncpg.connect(user=PG_USER, password=PG_PASS, host=PG_HOST, port=PG_PORT, database=db, timeout=10)


def run_alembic(workdir: Path, db_url: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.update(
        {
            "PYTHONPATH": str(workdir / "src"),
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
        [PY, "-m", "alembic", *args], cwd=str(workdir), env=env, capture_output=True, text=True, timeout=180
    )


async def create_base_schema(db: str, workdir: Path) -> None:
    """在 PG 上按 base 分支模型建表（等价于历史 schema，无 source_event_id）。"""
    env = dict(os.environ)
    env.update(
        {
            "PYTHONPATH": str(workdir / "src"),
            "APP_ENV": "development",
            "DATABASE_URL": f"postgresql+asyncpg://{PG_USER}:{PG_PASS}@{PG_HOST}:{PG_PORT}/{db}",
            "API_TOKEN": "a" * 32,
            "DEVICE_TOKEN": "b" * 32,
            "NOTIFY_CHANNEL": "log",
        }
    )
    code = (
        "import asyncio\n"
        "from agent.db.models import Base\n"
        "from agent.db.session import get_engine\n"
        "async def main():\n"
        "    eng = get_engine()\n"
        "    async with eng.begin() as c:\n"
        "        await c.run_sync(Base.metadata.create_all)\n"
        "    await eng.dispose()\n"
        "asyncio.run(main())\n"
    )
    proc = subprocess.run([PY, "-c", code], cwd=str(workdir), env=env, capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(f"create_all 失败: {proc.stdout}\n{proc.stderr}")


async def main() -> None:
    url = f"postgresql+asyncpg://{PG_USER}:{PG_PASS}@{PG_HOST}:{PG_PORT}/"

    # 1) 全链 upgrade head：base 与 PR 都以同样错误失败（既有 boolean 默认值迁移）
    for label, workdir, db in (
        ("base_full_chain_upgrade_head", BASE, "pr12_mig_base"),
        ("pr_upgrade_head_full_chain", REPO, "pr12_mig_pr"),
    ):
        await pg_admin(f'DROP DATABASE IF EXISTS "{db}"')
        await pg_admin(f'CREATE DATABASE "{db}"')
        proc = run_alembic(workdir, f"{url}{db}", "upgrade", "head")
        detail = (proc.stdout + proc.stderr)[-800:]
        check(label, proc.returncode == 0, {"returncode": proc.returncode, "tail": detail})
        await pg_admin(f'DROP DATABASE IF EXISTS "{db}"')

    # 2) 隔离验证 PR 新增迁移（base schema + stamp a7b8c9d0e1f2 → upgrade head 只跑新迁移）
    db = "pr12_mig_iso"
    await pg_admin(f'DROP DATABASE IF EXISTS "{db}"')
    await pg_admin(f'CREATE DATABASE "{db}"')
    await create_base_schema(db, BASE)
    db_url = f"{url}{db}"
    stamp = run_alembic(REPO, db_url, "stamp", "a7b8c9d0e1f2")
    check("pg_isolated_stamp_base_revision", stamp.returncode == 0, (stamp.stdout + stamp.stderr)[-300:])
    up = run_alembic(REPO, db_url, "upgrade", "head")
    check(
        "pg_isolated_new_migration_upgrade",
        up.returncode == 0,
        {"returncode": up.returncode, "tail": (up.stdout + up.stderr)[-600:]},
    )
    conn = await pg_connect(db)
    try:
        col = await conn.fetchval(
            "select data_type from information_schema.columns "
            "where table_name='execution_logs' and column_name='source_event_id'"
        )
        check("pg_isolated_column_present", col == "character varying", col)
        idxdef = await conn.fetchval(
            "select indexdef from pg_indexes "
            "where tablename='execution_logs' and indexname='ix_execution_logs_source_event_id'"
        )
        check("pg_isolated_unique_index", bool(idxdef and "UNIQUE" in idxdef), idxdef)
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
        check("pg_isolated_duplicate_rejected", bool(dup_err and "UniqueViolation" in dup_err), dup_err)
        await conn.execute(
            "insert into execution_logs (task_id, kind, level, message, source_event_id, created_at) "
            "values ('t1','agent_log','info','m',NULL,now()), "
            "('t1','agent_log','info','m',NULL,now())"
        )
        null_count = await conn.fetchval("select count(*) from execution_logs where source_event_id is null")
        check("pg_isolated_multiple_nulls_allowed", null_count == 2, null_count)
    finally:
        await conn.close()

    down = run_alembic(REPO, db_url, "downgrade", "a7b8c9d0e1f2")
    conn = await pg_connect(db)
    try:
        exists = await conn.fetchval(
            "select count(*) from information_schema.columns "
            "where table_name='execution_logs' and column_name='source_event_id'"
        )
    finally:
        await conn.close()
    check(
        "pg_isolated_downgrade",
        down.returncode == 0 and exists == 0,
        {"returncode": down.returncode, "tail": (down.stdout + down.stderr)[-400:]},
    )
    up2 = run_alembic(REPO, db_url, "upgrade", "head")
    check("pg_isolated_reupgrade", up2.returncode == 0, (up2.stdout + up2.stderr)[-400:])
    await pg_admin(f'DROP DATABASE IF EXISTS "{db}"')
    # 记录 base 代码里的失败迁移名（定位原因）
    hist = run_alembic(BASE, f"{url}pr21_admin", "history")
    RESULTS["base_history_tail"] = {"tail": (hist.stdout + hist.stderr)[-500:]}


if __name__ == "__main__":
    asyncio.run(main())
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "pg_migrations.json").write_text(json.dumps(RESULTS, ensure_ascii=False, indent=2), encoding="utf-8")
    for k, v in RESULTS.items():
        if isinstance(v, dict) and "pass" in v:
            print("PASS" if v["pass"] else "FAIL", k, "" if v["pass"] else str(v["detail"])[:400])
