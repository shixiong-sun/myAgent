"""阶段六：Alembic 配置/迁移目录缺失时的行为。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path("/Users/sunchangpeng/myAgent-pr21")
SCRATCH = Path("/Users/sunchangpeng/.hermes/cache/scratch/pr21")
ART = REPO / "artifacts/pr21-production-migration-readiness/phase6_alembic_config"
PY = str(REPO / ".venv/bin/python")

for item in ("src", "config"):
    pass


def make_copy(name: str, *, with_ini: bool, with_migrations: bool) -> Path:
    dest = SCRATCH / "copies" / name
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    for sub in ("src", "config"):
        shutil.copytree(REPO / sub, dest / sub)
    for f in ("pyproject.toml", "README.md"):
        if (REPO / f).exists():
            shutil.copy2(REPO / f, dest / f)
    if with_ini:
        shutil.copy2(REPO / "alembic.ini", dest / "alembic.ini")
    if with_migrations:
        shutil.copytree(REPO / "migrations", dest / "migrations")
    return dest


def run_case(name: str, *, with_ini: bool, with_migrations: bool) -> dict[str, object]:
    dest = make_copy(name, with_ini=with_ini, with_migrations=with_migrations)
    out = ART / name
    out.mkdir(parents=True, exist_ok=True)
    db = SCRATCH / "db" / f"{name}.db"
    for suffix in ("", "-wal", "-shm"):
        Path(str(db) + suffix).unlink(missing_ok=True)
    env = dict(os.environ)
    env.update(
        {
            "PYTHONPATH": str(dest / "src"),
            "APP_ENV": "production",
            "DATABASE_URL": f"sqlite+aiosqlite:////{db}",
            "API_TOKEN": "<TEST_API_TOKEN>",
            "DEVICE_TOKEN": "<TEST_DEVICE_TOKEN>",
            "NOTIFY_CHANNEL": "log",
            "HOST": "127.0.0.1",
            "CHECKPOINT_DB": str(db.parent / "langgraph_checkpoints.db"),
            "EXECUTOR_IDEMPOTENCY_DB": str(db.parent / "executor_idempotency.db"),
            "INSTANCE_LOCK_NAME": f"pr21-{name}",
            "LOG_LEVEL": "INFO",
            "LC_ALL": "en_US.UTF-8",
        }
    )
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        env.pop(k, None)
    proc = subprocess.run(
        [PY, "-m", "uvicorn", "agent.api.main:app", "--host", "127.0.0.1", "--port", "18975"],
        cwd=dest, env=env, capture_output=True, text=True, timeout=120,
    )
    log = proc.stdout + proc.stderr
    (out / "uvicorn.log").write_text(log, encoding="utf-8")
    return {
        "case": name,
        "copy_root": str(dest),
        "alembic_ini_present": (dest / "alembic.ini").exists(),
        "migrations_dir_present": (dest / "migrations").exists(),
        "exit_code": proc.returncode,
        "gate_message_present": "生产数据库迁移检查未通过" in log,
        "configuration_error_reported": "status=configuration_error" in log,
        "error_line": next((l for l in log.splitlines() if "RuntimeError: 生产数据库迁移检查未通过" in l), None),
        "log_tail": log[-2500:],
    }


if __name__ == "__main__":
    results = {
        "no_alembic_ini": run_case("no_alembic_ini", with_ini=False, with_migrations=True),
        "no_migrations_dir": run_case("no_migrations_dir", with_ini=True, with_migrations=False),
    }
    ART.mkdir(parents=True, exist_ok=True)
    (ART / "result.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    for k, v in results.items():
        print(json.dumps({kk: v[kk] for kk in ("case", "exit_code", "gate_message_present", "error_line")}, ensure_ascii=False)[:800])
