"""PR #11 真实链路 harness：真实 uvicorn 子进程 + 真实执行器子进程 + 真实 SQLite。

所有场景都走真实 TCP/WS/HTTP + 真实子进程；Agent 用受控 stub（不产生 LLM 费用）。
"""

from __future__ import annotations

import shutil
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

import httpx

REPO = Path("/Users/sunchangpeng/myAgent-pr11")
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "src"))

from tests.integration_tests.real_process_helpers import (  # noqa: E402
    E2E_API_TOKEN,
    E2E_DEVICE_ID,
    E2E_DEVICE_TOKEN,
    build_process_env,
    free_port,
    insert_approved_task,
    start_executor,
    start_uvicorn,
    wait_for_health,
)

SCRATCH = Path("/Users/sunchangpeng/.hermes/cache/scratch/pr11/round1")
PY = str(REPO / ".venv/bin/python")
STUB = str(Path(__file__).resolve().parent / "pr11_stub_agent.py")
HEADERS = {"X-API-Token": E2E_API_TOKEN}
CAPABILITY = "pr11_cap"
AGENT_ID = "pr11_agent"


def write_configs(tmp: Path) -> tuple[Path, Path]:
    """写云端与执行器两份配置：同一个 Agent id pr11_agent（host + cli）。"""
    cloud = tmp / "agents_cloud.yaml"
    local = tmp / "agents_local.yaml"
    bin_dir = tmp / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    stub_exec = bin_dir / "hermes"
    stub_src = Path(STUB).read_text(encoding="utf-8")
    stub_src = stub_src.replace(
        "#!/usr/bin/env python3", f"#!{PY}", 1
    )
    stub_exec.write_text(stub_src, encoding="utf-8")
    stub_exec.chmod(0o755)
    cloud.write_text(
        "agents:\n"
        f"  - id: {AGENT_ID}\n"
        "    name: PR11 Host Agent\n"
        "    adapter_type: host\n"
        "    capabilities:\n"
        f"      - {CAPABILITY}\n"
        "    config:\n"
        '      device_id: ""\n'
        "    max_concurrency: 4\n"
        "    timeout_seconds: 120\n"
        "    permission_ceiling: {writes: false, bash: false}\n",
        encoding="utf-8",
    )
    local.write_text(
        "agents:\n"
        f"  - id: {AGENT_ID}\n"
        "    name: PR11 Local Agent\n"
        "    adapter_type: cli\n"
        "    capabilities:\n"
        f"      - {CAPABILITY}\n"
        "    config:\n"
        f'      command: ["{stub_exec}", "{{prompt}}"]\n'
        "      bash_args: []\n"
        "    max_concurrency: 4\n"
        "    timeout_seconds: 120\n",
        encoding="utf-8",
    )
    return cloud, local


def make_env(tmp: Path, cloud_yaml: Path, local_yaml: Path, db_path: Path) -> dict[str, str]:
    bin_dir = tmp / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    return build_process_env(
        bin_dir=bin_dir,
        agents_yaml=cloud_yaml,
        db_path=db_path,
        checkpoint_db=tmp / "checkpoints.db",
        idempotency_db=tmp / "executor_idem.db",
        extra={
            "AGENT_CONFIG_LOCAL_PATH": str(local_yaml),
            "ALLOWED_ROOTS": str(tmp),
            "PR11_STUB_LOG": str(tmp / "stub_args.log"),
            "LOG_LEVEL": "INFO",
        },
    )


