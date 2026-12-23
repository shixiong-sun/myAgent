"""PR21 PostgreSQL 真实验证（独立 PG16 容器，Lima VM 内，宿主通过 127.0.0.1:15432 访问）。"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import asyncpg

REPO = Path("/Users/sunchangpeng/myAgent-pr21")
SCRATCH = Path("/Users/sunchangpeng/.hermes/cache/scratch/pr21/round2/scratch")
ART = REPO / "artifacts/pr21-production-migration-readiness/round2/postgres"
PY = "/Users/sunchangpeng/myAgent-pr21/.venv/bin/python"
PORT = 18971
PGHOST, PGPORT = "127.0.0.1", 15432
PGUSER, PGPASS = "pr21", "<TEST_PG_PASSWORD>"
ADMIN_DB = "pr21_admin"

API_TOKEN = "pr21-api-token-0123456789abcdef"
DEVICE_TOKEN = "pr21-device-token-fedcba9876543210"


def db_url(name: str) -> str:
    return f"postgresql+asyncpg://{PGUSER}:{PGPASS}@{PGHOST}:{PGPORT}/{name}"


def env_for(dbname: str, app_env: str) -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "PYTHONPATH": str(REPO / "src"),
            "APP_ENV": app_env,
            "DATABASE_URL": db_url(dbname),
            "API_TOKEN": API_TOKEN,
            "DEVICE_TOKEN": DEVICE_TOKEN,
            "NOTIFY_CHANNEL": "log",
            "HOST": "127.0.0.1",
            "PORT": str(PORT),
            "EXECUTOR_IDEMPOTENCY_DB": str(SCRATCH / "db" / f"pg_idem_{dbname}.db"),
            "INSTANCE_LOCK_NAME": f"pr21-pg-{dbname}",
            "LOG_LEVEL": "INFO",
            "LC_ALL": "en_US.UTF-8",
        }
    )
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        env.pop(k, None)
    return env


async def _recreate(dbname: str) -> None:
    conn = await asyncpg.connect(user=PGUSER, password=PGPASS, host=PGHOST, port=PGPORT, database=ADMIN_DB)
    try:
        await conn.execute(
            "select pg_terminate_backend(pid) from pg_stat_activity where datname=$1 and pid<>pg_backend_pid()",
            dbname,
        )
        await conn.execute(f'DROP DATABASE IF EXISTS "{dbname}"')
        await conn.execute(f'CREATE DATABASE "{dbname}"')
    finally:
        await conn.close()


def recreate(dbname: str) -> None:
    asyncio.run(_recreate(dbname))


async def _q(dbname: str, sql: str, *args):
    conn = await asyncpg.connect(user=PGUSER, password=PGPASS, host=PGHOST, port=PGPORT, database=dbname)
    try:
        return await conn.fetch(sql, *args)
    except asyncpg.PostgresError:
        return []
    finally:
        await conn.close()


def tables(dbname: str) -> list[str]:
    rows = asyncio.run(_q(dbname, "select tablename from pg_tables where schemaname='public' order by tablename"))
    return [r["tablename"] for r in rows]


def revision(dbname: str) -> list[str]:
    rows = asyncio.run(_q(dbname, "select version_num from alembic_version"))
    return [r["version_num"] for r in rows]


def set_revision(dbname: str, rev: str | None) -> dict[str, object]:
    async def go() -> dict[str, object]:
        conn = await asyncpg.connect(user=PGUSER, password=PGPASS, host=PGHOST, port=PGPORT, database=dbname)
        try:
            await conn.execute("CREATE TABLE IF NOT EXISTS alembic_version (version_num VARCHAR(32) NOT NULL)")
            await conn.execute("DELETE FROM alembic_version")
            if rev is not None:
                await conn.execute("INSERT INTO alembic_version (version_num) VALUES ($1)", rev)
            return {"mutated_to": rev}
        finally:
            await conn.close()

    return asyncio.run(go())


def alembic(dbname: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [PY, "-m", "alembic", *args],
        cwd=REPO,
        env=env_for(dbname, "production"),
        capture_output=True,
        text=True,
        timeout=600,
    )


def health(timeout: float = 5.0) -> tuple[int | None, str]:
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}/health", headers={"X-API-Token": API_TOKEN})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        return None, f"{type(exc).__name__}: {exc}"


class Api:
    def __init__(self, dbname: str, out_dir: Path, log_name: str = "uvicorn.log") -> None:
        self.dbname = dbname
        self.out_dir = out_dir
        self.log_path = out_dir / log_name
        self.proc: subprocess.Popen[bytes] | None = None

    def start(self, wait_seconds: float = 40.0) -> dict[str, object]:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        logf = open(self.log_path, "wb")
        self.proc = subprocess.Popen(
            [PY, "-m", "uvicorn", "agent.api.main:app", "--host", "127.0.0.1", "--port", str(PORT), "--log-level", "info"],
            cwd=REPO,
            env=env_for(self.dbname, "production"),
            stdout=logf,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        deadline = time.time() + wait_seconds
        while time.time() < deadline:
            if self.proc.poll() is not None:
                return {"started": False, "exit_code": self.proc.returncode, "code": None, "body": ""}
            code, body = health(timeout=1.5)
            if code is not None:
                return {"started": True, "exit_code": None, "code": code, "body": body}
            time.sleep(0.4)
        return {"started": False, "exit_code": None, "code": None, "body": ""}

    def stop(self) -> None:
        if self.proc is None:
            return
        try:
            os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            self.proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
            self.proc.wait(timeout=10)
        self.proc = None


def write(out: Path, name: str, data: object) -> None:
    out.mkdir(parents=True, exist_ok=True)
    (out / name).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def scenario_a() -> dict[str, object]:
    out = ART / "A_pg_unmigrated"
    dbname = "pr21_a"
    recreate(dbname)
    out.mkdir(parents=True, exist_ok=True)
    api = Api(dbname, out)
    res = api.start(wait_seconds=40)
    api.stop()
    log = api.log_path.read_text(errors="replace")
    data = {
        "scenario": "PG_A_全新库未迁移直接启动生产API",
        "db": dbname,
        "startup": res,
        "tables_after": tables(dbname),
        "table_count": len(tables(dbname)),
        "alembic_version_present": "alembic_version" in tables(dbname),
        "gate_message_present": "生产数据库迁移检查未通过" in log,
        "log_tail": log[-3500:],
    }
    write(out, "result.json", data)
    return data


def scenario_b() -> dict[str, object]:
    out = ART / "B_pg_migrated"
    dbname = "pr21_b"
    recreate(dbname)
    out.mkdir(parents=True, exist_ok=True)
    mig = alembic(dbname, "upgrade", "head")
    (out / "alembic_upgrade.log").write_text(mig.stdout + mig.stderr, encoding="utf-8")
    heads_out = alembic(dbname, "heads")
    (out / "alembic_heads.log").write_text(heads_out.stdout + heads_out.stderr, encoding="utf-8")
    api = Api(dbname, out)
    res = api.start(wait_seconds=45)
    extra: dict[str, object] = {}
    if res.get("started"):
        probe = subprocess.run(
            ["curl", "-s", "--noproxy", "*", "-H", f"X-API-Token: {API_TOKEN}",
             f"http://127.0.0.1:{PORT}/api/agents"],
            cwd=REPO, env=env_for(dbname, "production"), capture_output=True, text=True, timeout=60,
        )
        try:
            parsed = json.loads(probe.stdout)
            items = parsed if isinstance(parsed, list) else parsed.get("agents", parsed)
            extra["agents_count"] = len(items) if isinstance(items, list) else None
            extra["agents_ids"] = [a.get("id") for a in items] if isinstance(items, list) else None
        except Exception as exc:  # noqa: BLE001
            extra["agents_probe_error"] = f"{type(exc).__name__}: {exc} body={probe.stdout[:300]}"
    api.stop()
    data = {
        "scenario": "PG_B_迁移后正常启动",
        "db": dbname,
        "alembic_exit": mig.returncode,
        "alembic_output_tail": (mig.stdout + mig.stderr)[-1200:],
        "alembic_heads_output": (heads_out.stdout + heads_out.stderr).strip(),
        "revision_after_migrate": revision(dbname),
        "tables_after": tables(dbname),
        "table_count": len(tables(dbname)),
        "checkpoint_tables": [t for t in tables(dbname) if t.startswith("checkpoint")],
        "startup": {"started": res.get("started"), "http": res.get("code"), "exit_code": res.get("exit_code")},
        "health_body": res.get("body"),
        "agents_probe": extra,
        "log_tail": api.log_path.read_text(errors="replace")[-2500:],
    }
    write(out, "result.json", data)
    return data


def scenario_c() -> dict[str, object]:
    out = ART / "C_pg_old_revision"
    dbname = "pr21_c"
    recreate(dbname)
    out.mkdir(parents=True, exist_ok=True)
    mig = alembic(dbname, "upgrade", "head")
    old = "c9d0e1f2a3b4"
    set_revision(dbname, old)
    api = Api(dbname, out)
    res = api.start(wait_seconds=40)
    api.stop()
    log = api.log_path.read_text(errors="replace")
    data = {
        "scenario": "PG_C_旧revision",
        "db": dbname,
        "alembic_exit": mig.returncode,
        "old_revision_used": old,
        "revision_after_mutation": revision(dbname),
        "startup": res,
        "tables_after": tables(dbname),
        "gate_message_present": "生产数据库迁移检查未通过" in log,
        "out_of_date_reported": "status=out_of_date" in log,
        "log_tail": log[-3000:],
    }
    write(out, "result.json", data)
    return data


def scenario_d() -> dict[str, object]:
    out = ART / "D_pg_runtime_drift"
    dbname = "pr21_d"
    recreate(dbname)
    out.mkdir(parents=True, exist_ok=True)
    mig = alembic(dbname, "upgrade", "head")
    head = revision(dbname)[0]
    api = Api(dbname, out)
    res = api.start(wait_seconds=45)
    before = {"http": res.get("code"), "body": res.get("body")}
    old = "c9d0e1f2a3b4"
    set_revision(dbname, old)
    code_old, body_old = health()
    set_revision(dbname, head)
    code_restored, body_restored = health()
    api.stop()
    data = {
        "scenario": "PG_D_运行期间迁移状态变化",
        "db": dbname,
        "alembic_exit": mig.returncode,
        "head_revision": head,
        "old_revision_used": old,
        "health_before": before,
        "health_after_change": {"http": code_old, "body": body_old},
        "health_after_restore": {"http": code_restored, "body": body_restored},
        "log_tail": api.log_path.read_text(errors="replace")[-2500:],
    }
    write(out, "result.json", data)
    return data


SCEN = {"A": scenario_a, "B": scenario_b, "C": scenario_c, "D": scenario_d}

if __name__ == "__main__":
    for key in sys.argv[1:] or list(SCEN):
        r = SCEN[key]()
        slim = {k: r.get(k) for k in (
            "scenario", "startup", "table_count", "alembic_version_present", "gate_message_present",
            "out_of_date_reported", "revision_after_migrate", "alembic_heads_output", "checkpoint_tables",
            "agents_probe", "health_after_change",
        ) if k in r}
        if r.get("health_body"):
            try:
                hb = json.loads(str(r["health_body"]))
                slim["health_ok"] = hb["ok"]
                slim["health_migrations"] = hb["database_migrations"]
                slim["checkpointer"] = hb["checkpointer"]
            except Exception:  # noqa: BLE001
                pass
        print(json.dumps(slim, ensure_ascii=False)[:1500])
