"""阶段六：运行期间数据库不可用 / 恢复 / 连接泄漏观察。"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, "/Users/sunchangpeng/.hermes/cache/scratch/pr21/round4/scripts")

import pg_scenarios as pg  # noqa: E402

OUT = pg.ART / "phase6_db_down_and_leak"


def shred(cmd: str) -> str:
    return subprocess.run(["limactl", "shell", "myagent-p20", "bash", "-lc", cmd], capture_output=True, text=True).stdout.strip()


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    dbname = "pr21_b"
    api = pg.Api(dbname, OUT, log_name="uvicorn.log")
    res = api.start(wait_seconds=45)
    health_before = {"http": res.get("code"), "started": res.get("started")}

    # 1) 连接泄漏观察：连续 40 次 /health，统计该库连接数
    codes = []
    for _ in range(40):
        c, _b = pg.health()
        codes.append(c)
    conns = pg.tables  # noqa: F841
    import asyncio  # noqa: PLC0415

    import asyncpg  # noqa: PLC0415

    async def count_conns() -> int:
        conn = await asyncpg.connect(user=pg.PGUSER, password=pg.PGPASS, host=pg.PGHOST, port=pg.PGPORT, database=pg.ADMIN_DB)
        try:
            v = await conn.fetchval("select count(*) from pg_stat_activity where datname=$1", dbname)
            return int(v or 0)
        finally:
            await conn.close()

    conns_after_40 = asyncio.run(count_conns())

    # 2) 停掉 PG 容器 → /health 应 503 unavailable
    down = shred("sudo docker stop pr21-pg")
    code_down, body_down = pg.health(timeout=10)
    code_down2, body_down2 = pg.health(timeout=10)

    # 3) 停库期间重启 API 也应失败（且不卡死）
    api.stop()
    api2 = pg.Api(dbname, OUT, log_name="uvicorn_restart_while_db_down.log")
    restart_down = api2.start(wait_seconds=20)
    api2.stop()

    # 4) 恢复 PG → /health 恢复 200，API 可再次正常启动
    up = shred("sudo docker start pr21-pg")
    time.sleep(5)
    api3 = pg.Api(dbname, OUT, log_name="uvicorn_after_recovery.log")
    res3 = api3.start(wait_seconds=45)
    code_after, body_after = pg.health()
    api3.stop()

    data = {
        "scenario": "phase6_数据库不可用与恢复",
        "db": dbname,
        "health_before": health_before,
        "health_40_requests_codes": sorted(set(codes)),
        "pg_connections_after_40_health": conns_after_40,
        "docker_stop_output": down,
        "health_while_db_down": {"http": code_down, "body": body_down[:400]},
        "health_while_db_down_second": {"http": code_down2, "body": body_down2[:400]},
        "startup_while_db_down": restart_down,
        "docker_start_output": up,
        "startup_after_recovery": {"started": res3.get("started"), "http": res3.get("code"), "exit_code": res3.get("exit_code")},
        "health_after_recovery": {"http": code_after, "body": body_after[:600]},
    }
    pg.write(OUT, "result.json", data)
    print(json.dumps({k: data[k] for k in (
        "health_before", "health_40_requests_codes", "pg_connections_after_40_health",
        "health_while_db_down", "startup_while_db_down", "startup_after_recovery", "health_after_recovery",
    )}, ensure_ascii=False)[:1800])


if __name__ == "__main__":
    main()
