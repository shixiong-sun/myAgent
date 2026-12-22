"""Phase 3 真实环境端到端测试的公共设施（隔离云端 + 真实 Mac 执行器 + PostgreSQL）。

只放测试代码，不改 src/。所有进程都跑在独立端口（127.0.0.1:8899）、独立 PostgreSQL 库
（myagent_e2e）与独立执行器状态文件（scratch 目录），不接触生产实例与生产库。
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import psycopg

ROOT = Path(__file__).resolve().parents[2]
SCRATCH = Path.home() / ".hermes/cache/scratch/p3real-e2e"
PG_BIN = Path.home() / ".hermes/cache/scratch/pginstall/bin"
PG_HOST = "127.0.0.1"
PG_PORT = 55432
PG_DB = "myagent_e2e"
PG_ADMIN_URL = f"postgresql://postgres@{PG_HOST}:{PG_PORT}/postgres"
PG_URL = f"postgresql://postgres@{PG_HOST}:{PG_PORT}/{PG_DB}"
DATABASE_URL_ASYNC = f"postgresql+asyncpg://postgres@{PG_HOST}:{PG_PORT}/{PG_DB}"
PYTHON = str(ROOT / ".venv/bin/python")
ARTIFACTS = ROOT / "artifacts/phase3-real-e2e"
PORT = 8899
BASE = f"http://127.0.0.1:{PORT}"
WS_URL = f"ws://127.0.0.1:{PORT}/ws/executor"
DEVICE_ID = "mac_p3e2e"
WORK_ROOT = SCRATCH / "work"
EXECUTOR_STATE = SCRATCH / "state"


def _dotenv() -> dict[str, str]:
    """解析仓库根 .env（测试专用值）。"""
    values: dict[str, str] = {}
    for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, raw = line.split("=", 1)
        values[key.strip()] = raw.strip().strip('"').strip("'")
    return values


ENV_DOT = _dotenv()
API_TOKEN = ENV_DOT["API_TOKEN"]
DEVICE_TOKEN = ENV_DOT["DEVICE_TOKEN"]
ALLOWED_ROOTS = ENV_DOT["ALLOWED_ROOTS"]


def now() -> str:
    """当前 UTC 时间（ISO8601，带毫秒）。"""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def ts_name() -> str:
    """产物目录名用的时间戳。"""
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


@dataclass
class Artifacts:
    """一个场景一次运行的产物目录与检查清单。"""

    scenario: str
    dir: Path
    checks: list[dict[str, Any]] = field(default_factory=list)
    commands: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def create(cls, scenario: str, suffix: str = "") -> Artifacts:
        """创建 artifacts/phase3-real-e2e/<scenario>/<ts>/ 目录。"""
        name = ts_name() + (f"-{suffix}" if suffix else "")
        path = ARTIFACTS / scenario / name
        path.mkdir(parents=True, exist_ok=True)
        return cls(scenario=scenario, dir=path)

    def write(self, name: str, content: str | bytes) -> Path:
        """写一个证据文件。"""
        target = self.dir / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content, encoding="utf-8")
        return target

    def write_json(self, name: str, data: Any) -> Path:
        """写 JSON 证据。"""
        return self.write(name, json.dumps(data, ensure_ascii=False, indent=2, default=str))

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        """记一条 PASS/FAIL 并打印。"""
        status = "PASS" if ok else "FAIL"
        self.checks.append({"name": name, "ok": bool(ok), "detail": detail})
        print(f"[{status}] {name} — {detail}", flush=True)
        return bool(ok)

    def run(
        self,
        argv: list[str] | str,
        *,
        shell: bool = False,
        timeout: int = 60,
        env: dict[str, str] | None = None,
        cwd: Path | None = None,
        label: str = "",
    ) -> subprocess.CompletedProcess[str]:
        """执行一条命令并把命令/退出码/输出写进 commands.log 与 artifacts。"""
        started = now()
        proc = subprocess.run(
            argv,
            shell=shell,
            capture_output=True,
            text=True,
            timeout=timeout,
            env={**os.environ, **(env or {})},
            cwd=str(cwd or ROOT),
            check=False,
        )
        entry = {
            "started": started,
            "label": label,
            "argv": argv if not shell else str(argv),
            "exit": proc.returncode,
            "stdout_tail": proc.stdout[-4000:],
            "stderr_tail": proc.stderr[-4000:],
        }
        self.commands.append(entry)
        self.write("commands.log", "\n".join(json.dumps(c, ensure_ascii=False) for c in self.commands) + "\n")
        return proc

    def summary(self, status: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        """汇总本轮结果并落盘 summary.json。"""
        payload = {
            "scenario": self.scenario,
            "status": status,
            "artifact_dir": str(self.dir),
            "checks": self.checks,
            "failed": [c["name"] for c in self.checks if not c["ok"]],
            **(extra or {}),
        }
        self.write_json("summary.json", payload)
        return payload


def http_call(method: str, path: str, body: Any = None, *, timeout: int = 240) -> tuple[int, Any]:
    """带令牌调用测试云端；HTTP 错误也解析为 (code, body)。"""
    url = f"{BASE}{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("X-API-Token", API_TOKEN)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - 本机测试地址
            raw = resp.read().decode()
            try:
                parsed = json.loads(raw) if raw.strip() else None
            except json.JSONDecodeError:
                parsed = raw
            return resp.status, parsed
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        try:
            parsed = json.loads(raw) if raw.strip() else None
        except json.JSONDecodeError:
            parsed = raw
        return exc.code, parsed
    except (urllib.error.URLError, OSError) as exc:
        return 0, f"{type(exc).__name__}: {exc}"


def pg_query(sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    """直连测试 PostgreSQL 查询（证据取自库，不靠 API 自述）。"""
    with psycopg.connect(PG_URL, autocommit=True, connect_timeout=5) as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return list(cur.fetchall())


def pg_exec(sql: str, params: tuple[Any, ...] = ()) -> int:
    """执行写语句（UPDATE/DELETE）并返回受影响行数。"""
    with psycopg.connect(PG_URL, autocommit=True, connect_timeout=5) as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return int(cur.rowcount or 0)


def pg_recreate_database() -> None:
    """重建测试库（drop + create），保证每个场景从干净库开始。"""
    with psycopg.connect(PG_ADMIN_URL, autocommit=True, connect_timeout=5) as conn:
        with conn.cursor() as cur:
            cur.execute("select pg_terminate_backend(pid) from pg_stat_activity where datname=%s", (PG_DB,))
            cur.execute(f'DROP DATABASE IF EXISTS "{PG_DB}"')
            cur.execute(f'CREATE DATABASE "{PG_DB}"')


def outbox_rows() -> list[dict[str, Any]]:
    """读执行器本地 SQLite Outbox 的所有行。"""
    db = EXECUTOR_STATE / "executor_idempotency.db"
    if not db.exists():
        return []
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        try:
            rows = conn.execute("SELECT * FROM agent_terminal_result_outbox ORDER BY created_at").fetchall()
        except sqlite3.OperationalError:
            return []
        return [dict(r) for r in rows]
    finally:
        conn.close()


def port_open(port: int = PORT, timeout: float = 0.6) -> bool:
    """探测测试端口是否可连（真实 TCP 连接）。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        return sock.connect_ex(("127.0.0.1", port)) == 0


