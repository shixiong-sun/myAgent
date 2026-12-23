"""PR #16 真实 Mac E2E harness（真实 uvicorn + 真实执行器子进程 + 真实 SQLite spool + 真实 WS 代理）。

云代码与 Mac 代码可分别指定（兼容性矩阵）：
  PR16_CLOUD_SRC  云端 import 路径（默认本仓库 src）
  PR16_MAC_REPO   执行器 git 归档来源仓库（默认本仓库）
运行脚本时必须把对应 cloud src 放到 PYTHONPATH 第一位。
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Any

REPO = Path("/Users/sunchangpeng/myAgent-pr16")
PR12_REPO = Path("/Users/sunchangpeng/myAgent-pr12")
SCRATCH = Path("/Users/sunchangpeng/.hermes/cache/scratch/pr16/round1")
PY = os.environ.get("PR16_PY") or str(REPO / ".venv/bin/python")
MAC_REPO = Path(os.environ.get("PR16_MAC_REPO") or REPO)
CLOUD_SRC = Path(os.environ.get("PR16_CLOUD_SRC") or (REPO / "src"))
API_TOKEN = "<TEST_API_TOKEN>ij"
DEVICE_TOKEN = "<TEST_DEVICE_TOKEN>"
DEVICE_ID = "mac_pr16_real"


def clean_root(root: Path) -> None:
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True, exist_ok=True)


class Proxy:
    def __init__(self, listen_port: int, cloud_port: int) -> None:
        self.listen_port = listen_port
        self.cloud_port = cloud_port
        self.state: dict[str, Any] = {
            "down": False,
            "drop_ack": False,
            "logs_from_host": 0,
            "log_ids_from_host": [],
            "distinct_log_ids": set(),
            "acks_to_host": 0,
            "acks_dropped": 0,
            "cuts": 0,
            "upstream_types": [],
            "downstream_types": [],
            "agent_failed_payloads": [],
            "agent_cancelled_payloads": [],
            "agent_started_payloads": [],
            "agent_completed_payloads": [],
            "agent_cancel_payloads": [],
            "agent_run_payloads": [],
            "ack_payloads": [],
            "relay_errors": [],
        }
        self._connections: list[tuple[Any, Any]] = []
        self._server: Any = None

    async def start(self) -> None:
        import websockets

        proxy = self

        async def handler(client_ws: Any) -> None:
            if proxy.state["down"]:
                await client_ws.close(code=1013, reason="network down")
                return
            path = client_ws.request.path
            try:
                cloud_ws = await websockets.connect(f"ws://127.0.0.1:{proxy.cloud_port}{path}")
            except Exception:
                await client_ws.close()
                return
            proxy._connections.append((client_ws, cloud_ws))

            async def c2s() -> None:
                try:
                    async for raw in client_ws:
                        if isinstance(raw, str):
                            try:
                                msg = json.loads(raw)
                            except Exception:
                                msg = {}
                            mtype = msg.get("type")
                            payload = msg.get("payload") or {}
                            proxy.state["upstream_types"].append(mtype)
                            if mtype in ("agent.log", "agent.progress"):
                                proxy.state["logs_from_host"] += 1
                                lid = payload.get("log_id")
                                if lid:
                                    proxy.state["log_ids_from_host"].append(
                                        {"t": round(time.monotonic(), 3), "log_id": str(lid)}
                                    )
                                    proxy.state["distinct_log_ids"].add(str(lid))
                            elif mtype == "agent.failed":
                                proxy.state["agent_failed_payloads"].append(payload)
                            elif mtype == "agent.cancelled":
                                proxy.state["agent_cancelled_payloads"].append(payload)
                            elif mtype == "agent.started":
                                proxy.state["agent_started_payloads"].append(payload)
                            elif mtype == "agent.completed":
                                proxy.state["agent_completed_payloads"].append(payload)
                        await cloud_ws.send(raw)
                except Exception as exc:  # noqa: BLE001
                    proxy.state["relay_errors"].append(f"c2s:{type(exc).__name__}")
                finally:
                    try:
                        await cloud_ws.close()
                    except Exception:
                        pass

            async def s2c() -> None:
                try:
                    async for raw in cloud_ws:
                        if isinstance(raw, str):
                            try:
                                msg = json.loads(raw)
                            except Exception:
                                msg = {}
                            mtype = msg.get("type")
                            payload = msg.get("payload") or {}
                            proxy.state["downstream_types"].append(mtype)
                            if mtype == "agent.log_ack":
                                if proxy.state["drop_ack"]:
                                    proxy.state["acks_dropped"] += 1
                                    continue
                                proxy.state["acks_to_host"] += 1
                                proxy.state["ack_payloads"].append(payload)
                            elif mtype == "agent.cancel":
                                proxy.state["agent_cancel_payloads"].append(payload)
                            elif mtype == "agent.run":
                                proxy.state["agent_run_payloads"].append(payload)
                        await client_ws.send(raw)
                except Exception as exc:  # noqa: BLE001
                    proxy.state["relay_errors"].append(f"s2c:{type(exc).__name__}")
                finally:
                    try:
                        await client_ws.close()
                    except Exception:
                        pass

            await asyncio.gather(c2s(), s2c(), return_exceptions=True)

        self._server = await websockets.serve(handler, "127.0.0.1", self.listen_port)

    async def inject_to_clients(self, message: dict[str, Any]) -> int:
        """由代理直接向执行器（client 侧）发送一条云端下行消息（模拟恶意/畸形云端）。"""
        sent = 0
        for client_ws, _cloud_ws in list(self._connections):
            try:
                await client_ws.send(json.dumps(message))
                sent += 1
            except Exception:
                pass
        return sent

    async def cut(self) -> None:
        self.state["down"] = True
        conns = list(self._connections)
        self._connections.clear()
        for client_ws, cloud_ws in conns:
            for ws in (client_ws, cloud_ws):
                try:
                    await ws.close()
                except Exception:
                    pass
        self.state["cuts"] += 1

    def restore(self) -> None:
        self.state["down"] = False

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            try:
                await self._server.wait_closed()
            except Exception:
                pass


def prepare_repo_copy(dest: Path, stub_lines: int, stub_delay: str, stub_sleep: str | None = None) -> Path:
    """从 MAC_REPO 归档代码到临时目录，并把本地 hermes 命令改为可控 stub。"""
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    archive = subprocess.run(["git", "-C", str(MAC_REPO), "archive", "HEAD"], capture_output=True, check=True)
    subprocess.run(["tar", "-x", "-C", str(dest)], input=archive.stdout, check=True)
    stub = dest / "bin" / "hermes"
    stub.parent.mkdir(parents=True, exist_ok=True)
    if stub_sleep:
        body = f"#!/bin/sh\nsleep {stub_sleep}\n"
    else:
        body = (
            "#!/bin/sh\n"
            'lines="${PR16_STUB_LINES:-30}"\n'
            'delay="${PR16_STUB_DELAY:-0.02}"\n'
            "i=1\n"
            'while [ "$i" -le "$lines" ]; do\n'
            '  printf "agent-stdout-line-%s\\n" "$i"\n'
            "  i=$((i + 1))\n"
            '  sleep "$delay"\n'
            "done\n"
        )
    stub.write_text(body, encoding="utf-8")
    stub.chmod(0o755)
    local_yaml = dest / "config" / "agents.local.yaml"
    lines = local_yaml.read_text(encoding="utf-8").splitlines()
    out: list[str] = []
    in_hermes = False
    i = 0
    replaced = False
    while i < len(lines):
        line = lines[i]
        if line.startswith("  - id: hermes"):
            in_hermes = True
        elif line.startswith("  - id: ") and in_hermes:
            in_hermes = False
        if in_hermes and line.strip().startswith("command:"):
            indent = line[: len(line) - len(line.lstrip())]
            out.append(f'{indent}command: ["{stub}", "{{prompt}}"]')
            replaced = True
            i += 1
            while i < len(lines) and (
                lines[i].startswith(indent + "  - ") or lines[i].strip().startswith("- ")
            ):
                i += 1
            continue
        if in_hermes and line.strip().startswith("bash_args:"):
            indent = line[: len(line) - len(line.lstrip())]
            out.append(f"{indent}bash_args: []")
            i += 1
            continue
        out.append(line)
        i += 1
    assert replaced, "未找到 hermes command 配置"
    local_yaml.write_text("\n".join(out) + "\n", encoding="utf-8")
    return dest


class Cloud:
    """真实 uvicorn 云端（进程内）。agent.* 模块来自运行时的 PYTHONPATH（CLOUD_SRC）。"""

    def __init__(self, root: Path, port: int) -> None:
        self.root = root
        self.port = port
        self.db_path = root / "cloud.db"
        self.server: Any = None
        self.task: Any = None
        self.dispatch_task: Any = None

    async def start(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(str(self.db_path) + suffix)
            if candidate.exists():
                candidate.unlink()
        work = self.root / "work"
        work.mkdir(parents=True, exist_ok=True)
        os.environ.update(
            {
                "PYTHONPATH": str(CLOUD_SRC),
                "APP_ENV": "development",
                "DATABASE_URL": f"sqlite+aiosqlite:///{self.db_path}",
                "API_TOKEN": API_TOKEN,
                "DEVICE_TOKEN": DEVICE_TOKEN,
                "NOTIFY_CHANNEL": "log",
                "HOST": "127.0.0.1",
                "PORT": str(self.port),
                "ALLOWED_ROOTS": str(work),
                "CHECKPOINT_DB": str(self.root / "checkpoints.db"),
                "EXECUTOR_IDEMPOTENCY_DB": str(self.root / "cloud_idem.db"),
                "INSTANCE_LOCK_NAME": f"pr16-{self.root.name}-{self.port}",
                "LOG_LEVEL": "INFO",
                "CANCEL_ACK_TIMEOUT_SECONDS": "5",
                "HOST_TIMEOUT_SLACK_SECONDS": "3",
            }
        )
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            os.environ.pop(k, None)
        from agent.config.settings import get_settings

        get_settings.cache_clear()
        from agent.db import session as db

        await db.close_db()
        db._engine = None
        db._session_factory = None
        await db.init_db()
        from agent.api.main import create_app

        app = create_app()
        import uvicorn

        self.server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="warning", lifespan="on")
        )
        self.task = asyncio.create_task(self.server.serve())
        deadline = time.monotonic() + 30
        while not self.server.started and time.monotonic() < deadline:
            await asyncio.sleep(0.1)
        assert self.server.started, "云端未启动"

    async def seed_and_dispatch(self, capability: str = "general_task") -> str:
        from agent.db import session as db
        from agent.schemas.enums import ApprovalDecision
        from agent.schemas.task import SubtaskPlan
        from agent.services.dispatcher import dispatcher
        from agent.services.task_service import TaskService

        async with db.get_session_factory()() as session:
            service = TaskService(session)
            conv = await service.create_conversation("pr16 e2e")
            task = await service.create_task("PR16 typed protocol E2E", conv.id)
            await service.mark_planning(task)
            await service.store_subtasks(
                task.id,
                [SubtaskPlan(id="s1", title="输出日志", description="print logs", capability=capability)],
            )
            await service.set_working_directory(task, str(self.root / "work"))
            task = await service.get_task(task.id)
            assert task is not None
            await service.record_approval(task, ApprovalDecision.APPROVE)
            task_id = task.id
        self.dispatch_task = asyncio.create_task(dispatcher.dispatch_orchestrated(task_id))
        return task_id

    async def task_state(self, task_id: str) -> dict[str, Any]:
        from sqlalchemy import select as sa_select

        from agent.db import session as db
        from agent.db.models import AgentRun, Subtask, Task

        async with db.get_session_factory()() as session:
            task = await session.get(Task, task_id)
            subtasks = (await session.scalars(sa_select(Subtask).where(Subtask.task_id == task_id))).all()
            runs = (await session.scalars(sa_select(AgentRun).where(AgentRun.task_id == task_id))).all()
        return {
            "task_status": task.status if task else None,
            "subtask_statuses": [s.status for s in subtasks],
            "subtask_errors": [s.error for s in subtasks],
            "runs": [
                {"id": r.id, "status": r.status, "exit_code": r.exit_code, "error": (r.error or "")[:300]}
                for r in runs
            ],
        }

    def cloud_log_stats(self) -> dict[str, Any]:
        con = sqlite3.connect(self.db_path, timeout=10)
        try:
            total = con.execute("select count(*) from execution_logs").fetchone()[0]
            with_src = con.execute(
                "select count(*) from execution_logs where source_event_id is not null"
            ).fetchone()[0]
            distinct = con.execute(
                "select count(distinct source_event_id) from execution_logs where source_event_id is not null"
            ).fetchone()[0]
            dup_groups = con.execute(
                "select count(*) from (select source_event_id from execution_logs "
                "where source_event_id is not null group by source_event_id having count(*) > 1)"
            ).fetchone()[0]
        finally:
            con.close()
        return {
            "total_rows": total,
            "rows_with_source_event_id": with_src,
            "distinct_source_event_ids": distinct,
            "duplicate_groups": dup_groups,
        }

    def cloud_source_ids(self) -> set[str]:
        con = sqlite3.connect(self.db_path, timeout=10)
        try:
            rows = con.execute(
                "select source_event_id from execution_logs where source_event_id is not null"
            ).fetchall()
        finally:
            con.close()
        return {str(r[0]) for r in rows}

    async def stop(self) -> None:
        if self.dispatch_task is not None:
            self.dispatch_task.cancel()
            try:
                await self.dispatch_task
            except asyncio.CancelledError:
                pass
        if self.server is not None:
            self.server.should_exit = True
            try:
                await asyncio.wait_for(self.task, timeout=15)
            except Exception:
                pass
        from agent.db import session as db

        await db.close_db()


def start_executor(
    copy_root: Path,
    proxy_port: int,
    spool_path: Path,
    log_path: Path,
    stub_lines: int,
    stub_delay: str,
    device_id: str = DEVICE_ID,
    extra_env: dict[str, str] | None = None,
) -> subprocess.Popen[bytes]:
    env = dict(os.environ)
    env.update(
        {
            "PYTHONPATH": str(copy_root / "src"),
            "DEVICE_TOKEN": DEVICE_TOKEN,
            "ALLOWED_ROOTS": str(spool_path.parent / "work"),
            "EXECUTOR_IDEMPOTENCY_DB": str(spool_path),
            "PR16_STUB_LINES": str(stub_lines),
            "PR16_STUB_DELAY": stub_delay,
            "LOG_LEVEL": "INFO",
        }
    )
    (spool_path.parent / "work").mkdir(parents=True, exist_ok=True)
    if extra_env:
        env.update(extra_env)
    for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        env.pop(k, None)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    return subprocess.Popen(
        [
            PY, "-m", "agent.executor",
            "--url", f"ws://127.0.0.1:{proxy_port}/ws/executor",
            "--token", DEVICE_TOKEN,
            "--device-id", device_id,
            "--name", "pr16-e2e",
        ],
        cwd=str(copy_root),
        env=env,
        stdout=open(log_path, "wb"),
        stderr=subprocess.STDOUT,
    )


def spool_stats(spool_path: Path) -> dict[str, Any]:
    if not spool_path.exists():
        return {"exists": False, "count": 0, "ids": []}
    try:
        con = sqlite3.connect(spool_path, timeout=10)
        try:
            rows = con.execute("select log_id, sent_at from agent_log_spool").fetchall()
        finally:
            con.close()
    except sqlite3.Error as exc:
        return {"exists": True, "error": str(exc), "count": -1, "ids": []}
    return {"exists": True, "count": len(rows), "ids": [str(r[0]) for r in rows]}


def kill_process(proc: subprocess.Popen[bytes], sig: int = 9) -> None:
    if proc is None:
        return
    if proc.poll() is None:
        try:
            os.kill(proc.pid, sig)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=10)
        except Exception:
            pass


async def wait_until(pred, timeout: float, interval: float = 0.3, label: str = "") -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            value = pred()
            if asyncio.iscoroutine(value):
                value = await value
            if value:
                return True
        except Exception:
            pass
        await asyncio.sleep(interval)
    raise TimeoutError(f"wait_until 超时: {label}")


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


async def start_raw_ws(output_path: Path, port: int, device_id: str = "dev_raw") -> Any:
    """真实 WebSocket 原始客户端设备：注册后由调用方直接发送任意帧。"""
    import websockets

    ws = await websockets.connect(f"ws://127.0.0.1:{port}/ws/executor")
    await ws.send(
        json.dumps(
            {
                "type": "device.register",
                "device_id": device_id,
                "payload": {
                    "device_id": device_id,
                    "name": "raw",
                    "hostname": "raw-host",
                    "platform": "macOS",
                    "token": DEVICE_TOKEN,
                    "capabilities": [],
                    "agent_ids": [],
                    "active_runs": [],
                },
            }
        )
    )
    first = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
    (output_path.parent).mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(first, ensure_ascii=False, indent=2), encoding="utf-8")
    assert first.get("type") == "device.registered", first
    return ws
