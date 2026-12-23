"""阶段六：迁移中断/中途状态后的行为与再次启动。"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, "/Users/sunchangpeng/.hermes/cache/scratch/pr21")

from sqlite_scenarios import Api, SCRATCH, base_env, prepare, revision_rows, tables, write_json  # noqa: E402

ART = Path("/Users/sunchangpeng/myAgent-pr21/artifacts/pr21-production-migration-readiness/phase6_interrupted")
PY = "/Users/sunchangpeng/myAgent-pr21/.venv/bin/python"


def kill_mid_upgrade() -> dict[str, object]:
    db, out = prepare("phase6_killed_upgrade")
    out = ART / "killed_upgrade"
    out.mkdir(parents=True, exist_ok=True)
    env = base_env(db, "production")
    env['PYTHONPATH'] = str(Path('/Users/sunchangpeng/myAgent-pr21/src'))
    p = subprocess.Popen(
        [PY, "-m", "alembic", "upgrade", "head"], cwd="/Users/sunchangpeng/myAgent-pr21",
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True,
    )
    time.sleep(0.35)
    killed = False
    if p.poll() is None:
        os.killpg(os.getpgid(p.pid), signal.SIGKILL)
        killed = True
    out_text = p.stdout.read() if p.stdout else ""
    p.wait(timeout=20)
    rev = revision_rows(db)
    tbls = tables(db)
    api = Api(db, "production", out)
    start_after_kill = api.start(wait_seconds=25)
    api.stop()
    # 再执行一次 upgrade head 看能否自愈
    retry = subprocess.run([PY, "-m", "alembic", "upgrade", "head"], cwd="/Users/sunchangpeng/myAgent-pr21",
                           env=env, capture_output=True, text=True, timeout=300)
    rev_after_retry = revision_rows(db)
    api2 = Api(db, "production", out)
    api2.log_path = out / "uvicorn_after_retry.log"
    start_after_retry = api2.start(wait_seconds=40)
    api2.stop()
    data = {
        "scenario": "phase6_迁移被SIGKILL中断",
        "killed_by_test": killed,
        "alembic_exit": p.returncode,
        "revision_after_kill": rev,
        "tables_after_kill": tbls,
        "startup_after_kill": {"started": start_after_kill.get("started"), "exit_code": start_after_kill.get("exit_code"), "http": start_after_kill.get("code")},
        "retry_alembic_exit": retry.returncode,
        "retry_output_tail": (retry.stdout + retry.stderr)[-800:],
        "revision_after_retry": rev_after_retry,
        "startup_after_retry": {"started": start_after_retry.get("started"), "exit_code": start_after_retry.get("exit_code"), "http": start_after_retry.get("code")},
        "log_tail": api.log_path.read_text(errors="replace")[-1500:],
    }
    write_json(out, "result.json", data)
    return data


def mid_chain_revision() -> dict[str, object]:
    db, _ = prepare("phase6_mid_chain")
    out = ART / "mid_chain"
    out.mkdir(parents=True, exist_ok=True)
    env = base_env(db, "production")
    env['PYTHONPATH'] = str(Path('/Users/sunchangpeng/myAgent-pr21/src'))
    hist = subprocess.run([PY, "-m", "alembic", "history"], cwd="/Users/sunchangpeng/myAgent-pr21", env=env, capture_output=True, text=True, timeout=60)
    entries = [l for l in hist.stdout.splitlines() if "->" in l]
    mid = entries[len(entries) // 2].split("->")[0].strip() if entries else None
    mig = subprocess.run([PY, "-m", "alembic", "upgrade", mid], cwd="/Users/sunchangpeng/myAgent-pr21", env=env, capture_output=True, text=True, timeout=300)
    rev = revision_rows(db)
    api = Api(db, "production", out)
    res = api.start(wait_seconds=25)
    api.stop()
    log = api.log_path.read_text(errors="replace")
    data = {
        "scenario": "phase6_迁移链中途revision",
        "mid_revision": mid,
        "alembic_upgrade_exit": mig.returncode,
        "revision_in_db": rev,
        "table_count": len(tables(db)),
        "startup": {"started": res.get("started"), "exit_code": res.get("exit_code"), "http": res.get("code")},
        "out_of_date_reported": "status=out_of_date" in log,
        "log_tail": log[-1500:],
    }
    write_json(out, "result.json", data)
    return data


if __name__ == "__main__":
    for fn in (kill_mid_upgrade, mid_chain_revision):
        r = fn()
        print(json.dumps({k: v for k, v in r.items() if k not in ("log_tail", "tables_after_kill", "retry_output_tail")}, ensure_ascii=False)[:1200])