def wait_devices_online(proc: Any, port: int, timeout: float = 40.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: Any = None
    while time.monotonic() < deadline:
        if not proc.alive():
            raise AssertionError(f"执行器提前退出\n{proc.logs()}")
        try:
            response = httpx.get(f"http://127.0.0.1:{port}/health", timeout=2.0, trust_env=False)
            if response.status_code == 200:
                last = response.json()
                if int(last.get("devices_online") or 0) >= 1:
                    return last
        except Exception:
            pass
        time.sleep(0.2)
    raise AssertionError(f"执行器未上线: health={last}\n{proc.logs()}")


class Stack:
    """一套真实云端 + 真实执行器栈（临时 SQLite、临时端口）。"""

    def __init__(self, root: Path, *, log_prefix: str = "cloud") -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.port = free_port()
        self.db_path = self.root / "pr11.db"
        self.cloud_yaml, self.local_yaml = write_configs(self.root)
        self.env = make_env(self.root, self.cloud_yaml, self.local_yaml, self.db_path)
        self.cloud: Any = None
        self.executor: Any = None
        self.cloud_log = self.root / f"{log_prefix}.log"
        self.executor_log = self.root / "executor.log"
        self.workdir = self.root / "work"
        self.workdir.mkdir(exist_ok=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self, *, with_executor: bool = True) -> None:
        self.cloud = start_uvicorn(self.port, self.env, self.cloud_log)
        wait_for_health(self.cloud, self.base_url, E2E_API_TOKEN, timeout=40.0)
        if with_executor:
            self.executor = start_executor(
                f"ws://127.0.0.1:{self.port}/ws/executor", self.env, self.executor_log
            )
            wait_devices_online(self.executor, self.port)

    def stop_executor(self) -> None:
        if self.executor is not None:
            self.executor.stop()
            self.executor = None

    def stop_cloud(self) -> None:
        if self.cloud is not None:
            self.cloud.stop()
            self.cloud = None

    def stop(self) -> None:
        self.stop_executor()
        self.stop_cloud()

    # ---------------------------------------------------------------- HTTP
    def http(self) -> httpx.Client:
        return httpx.Client(
            base_url=self.base_url, headers=HEADERS, timeout=20.0, trust_env=False
        )

    def seed_and_approve(
        self,
        task_id: str,
        subtasks: list[dict[str, Any]],
        *,
        user_input: str | None = None,
    ) -> str:
        plan_hash = insert_approved_task(
            self.db_path,
            task_id=task_id,
            subtasks=subtasks,
            working_directory=str(self.workdir),
        )
        if user_input:
            con = sqlite3.connect(self.db_path, timeout=10)
            try:
                con.execute("UPDATE tasks SET user_input = ? WHERE id = ?", (user_input, task_id))
                con.commit()
            finally:
                con.close()
        with self.http() as client:
            response = client.post(f"/api/tasks/{task_id}/approve", json={"comment": "PR11 e2e"})
            assert response.status_code == 200, response.text
        return plan_hash

    def wait_terminal(self, task_id: str, timeout: float = 90.0) -> dict[str, Any]:
        terminal = {"succeeded", "failed", "partial", "rejected", "cancelled"}
        deadline = time.monotonic() + timeout
        last: dict[str, Any] = {}
        with self.http() as client:
            while time.monotonic() < deadline:
                response = client.get(f"/api/tasks/{task_id}")
                assert response.status_code == 200, response.text
                last = response.json()
                if last.get("status") in terminal:
                    return last
                time.sleep(0.2)
        return last

    def api_logs(
        self, task_id: str, *, limit: int | None = None, after_id: int | None = None, token: str | None = None
    ) -> tuple[int, Any]:
        params: dict[str, Any] = {}
        if limit is not None:
            params["limit"] = limit
        if after_id is not None:
            params["after_id"] = after_id
        headers = {"X-API-Token": token} if token is not None else HEADERS
        with httpx.Client(base_url=self.base_url, headers=headers, timeout=20.0, trust_env=False) as client:
            response = client.get(f"/api/tasks/{task_id}/logs", params=params)
            try:
                body = response.json()
            except Exception:
                body = response.text
            return response.status_code, body

    # ---------------------------------------------------------------- DB
    def db_rows(self, sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        con = sqlite3.connect(self.db_path, timeout=10)
        try:
            con.row_factory = sqlite3.Row
            rows = con.execute(sql, params).fetchall()
            return [tuple(row) for row in rows]
        finally:
            con.close()

    def logs_of_task(self, task_id: str) -> list[dict[str, Any]]:
        con = sqlite3.connect(self.db_path, timeout=10)
        try:
            con.row_factory = sqlite3.Row
            rows = con.execute(
                "SELECT id, task_id, kind, level, message, run_id, subtask_id, agent_id, device_id "
                "FROM execution_logs WHERE task_id = ? ORDER BY id",
                (task_id,),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            con.close()

    def task_meta(self, task_id: str) -> dict[str, Any]:
        con = sqlite3.connect(self.db_path, timeout=10)
        try:
            con.row_factory = sqlite3.Row
            task = con.execute("SELECT id, status, error FROM tasks WHERE id = ?", (task_id,)).fetchone()
            subtasks = con.execute(
                "SELECT id, status, error, result FROM subtasks WHERE task_id = ? ORDER BY seq", (task_id,)
            ).fetchall()
            runs = con.execute(
                "SELECT id, subtask_id, agent_id, status, exit_code, error FROM agent_runs WHERE task_id = ? ORDER BY rowid",
                (task_id,),
            ).fetchall()
            return {
                "task": dict(task) if task else None,
                "subtasks": [dict(r) for r in subtasks],
                "runs": [dict(r) for r in runs],
            }
        finally:
            con.close()

    def write_logs_to(self, dest: Path) -> None:
        dest.mkdir(parents=True, exist_ok=True)
        if self.cloud_log.exists():
            shutil.copyfile(self.cloud_log, dest / "cloud.log")
        if self.executor_log.exists():
            shutil.copyfile(self.executor_log, dest / "executor.log")


def read_json(path: Path) -> Any:
    import json

    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, data: Any) -> None:
    import json

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def clean_dir(path: Path) -> Path:
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True, exist_ok=True)
    return path
