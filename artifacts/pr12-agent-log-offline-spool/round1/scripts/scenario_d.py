"""PR #12 场景 D：云端数据库暂时不可用（真实 PostgreSQL 16 容器 stop/start）。"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness as h  # noqa: E402

PG_ADMIN = "pr21_admin"
PG_USER = "pr21"
PG_PASS = "<TEST_PG_PASSWORD>"
PG_HOST = "127.0.0.1"
PG_PORT = 15432
PG_DB = "pr12_outage"
OUT = h.SCRATCH / "scenarios" / "D_db_outage"
ROOT = h.SCRATCH / "D"


def now() -> float:
    return round(time.monotonic(), 3)


def limactl(cmd: str) -> str:
    proc = subprocess.run(
        ["limactl", "shell", "myagent-p20", "bash", "-lc", cmd], capture_output=True, text=True
    )
    return (proc.stdout + proc.stderr).strip()


async def pg_admin(sql: str) -> None:
    import asyncpg

    conn = await asyncpg.connect(user=PG_USER, password=PG_PASS, host=PG_HOST, port=PG_PORT, database=PG_ADMIN, timeout=10)
    try:
        await conn.execute(sql)
    finally:
        await conn.close()


async def pg_stats() -> dict[str, Any]:
    import asyncpg

    last_err = None
    for _ in range(20):
        try:
            conn = await asyncpg.connect(
                user=PG_USER, password=PG_PASS, host=PG_HOST, port=PG_PORT, database=PG_DB, timeout=5
            )
            try:
                rows = await conn.fetch(
                    "select count(*) filter (where source_event_id is not null) as with_src, "
                    "count(distinct source_event_id) as distinct_src, "
                    "count(*) as total, "
                    "(select count(*) from (select source_event_id from execution_logs "
                    " where source_event_id is not null group by source_event_id having count(*)>1) d) as dup_groups "
                    "from execution_logs"
                )
            finally:
                await conn.close()
            r = rows[0]
            return {
                "ok": True,
                "total_rows": int(r["total"]),
                "rows_with_source_event_id": int(r["with_src"]),
                "distinct_source_event_ids": int(r["distinct_src"]),
                "duplicate_groups": int(r["dup_groups"]),
            }
        except Exception as exc:  # noqa: BLE001
            last_err = f"{type(exc).__name__}: {exc}"
            await asyncio.sleep(0.5)
    return {"ok": False, "error": last_err}


async def pg_source_ids() -> set[str]:
    import asyncpg

    conn = await asyncpg.connect(user=PG_USER, password=PG_PASS, host=PG_HOST, port=PG_PORT, database=PG_DB, timeout=5)
    try:
        rows = await conn.fetch("select source_event_id from execution_logs where source_event_id is not null")
    finally:
        await conn.close()
    return {str(r[0]) for r in rows}


async def wait_registered(timeout: float = 40.0) -> None:
    from agent.services.registry import registry

    await h.wait_until(lambda: registry.get(h.DEVICE_ID) is not None, timeout, 0.2, "device registered")


async def wait_run_registered(timeout: float = 45.0) -> str:
    from agent.agents.adapters.host import agent_run_broker

    await h.wait_until(lambda: agent_run_broker.pending_count() > 0, timeout, 0.2, "run registered")
    return next(iter(agent_run_broker._pending))


async def main() -> None:
    h.clean_root(ROOT)
    copy_root = h.prepare_repo_copy(ROOT / "repo-copy", stub_lines=60, stub_delay="0.02")
    spool = ROOT / "spool.sqlite3"
    timeline: list[dict[str, Any]] = []

    try:
        await pg_admin(f'DROP DATABASE IF EXISTS "{PG_DB}"')
        await pg_admin(f'CREATE DATABASE "{PG_DB}"')
    except Exception as exc:  # noqa: BLE001
        timeline.append({"t": now(), "event": "pg_admin_error", "error": str(exc)})
    database_url = f"postgresql+asyncpg://{PG_USER}:{PG_PASS}@{PG_HOST}:{PG_PORT}/{PG_DB}"
    cloud = h.Cloud(ROOT, 19160, database_url=database_url)
    proxy = h.Proxy(19161, 19160)
    executor = None
    try:
        await cloud.start()
        await proxy.start()
        executor = h.start_executor(copy_root, 19161, spool, OUT / "executor.log", 60, "0.02")
        await wait_registered()
        task_id, _ = await cloud.seed_and_dispatch()
        run_id = await wait_run_registered()
        await h.wait_until(lambda: pg_stats(), 60, 0.5, "pg stats")
        while True:
            stats = await pg_stats()
            if stats.get("ok") and stats["rows_with_source_event_id"] >= 5:
                break
            await asyncio.sleep(0.3)
        timeline.append({"t": now(), "event": "before_outage", "pg": stats})

        # 真实停掉 PostgreSQL 容器
        stop_out = limactl("sudo docker stop pr21-pg")
        timeline.append({"t": now(), "event": "pg_stopped", "output": stop_out})
        acks_at_stop = proxy.state["acks_to_host"]
        await asyncio.sleep(3)
        # 等待 Agent 输出完（日志继续写 spool，云端写库失败不 ACK）
        prev = -1
        stable = 0
        deadline = time.monotonic() + 60
        samples: list[dict[str, Any]] = []
        while time.monotonic() < deadline:
            st = h.spool_stats(spool)
            samples.append({"t": now(), "spool": st["count"], "acks_to_host": proxy.state["acks_to_host"]})
            if st["count"] == prev:
                stable += 1
                if stable >= 6:
                    break
            else:
                stable = 0
            prev = st["count"]
            await asyncio.sleep(0.5)
        outage_spool = h.spool_stats(spool)
        outage_acks = proxy.state["acks_to_host"]
        pg_during = await pg_stats()
        timeline.append({
            "t": now(),
            "event": "during_outage",
            "spool_count": outage_spool["count"],
            "acks_at_stop": acks_at_stop,
            "acks_during_outage": outage_acks,
            "pg_query": pg_during,
        })
        acks_while_down = outage_acks - acks_at_stop

        # 恢复数据库
        start_out = limactl("sudo docker start pr21-pg")
        timeline.append({"t": now(), "event": "pg_started", "output": start_out})
        # 等 DB 可用
        for _ in range(60):
            st = await pg_stats()
            if st.get("ok"):
                break
            await asyncio.sleep(1)
        timeline.append({"t": now(), "event": "pg_ready", "stats": st})

        # 等待 Host 重试并把 spool 清空
        t0 = time.monotonic()
        drained = False
        try:
            await h.wait_until(lambda: h.spool_stats(spool)["count"] == 0, 240, 0.5, "spool drained after db recovery")
            drained = True
        except TimeoutError:
            drained = False
        drain_seconds = round(time.monotonic() - t0, 2)
        final_pg = await pg_stats()
        timeline.append({"t": now(), "event": "after_recovery", "drain_seconds": drain_seconds, "pg": final_pg, "spool": h.spool_stats(spool)["count"]})

        cloud_ids = await pg_source_ids() if final_pg.get("ok") else set()
        missing = sorted(set(outage_spool["ids"]) - cloud_ids)
        result = {
            "scenario": "D_db_outage",
            "task_id": task_id,
            "run_id": run_id,
            "before_outage": stats,
            "during_outage": {
                "spool_count": outage_spool["count"],
                "spool_sent_marked": outage_spool.get("sent_count"),
                "acks_at_stop": acks_at_stop,
                "acks_during_outage": outage_acks,
                "acks_while_db_down": acks_while_down,
                "pg_query_while_down": pg_during,
                "samples": samples[:40],
            },
            "after_recovery": {
                "drain_seconds": drain_seconds,
                "spool_drained": drained,
                "spool_final": h.spool_stats(spool)["count"],
                "pg": final_pg,
                "missing_from_pg": missing[:20],
                "missing_count": len(missing),
            },
            "proxy": {
                "acks_to_host": proxy.state["acks_to_host"],
                "acks_dropped": proxy.state["acks_dropped"],
                "logs_from_host": proxy.state["logs_from_host"],
                "distinct_log_ids": len(proxy.state["distinct_log_ids"]),
            },
            "timeline": timeline,
            "pass": bool(
                outage_spool["count"] > 0
                and acks_while_down == 0
                and drained
                and final_pg.get("ok")
                and final_pg["duplicate_groups"] == 0
                and final_pg["rows_with_source_event_id"] == final_pg["distinct_source_event_ids"]
                and len(missing) == 0
            ),
        }
    finally:
        if executor is not None:
            h.kill_process(executor)
        await proxy.close()
        await cloud.stop()
        limactl("sudo docker start pr21-pg >/dev/null 2>&1 || true")
    h.write_json(OUT / "result.json", result)
    print(json.dumps({k: result[k] for k in ("scenario", "pass", "before_outage", "during_outage", "after_recovery", "proxy")}, ensure_ascii=False, default=str)[:2500])


if __name__ == "__main__":
    asyncio.run(main())
