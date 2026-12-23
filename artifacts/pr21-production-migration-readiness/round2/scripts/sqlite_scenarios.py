"""PR21 SQLite 生产迁移门禁真实验证驱动脚本（独立测试库 + 真实 uvicorn 进程）。

用法：python sqlite_scenarios.py <scenario>   scenario in A..G
所有产物写入 artifacts/pr21-production-migration-readiness/db/sqlite_<scenario>/
"""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path("/Users/sunchangpeng/myAgent-pr21")
SCRATCH = Path("/Users/sunchangpeng/.hermes/cache/scratch/pr21/round2/scratch")
ART = REPO / "artifacts/pr21-production-migration-readiness/round2"
PY = "/Users/sunchangpeng/myAgent-pr21/.venv/bin/python"
PORT = 18961

API_TOKEN = "pr21-api-token-0123456789abcdef"
DEVICE_TOKEN = "pr21-device-token-fedcba9876543210"


def base_env(db_path: Path, app_env: str) -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "PYTHONPATH": str(REPO / "src"),
            "APP_ENV": app_env,
            "DATABASE_URL": f"sqlite+aiosqlite:////{db_path}",
            "API_TOKEN": API_TOKEN,
            "DEVICE_TOKEN": DEVICE_TOKEN,
            "NOTIFY_CHANNEL": "log",
            "HOST": "127.0.0.1",
            "PORT": str(PORT),
            "CHECKPOINT_DB": str(db_path.parent / "langgraph_checkpoints.db"),
            "EXECUTOR_IDEMPOTENCY_DB": str(db_path.parent / "executor_idempotency.db"),
            "INSTANCE_LOCK_NAME": f"pr21-{db_path.stem}",
            "LOG_LEVEL": "INFO",
            "LC_ALL": "en_US.UTF-8",
        }
    )
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        env.pop(k, None)
    return env


def alembic(db_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = base_env(db_path, "development")
    env["APP_ENV"] = "production"
    return subprocess.run(
        [PY, "-m", "alembic", *args],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
    )


def tables(db_path: Path) -> list[str]:
    if not db_path.exists():
        return ["<file-not-exists>"]
    con = sqlite3.connect(db_path)
    try:
        rows = con.execute("select name from sqlite_master where type='table' order by name").fetchall()
        return [r[0] for r in rows]
    finally:
        con.close()


def revision_rows(db_path: Path) -> list[str]:
    if not db_path.exists():
        return []
    con = sqlite3.connect(db_path)
    try:
        try:
            rows = con.execute("select version_num from alembic_version").fetchall()
        except sqlite3.OperationalError:
            return []
        return [r[0] for r in rows]
    finally:
        con.close()


def set_revision(db_path: Path, value: str | None) -> None:
    con = sqlite3.connect(db_path)
    try:
        con.execute("create table if not exists alembic_version (version_num VARCHAR(32) NOT NULL)")
        con.execute("delete from alembic_version")
        if value is not None:
            con.execute("insert into alembic_version (version_num) values (?)", (value,))
        con.commit()
    finally:
        con.close()


def health(timeout: float = 3.0) -> tuple[int | None, str]:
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
    def __init__(self, db_path: Path, app_env: str, out_dir: Path) -> None:
        self.db_path = db_path
        self.app_env = app_env
        self.out_dir = out_dir
        self.proc: subprocess.Popen[bytes] | None = None
        self.log_path = out_dir / "uvicorn.log"

    def start(self, wait_seconds: float = 25.0) -> dict[str, object]:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        logf = open(self.log_path, "wb")
        self.proc = subprocess.Popen(
            [PY, "-m", "uvicorn", "agent.api.main:app", "--host", "127.0.0.1", "--port", str(PORT), "--log-level", "info"],
            cwd=REPO,
            env=base_env(self.db_path, self.app_env),
            stdout=logf,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        deadline = time.time() + wait_seconds
        result: dict[str, object] = {"started": False, "code": None, "body": ""}
        while time.time() < deadline:
            if self.proc.poll() is not None:
                result["exit_code"] = self.proc.returncode
                result["started"] = False
                return result
            code, body = health(timeout=1.0)
            if code is not None:
                result.update({"started": True, "code": code, "body": body})
                return result
            time.sleep(0.3)
        result["exit_code"] = None
        result["started"] = False
        return result

    def stop(self) -> None:
        if self.proc is None:
            return
        try:
            os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
            self.proc.wait(timeout=10)
        self.proc = None


def write_json(out_dir: Path, name: str, data: object) -> None:
    (out_dir / name).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def prepare(name: str) -> tuple[Path, Path]:
    out_dir = ART / "db" / f"sqlite_{name}"
    out_dir.mkdir(parents=True, exist_ok=True)
    db_path = SCRATCH / "db" / f"{name}.db"
    for suffix in ("", "-wal", "-shm"):
        Path(str(db_path) + suffix).unlink(missing_ok=True)
    (SCRATCH / "db").mkdir(parents=True, exist_ok=True)
    return db_path, out_dir
