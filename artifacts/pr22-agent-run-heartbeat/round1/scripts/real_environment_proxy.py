"""PR #22 真实环境验证（代理版）：真实 uvicorn 云端 + 真实执行器子进程 + 真实 120s+ CLI 子进程。

用一个真实 WebSocket 中继代理只拦截/丢弃 agent.heartbeat 帧（设备心跳照常转发），
以模拟「设备仍在线但 Run 心跳暂时中断」，并验证：
多次独立 Run 心跳、设备在线与 Run 在线分离、stale 只标记不重试、恢复心跳清除 stale、
取消时云端下发 agent.cancel 且核验真实进程树停止、终态后不再发心跳。
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

REPO = Path("/Users/sunchangpeng/myAgent-pr22")
ROOT = Path("/Users/sunchangpeng/.hermes/cache/scratch/pr22/round1/real_proxy")
OUT = ROOT / "evidence"
COPY = ROOT / "repo-copy"
WORK = ROOT / "workdir"
CLOUD_DB = ROOT / "cloud.db"
CLOUD_PORT = 18994
PROXY_PORT = 18995
API_TOKEN = "<TEST_API_TOKEN>"
DEVICE_TOKEN = "<TEST_DEVICE_TOKEN>"
DEVICE_ID = "mac_hb_proxy"
AGENT_SLEEP_SECONDS = 150
DROP_WINDOW_SECONDS = 50.0

T0 = 0.0
import atexit  # noqa: E402

_CLEANUP: list[Any] = []
atexit.register(lambda: [cb() for cb in _CLEANUP])


def prepare_copy() -> None:
    if COPY.exists():
        shutil.rmtree(COPY)
    COPY.mkdir(parents=True)
    archive = subprocess.run(
        ["git", "-C", str(REPO), "archive", "HEAD"], capture_output=True, check=True
    )
    subprocess.run(["tar", "-x", "-C", str(COPY)], input=archive.stdout, check=True)
    stub = ROOT / "bin" / "hermes"
    stub.parent.mkdir(parents=True, exist_ok=True)
    stub.write_text(f"#!/bin/sh\nsleep {AGENT_SLEEP_SECONDS}\n", encoding="utf-8")
    stub.chmod(0o755)
    local_yaml = COPY / "config" / "agents.local.yaml"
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
    assert replaced
    local_yaml.write_text("\n".join(out) + "\n", encoding="utf-8")


def sleep_process_alive() -> bool:
    out = subprocess.run(["pgrep", "-f", f"sleep {AGENT_SLEEP_SECONDS}"], capture_output=True, text=True)
    return bool(out.stdout.strip())


async def start_proxy(state: dict[str, Any]) -> Any:
    """真实 WebSocket 中继：executor → proxy → cloud；可按 state 丢弃 agent.heartbeat。"""
    import websockets

    async def handler(client_ws: Any) -> None:
        path = client_ws.request.path
        try:
            cloud_ws = await websockets.connect(f"ws://127.0.0.1:{CLOUD_PORT}{path}")
        except Exception:
            await client_ws.close()
            return

        async def client_to_cloud() -> None:
            try:
                async for raw in client_ws:
                    msg_type = None
                    if isinstance(raw, str):
                        try:
                            msg_type = json.loads(raw).get("type")
                        except Exception:
                            msg_type = None
                    if msg_type == "agent.heartbeat":
                        state["run_heartbeats_from_device"] += 1
                        if state["drop_run_heartbeats"]:
                            state["dropped_run_heartbeats"] += 1
                            continue
                    if msg_type == "device.heartbeat":
                        state["device_heartbeats_from_device"] += 1
                    if msg_type == "agent.cancelled":
                        state["cancelled_from_device"] += 1
                    await cloud_ws.send(raw)
            except Exception as exc:  # noqa: BLE001
                state["relay_errors"].append(f"c2c:{type(exc).__name__}:{exc}")
            finally:
                await cloud_ws.close()

        async def cloud_to_client() -> None:
            try:
                async for raw in cloud_ws:
                    if isinstance(raw, str):
                        try:
                            msg_type = json.loads(raw).get("type")
                            state["cloud_outbound_types"].append(msg_type)
                        except Exception:
                            pass
                    await client_ws.send(raw)
            except Exception as exc:  # noqa: BLE001
                state["relay_errors"].append(f"s2c:{type(exc).__name__}:{exc}")
            finally:
                await client_ws.close()

        await asyncio.gather(client_to_cloud(), cloud_to_client(), return_exceptions=True)

    return await websockets.serve(handler, "127.0.0.1", PROXY_PORT)


async def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    WORK.mkdir(parents=True, exist_ok=True)
    if CLOUD_DB.exists():
        CLOUD_DB.unlink()
    os.environ.update(
        {
            "PYTHONPATH": str(REPO / "src"),
            "APP_ENV": "development",
            "DATABASE_URL": f"sqlite+aiosqlite:///{CLOUD_DB}",
            "API_TOKEN": API_TOKEN,
            "DEVICE_TOKEN": DEVICE_TOKEN,
            "NOTIFY_CHANNEL": "log",
            "HOST": "127.0.0.1",
            "PORT": str(CLOUD_PORT),
            "ALLOWED_ROOTS": str(WORK),
            "CHECKPOINT_DB": str(ROOT / "checkpoints.db"),
            "EXECUTOR_IDEMPOTENCY_DB": str(ROOT / "executor_idem.db"),
            "INSTANCE_LOCK_NAME": "pr22-real-proxy-hb",
            "LOG_LEVEL": "INFO",
            "CANCEL_ACK_TIMEOUT_SECONDS": "10",
            "HOST_TIMEOUT_SLACK_SECONDS": "5",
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

    from agent.agents.adapters.host import agent_run_broker
    from agent.api.main import create_app
    from agent.schemas.enums import ApprovalDecision
    from agent.schemas.task import SubtaskPlan
    from agent.services.dispatcher import dispatcher
    from agent.services.registry import registry
    from agent.services.task_service import TaskService

    timeline: list[dict[str, Any]] = []

    global T0
    T0 = time.monotonic()

    def note(event: str, **data: Any) -> None:
        entry = {"t": round(time.monotonic() - T0, 2), "event": event, **data}
        timeline.append(entry)
        print(json.dumps(entry, ensure_ascii=False))

    app = create_app()
    import uvicorn

    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=CLOUD_PORT, log_level="warning", lifespan="on")
    )
    server_task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.1)

    proxy_state: dict[str, Any] = {
        "drop_run_heartbeats": False,
        "run_heartbeats_from_device": 0,
        "dropped_run_heartbeats": 0,
        "device_heartbeats_from_device": 0,
        "cancelled_from_device": 0,
        "cloud_outbound_types": [],
        "relay_errors": [],
    }
    proxy_server = await start_proxy(proxy_state)
    _CLEANUP.append(lambda: proxy_server.close())

    executor_env = {**os.environ, "PYTHONPATH": str(COPY / "src")}
    executor = subprocess.Popen(
        [
            str(REPO / ".venv/bin/python"), "-m", "agent.executor",
            "--url", f"ws://127.0.0.1:{PROXY_PORT}/ws/executor",
            "--token", DEVICE_TOKEN,
            "--device-id", DEVICE_ID,
            "--name", "pr22-real-proxy-test",
        ],
        cwd=str(COPY),
        env=executor_env,
        stdout=open(OUT / "executor.log", "wb"),
        stderr=subprocess.STDOUT,
    )
    _CLEANUP.append(lambda: executor.kill() if executor.poll() is None else None)
    note("executor_spawned", pid=executor.pid)

    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and registry.get(DEVICE_ID) is None:
        await asyncio.sleep(0.2)
    conn = registry.get(DEVICE_ID)
    note("executor_connected", device_online=conn is not None, agent_ids=list(conn.agent_ids) if conn else None)
    assert conn is not None

    async with db.get_session_factory()() as session:
        service = TaskService(session)
        conv = await service.create_conversation("pr22 real proxy")
        task = await service.create_task("PR22 代理版真实心跳验证", conv.id)
        await service.mark_planning(task)
        await service.store_subtasks(
            task.id,
            [SubtaskPlan(id="s1", title="长时运行", description="sleep", capability="general_task")],
        )
        await service.set_working_directory(task, str(WORK))
        task = await service.get_task(task.id)
        assert task is not None
        await service.record_approval(task, ApprovalDecision.APPROVE)
        task_id = task.id
    note("task_seeded", task_id=task_id)
    dispatch_task = asyncio.create_task(dispatcher.dispatch_orchestrated(task_id))

    run_id: str | None = None
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline and agent_run_broker.pending_count() == 0:
        await asyncio.sleep(0.2)
    if agent_run_broker.pending_count() > 0:
        run_id = next(iter(agent_run_broker._pending))
    note("run_registered", run_id=run_id, pending=agent_run_broker.pending_count())
    assert run_id is not None

    def snapshot() -> dict[str, Any]:
        snap = agent_run_broker.heartbeat_snapshot(run_id)
        c2 = registry.get(DEVICE_ID)
        pending = agent_run_broker._pending.get(run_id)
        return {
            "seq": snap.get("sequence", 0),
            "elapsed": round(float(snap.get("elapsed_seconds", 0.0)), 3),
            "stale": snap.get("stale"),
            "progress": snap.get("progress_message"),
            "pending_state": getattr(pending, "state", None),
            "future_done": pending.future.done() if pending else None,
            "device_online": c2 is not None,
            "device_last_seen": c2.last_seen_at.isoformat() if c2 and c2.last_seen_at else None,
            "broker_pending_count": agent_run_broker.pending_count(),
        }

    # 阶段 1：等两次真实心跳（15s 间隔）
    seen_sequences: list[int] = []
    last_seq = 0
    t_phase = time.monotonic()
    while time.monotonic() - t_phase < 36:
        snap = snapshot()
        if snap["seq"] != last_seq:
            last_seq = snap["seq"]
            seen_sequences.append(last_seq)
            note("heartbeat_observed", **snap)
        await asyncio.sleep(0.3)
    note("phase1_summary", sequences=seen_sequences, **snapshot())
    assert len(seen_sequences) >= 2, f"36s 内未观察到两次心跳: {seen_sequences}"

    # 阶段 2：只丢弃 agent.heartbeat（设备心跳继续转发）
    proxy_state["drop_run_heartbeats"] = True
    note("drop_run_heartbeats_on", **snapshot())
    stale_at = None
    stale_snapshot: dict[str, Any] = {}
    stale_db: dict[str, Any] = {}
    t_drop = time.monotonic()
    while time.monotonic() - t_drop < 70:
        snap = snapshot()
        if snap["stale"] and stale_at is None:
            stale_at = round(time.monotonic() - T0, 2)
            stale_snapshot = snap
            async with db.get_session_factory()() as session:
                from sqlalchemy import select as sa_select

                from agent.db.models import AgentRun, Subtask, Task

                runs = (await session.scalars(sa_select(AgentRun).where(AgentRun.task_id == task_id))).all()
                subtasks = (await session.scalars(sa_select(Subtask).where(Subtask.task_id == task_id))).all()
                t_row = await session.get(Task, task_id)
            stale_db = {
                "run_count": len(runs),
                "run_statuses": [r.status for r in runs],
                "subtask_statuses": [s.status for s in subtasks],
                "task_status": t_row.status if t_row else None,
                "cloud_outbound_types": sorted(set(proxy_state["cloud_outbound_types"])),
                "agent_cancel_sent": "agent.cancel" in proxy_state["cloud_outbound_types"],
                "dropped_run_heartbeats": proxy_state["dropped_run_heartbeats"],
                "device_heartbeats_forwarded": proxy_state["device_heartbeats_from_device"],
            }
            note("stale_observed", **snap, **stale_db)
            break
        await asyncio.sleep(0.3)
    assert stale_at is not None, "70s 内未出现 stale"

    # 阶段 3：恢复心跳（关闭丢弃窗口）→ stale 清除
    proxy_state["drop_run_heartbeats"] = False
    note("drop_run_heartbeats_off", **snapshot())
    recovered: dict[str, Any] = {}
    t_resume = time.monotonic()
    while time.monotonic() - t_resume < 25:
        snap = snapshot()
        if snap["seq"] > stale_snapshot.get("seq", 0) and not snap["stale"]:
            recovered = snap
            note("stale_cleared_after_recovery", **snap)
            break
        await asyncio.sleep(0.3)
    assert recovered, f"恢复后 25s 内 stale 未清除: {snapshot()}"

    # 阶段 4：取消任务 → 云端必须 agent.cancel + 核验真实进程树停止
    import httpx

    async with httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{CLOUD_PORT}", headers={"X-API-Token": API_TOKEN}, timeout=20.0
    ) as http:
        resp = await http.post(f"/api/tasks/{task_id}/cancel")
        note("cancel_requested", status=resp.status_code, body=resp.text[:200])

    terminal = {"cancelled", "succeeded", "failed", "partial", "rejected"}
    final_state: dict[str, Any] = {}
    t_cancel = time.monotonic()
    while time.monotonic() - t_cancel < 45:
        async with db.get_session_factory()() as session:
            from sqlalchemy import select as sa_select

            from agent.db.models import AgentRun, Subtask, Task

            runs = (await session.scalars(sa_select(AgentRun).where(AgentRun.task_id == task_id))).all()
            subtasks = (await session.scalars(sa_select(Subtask).where(Subtask.task_id == task_id))).all()
            t_row = await session.get(Task, task_id)
        final_state = {
            "task_status": t_row.status if t_row else None,
            "subtask_statuses": [s.status for s in subtasks],
            "subtask_errors": [s.error for s in subtasks],
            "runs": [
                {"id": r.id, "status": r.status, "exit_code": r.exit_code, "error": (r.error or "")[:200]}
                for r in runs
            ],
        }
        if t_row is not None and t_row.status in terminal:
            break
        await asyncio.sleep(0.5)
    sleep_alive = sleep_process_alive()
    note(
        "final_state",
        **final_state,
        agent_cancel_sent="agent.cancel" in proxy_state["cloud_outbound_types"],
        cancelled_reply_from_device=proxy_state["cancelled_from_device"],
        real_sleep_process_alive=sleep_alive,
    )

    # 阶段 5：终态后 16s 内不再有新的 Run 心跳
    beat_counts_after = proxy_state["run_heartbeats_from_device"]
    await asyncio.sleep(16)
    final_snap = agent_run_broker.heartbeat_snapshot(run_id)
    note(
        "no_heartbeat_after_terminal",
        beats_at_terminal=beat_counts_after,
        beats_16s_later=proxy_state["run_heartbeats_from_device"],
        final_snapshot=final_snap,
    )

    if executor.poll() is None:
        executor.terminate()
        try:
            executor.wait(timeout=10)
        except subprocess.TimeoutExpired:
            executor.kill()
    dispatch_task.cancel()
    try:
        await dispatch_task
    except asyncio.CancelledError:
        pass
    server.should_exit = True
    await server_task
    proxy_server.close()
    await db.close_db()

    evidence = {
        "timestamp": datetime.now().isoformat(),
        "repo_head": subprocess.run(
            ["git", "-C", str(REPO), "rev-parse", "HEAD"], capture_output=True, text=True
        ).stdout.strip(),
        "agent_sleep_seconds": AGENT_SLEEP_SECONDS,
        "run_id": run_id,
        "task_id": task_id,
        "device_id": DEVICE_ID,
        "heartbeat_sequences_observed": seen_sequences,
        "stale_observed_at": stale_at,
        "stale_snapshot": stale_snapshot,
        "stale_invariants": stale_db,
        "recovered_snapshot": recovered,
        "final_state": final_state,
        "proxy_state": proxy_state,
        "real_sleep_process_alive_after_cancel": sleep_process_alive(),
        "timeline": timeline,
    }
    (OUT / "real_proxy.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    print("REAL_PROXY_DONE")


if __name__ == "__main__":
    prepare_copy()
    asyncio.run(main())