class CloudProc:
    """隔离测试云端进程（uvicorn，可用 ack 闸门做可控故障注入）。"""

    def __init__(self, art: Artifacts, name: str = "cloud") -> None:
        """登记场景产物与日志文件名（尚未启动进程）。"""
        self.art = art
        self.name = name
        self.proc: subprocess.Popen[str] | None = None
        self.log = art.dir / f"{name}.log"
        self.started_at = ""
        self.killed_at = ""

    def start(self, *, gate_mode: str = "none", gate_dir: Path | None = None) -> None:
        """启动云端（真实 uvicorn 进程；gate_mode 非 none 时用带闸门的启动器）。"""
        env = {
            **os.environ,
            "LC_ALL": "en_US.UTF-8",
            "LANG": "en_US.UTF-8",
            "PYTHONUNBUFFERED": "1",
            "PORT": str(PORT),
            "HOST": "127.0.0.1",
            "DATABASE_URL": DATABASE_URL_ASYNC,
            "ALLOWED_ROOTS": ALLOWED_ROOTS,
            "API_TOKEN": API_TOKEN,
            "DEVICE_TOKEN": DEVICE_TOKEN,
            "NOTIFY_CHANNEL": "log",
            "P3_ACK_GATE": gate_mode,
            "P3_GATE_DIR": str(gate_dir or self.art.dir / "gate"),
        }
        if gate_mode == "none":
            argv = [PYTHON, "-m", "uvicorn", "agent.api.main:app", "--host", "127.0.0.1", "--port", str(PORT)]
        else:
            argv = [PYTHON, str(ROOT / "scripts/e2e_phase3_real/cloud_with_ack_gate.py")]
        self._log_handle = self.log.open("a", encoding="utf-8")
        self.proc = subprocess.Popen(  # noqa: S603
            argv, cwd=str(ROOT), env=env, stdout=self._log_handle, stderr=subprocess.STDOUT, text=True,
            start_new_session=True,
        )
        self.started_at = now()
        self.art.commands.append(
            {"started": self.started_at, "label": f"{self.name} start", "argv": argv, "gate": gate_mode}
        )
        self.art.write("commands.log", "\n".join(json.dumps(c, ensure_ascii=False) for c in self.art.commands) + "\n")

    def wait_healthy(self, timeout: float = 60.0) -> bool:
        """轮询 /health 直到返回 200。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.proc is not None and self.proc.poll() is not None:
                return False
            code, _ = http_call("GET", "/health", timeout=3)
            if code == 200:
                return True
            time.sleep(0.5)
        return False

    def is_alive(self) -> bool:
        """进程是否仍存活。"""
        return self.proc is not None and self.proc.poll() is None

    def kill9(self) -> int:
        """真实 SIGKILL 云端进程并返回其退出码（-9）。"""
        assert self.proc is not None
        pid = self.proc.pid
        os.kill(pid, signal.SIGKILL)
        rc = self.proc.wait(timeout=15)
        self.killed_at = now()
        self._log_handle.close()
        self.art.commands.append({"started": self.killed_at, "label": f"{self.name} kill -9", "pid": pid, "exit": rc})
        self.art.write("commands.log", "\n".join(json.dumps(c, ensure_ascii=False) for c in self.art.commands) + "\n")
        return rc

    def stop(self) -> None:
        """优雅停止云端进程（幂等）。"""
        if self.proc is None:
            return
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=10)
        try:
            self._log_handle.close()
        except Exception:
            pass
        self.proc = None


class ExecProc:
    """真实 Mac 执行器进程（独立状态文件，独立 device_id）。"""

    def __init__(self, art: Artifacts, name: str = "executor") -> None:
        """登记场景产物与日志文件名（尚未启动进程）。"""
        self.art = art
        self.name = name
        self.proc: subprocess.Popen[str] | None = None
        self.log = art.dir / f"{name}.log"
        self.pid: int | None = None
        self._log_handle: Any = None

    def start(self) -> None:
        """启动执行器进程（不自动重启，方便场景 C 真杀真起）。"""
        env = {
            **os.environ,
            "LC_ALL": "en_US.UTF-8",
            "LANG": "en_US.UTF-8",
            "PYTHONUNBUFFERED": "1",
            "EXECUTOR_IDEMPOTENCY_DB": str(EXECUTOR_STATE / "executor_idempotency.db"),
            "ALLOWED_ROOTS": ALLOWED_ROOTS,
            "AGENT_CONFIG_LOCAL_PATH": str(ROOT / "config/agents.local.yaml"),
        }
        argv = [
            PYTHON, "-m", "agent.executor",
            "--url", WS_URL, "--token", DEVICE_TOKEN,
            "--device-id", DEVICE_ID, "--name", "MacBook Air P3 E2E",
        ]
        self._log_handle = self.log.open("a", encoding="utf-8")
        self.proc = subprocess.Popen(  # noqa: S603
            argv, cwd=str(ROOT), env=env, stdout=self._log_handle, stderr=subprocess.STDOUT, text=True,
            start_new_session=True,
        )
        self.pid = self.proc.pid
        self.art.commands.append({"started": now(), "label": f"{self.name} start", "argv": argv, "pid": self.pid})
        self.art.write("commands.log", "\n".join(json.dumps(c, ensure_ascii=False) for c in self.art.commands) + "\n")

    def wait_registered(self, timeout: float = 40.0) -> bool:
        """等待云端 /health 看到 devices_online>=1。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.proc is not None and self.proc.poll() is not None:
                return False
            code, data = http_call("GET", "/health", timeout=3)
            if code == 200 and isinstance(data, dict) and int(data.get("devices_online") or 0) >= 1:
                return True
            time.sleep(0.5)
        return False

    def kill9(self) -> dict[str, Any]:
        """对执行器进程发真实 kill -9，并记录进程消失证据。"""
        assert self.proc is not None and self.pid is not None
        pid = self.pid
        os.kill(pid, signal.SIGKILL)
        rc = self.proc.wait(timeout=15)
        self._log_handle.close()
        ps_after = subprocess.run(["ps", "-p", str(pid), "-o", "pid,stat,command"], capture_output=True, text=True, check=False)
        ev = {
            "pid": pid, "killed_at": now(), "exit_code": rc,
            "ps_after_exit": ps_after.returncode, "ps_after_stdout": ps_after.stdout.strip(),
        }
        self.art.commands.append({"started": ev["killed_at"], "label": f"{self.name} kill -9", "pid": pid, "exit": rc})
        self.art.write("commands.log", "\n".join(json.dumps(c, ensure_ascii=False) for c in self.art.commands) + "\n")
        self.art.write_json(f"kill9_evidence_{pid}.json", ev)
        self.proc = None
        return ev

    def stop(self) -> None:
        """优雅停止执行器（幂等）。"""
        if self.proc is None:
            return
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=10)
        try:
            self._log_handle.close()
        except Exception:
            pass
        self.proc = None


