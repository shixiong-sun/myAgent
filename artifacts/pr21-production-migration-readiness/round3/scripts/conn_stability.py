"""Round2 附加：PG 连接数稳定性（40/80/120 次 /health）与错误密码日志泄漏（D4）。"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, "/Users/sunchangpeng/.hermes/cache/scratch/pr21/round3/scripts")
import pg_scenarios as pg  # noqa: E402
import asyncpg  # noqa: E402

OUT = pg.ART / "phase6_conn_stability"


async def count(dbname: str) -> int:
    c = await asyncpg.connect(user=pg.PGUSER, password=pg.PGPASS, host=pg.PGHOST, port=pg.PGPORT, database=pg.ADMIN_DB)
    try:
        return int(await c.fetchval("select count(*) from pg_stat_activity where datname=$1", dbname) or 0)
    finally:
        await c.close()


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    dbname = "pr21_b"
    api = pg.Api(dbname, OUT, log_name="uvicorn_conn.log")
    res = api.start(wait_seconds=45)
    counts = {"at_startup": asyncio.run(count(dbname))}
    for n in (40, 80, 120):
        for _ in range(40):
            pg.health()
        counts[f"after_{n}_health"] = asyncio.run(count(dbname))
    api.stop()
    time.sleep(1)
    counts["after_stop"] = asyncio.run(count(dbname))

    # 错误密码（D4）：production + 已迁移库 + 错密码
    bad = pg.Api("pr21_b", OUT, log_name="uvicorn_wrong_password.log")
    bad_env = pg.env_for("pr21_b", "production")
    bad_env["DATABASE_URL"] = f"postgresql+asyncpg://pr21:<REDACTED_FAKE_PASSWORD>@{pg.PGHOST}:{pg.PGPORT}/pr21_b"
    import subprocess  # noqa: PLC0415

    p = subprocess.run(
        [pg.PY, "-m", "uvicorn", "agent.api.main:app", "--host", "127.0.0.1", "--port", "18979"],
        cwd=pg.REPO, env=bad_env, capture_output=True, text=True, timeout=60,
    )
    log = p.stdout + p.stderr
    raw = pg.SCRATCH / "wrong_pw.raw.log"
    raw.parent.mkdir(parents=True, exist_ok=True)
    raw.write_text(log, encoding="utf-8")
    sanitized = log.replace("<REDACTED_FAKE_PASSWORD>", "<REDACTED_FAKE_PASSWORD>")
    (OUT / "uvicorn_wrong_password.sanitized.log").write_text(sanitized, encoding="utf-8")
    data = {
        "conn_stability": counts,
        "wrong_password_exit": p.returncode,
        "wrong_password_secret_in_log": "<REDACTED_FAKE_PASSWORD>" in log,
        "wrong_password_full_url_in_log": "<REDACTED_FAKE_PASSWORD>@127.0.0.1" in log,
        "wrong_password_error_lines": [l for l in sanitized.splitlines() if "Error" in l or "RuntimeError" in l or "TypeError" in l][-6:],
        "wrong_password_masked_line": next((l for l in sanitized.splitlines() if "@127.0.0.1:15432" in l), None),
    }
    pg.write(OUT, "result.json", data)
    print(json.dumps(data, ensure_ascii=False)[:1600])


if __name__ == "__main__":
    main()