def cleanup_processes() -> None:
    """兜底清理本测试遗留的云端/执行器进程（按测试专用端口与参数匹配）。"""
    for pattern in (
        f"uvicorn agent.api.main:app --host 127.0.0.1 --port {PORT}",
        "cloud_with_ack_gate.py",
        f"agent.executor --url {WS_URL}",
    ):
        subprocess.run(["pkill", "-f", pattern], check=False, capture_output=True)


def reset_executor_state() -> None:
    """清空执行器本地 SQLite 状态（每轮场景从空 Outbox 开始）。"""
    for name in ("executor_idempotency.db", "executor_idempotency.db-wal", "executor_idempotency.db-shm"):
        (EXECUTOR_STATE / name).unlink(missing_ok=True)


def env_snapshot() -> dict[str, Any]:
    """采集版本与 commit 证据（场景 meta）。"""
    def git(*args: str) -> str:
        out = subprocess.run(["git", *args], cwd=str(ROOT), capture_output=True, text=True, check=False)
        return out.stdout.strip()

    mac_ver = subprocess.run(["sw_vers"], capture_output=True, text=True, check=False).stdout.strip()
    pg_ver = subprocess.run(
        [str(PG_BIN / "psql"), "-h", PG_HOST, "-p", str(PG_PORT), "-U", "postgres", "-d", "postgres", "-tAc", "select version()"],
        capture_output=True, text=True, check=False,
    ).stdout.strip()
    return {
        "collected_at": now(),
        "mac_os": mac_ver,
        "mac_agent_commit": git("rev-parse", "HEAD"),
        "mac_agent_branch": git("rev-parse", "--abbrev-ref", "HEAD"),
        "cloud_commit": git("rev-parse", "HEAD"),
        "cloud_branch": git("rev-parse", "--abbrev-ref", "HEAD"),
        "postgres_version": pg_ver,
        "postgres_url": PG_URL,
        "cloud_deploy": f"uvicorn 单进程 127.0.0.1:{PORT}（隔离库 {PG_DB}，测试专用令牌，NOTIFY_CHANNEL=log）",
        "agent_launch": f"{PYTHON} -m agent.executor --url {WS_URL} --device-id {DEVICE_ID}（独立进程，非 launchd）",
        "logs": str(SCRATCH / "logs"),
        "artifacts": str(ARTIFACTS),
        "allowed_roots": ALLOWED_ROOTS,
        "network_control": "pfctl（需管理员授权）",
    }


def db_snapshot() -> dict[str, Any]:
    """快照关键业务表（证据取自 PG 本身）。"""
    def rows(sql: str) -> list[dict[str, Any]]:
        with psycopg.connect(PG_URL, autocommit=True, connect_timeout=5) as conn:
            with conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute(sql)
                return [dict(r) for r in cur.fetchall()]

    snap: dict[str, Any] = {}
    for table in ("tasks", "subtasks", "agent_runs", "agent_result_receipts", "agent_retry_intents", "agents"):
        try:
            snap[table] = rows(f"SELECT * FROM {table} ORDER BY 1")
        except Exception as exc:  # noqa: BLE001 - 缺表时记录原因而不是中断
            conn_err = str(exc).splitlines()[0][:200]
            snap[table] = {"error": conn_err}
    snap["_captured_at"] = now()
    return snap


def wait_until(predicate: Any, timeout: float = 60.0, interval: float = 0.5, what: str = "条件") -> bool:
    """轮询等待条件成立，返回是否等到（不抛异常）。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if predicate():
                return True
        except Exception:  # noqa: BLE001 - 轮询期间的瞬时异常忽略
            pass
        time.sleep(interval)
    print(f"  （等待超时：{what}）", file=sys.stderr, flush=True)
    return False


def ensure_dirs() -> None:
    """确保 scratch 目录存在。"""
    for path in (WORK_ROOT, EXECUTOR_STATE, ARTIFACTS, SCRATCH / "logs"):
        path.mkdir(parents=True, exist_ok=True)
    shutil.copy2  # 保持 import 使用（占位避免未用告警）
