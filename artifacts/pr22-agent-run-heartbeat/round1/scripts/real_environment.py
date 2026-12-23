"""PR #22 真实环境验证：真实 uvicorn 云端 + 真实执行器子进程 + 真实 75s+ CLI 子进程。

检查：多次独立 Run 心跳、设备心跳与 Run 心跳分离、心跳中断只标 stale 不重试、
恢复心跳清理 stale、完成后不再发心跳、取消时仍核验真实进程树停止。
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

REPO = Path("/Users/sunchangpeng/myAgent-pr22")
T0 = 0.0
import atexit  # noqa: E402

_CLEANUP: list[Any] = []
atexit.register(lambda: [cb() for cb in _CLEANUP])
ROOT = Path("/Users/sunchangpeng/.hermes/cache/scratch/pr22/round1/real")
OUT = ROOT / "evidence"
COPY = ROOT / "repo-copy"
WORK = ROOT / "workdir"
SVN_DB = ROOT / "cloud.db"
PORT = 18992
API_TOKEN = "<TEST_API_TOKEN>"
DEVICE_TOKEN = "<TEST_DEVICE_TOKEN>"
DEVICE_ID = "mac_hb_real"
AGENT_SLEEP_SECONDS = 180


def prepare_copy() -> None:
    if COPY.exists():
        shutil.rmtree(COPY)
    COPY.mkdir(parents=True)
    archive = subprocess.run(
        ["git", "-C", str(REPO), "archive", "HEAD"],
        capture_output=True, check=True,
    )
    subprocess.run(["tar", "-x", "-C", str(COPY)], input=archive.stdout, check=True)
    stub = ROOT / "bin" / "hermes"
    stub.parent.mkdir(parents=True, exist_ok=True)
    stub.write_text(f"#!/bin/sh\nsleep {AGENT_SLEEP_SECONDS}\n", encoding="utf-8")
    stub.chmod(0o755)
    local_yaml = COPY / "config" / "agents.local.yaml"
    text = local_yaml.read_text(encoding="utf-8")
    # 仅替换测试执行器的本地命令配置（不改仓库代码）
    lines = text.splitlines()
    out: list[str] = []
    in_hermes = False
    replaced = False
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("  - id: hermes"):
            in_hermes = True
        elif line.startswith("  - id: ") and in_hermes:
            in_hermes = False
        if in_hermes and line.strip().startswith("command:"):
            indent = line[: len(line) - len(line.lstrip())]
            stub = ROOT / "bin" / "hermes"
            out.append(f'{indent}command: ["{stub}", "{{prompt}}"]')
            replaced = True
            # 跳过原来的 command 列表项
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
    assert replaced, "未找到 hermes 的 command 配置"
    local_yaml.write_text("\n".join(out) + "\n", encoding="utf-8")


def wait_process_gone(pid_pattern: str) -> bool:
    out = subprocess.run(["pgrep", "-f", pid_pattern], capture_output=True, text=True)
    return out.returncode != 0


async def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    WORK.mkdir(parents=True, exist_ok=True)
    for f in (SVN_DB,):
        if f.exists():
            f.unlink()
    os.environ.update(
        {
            "PYTHONPATH": str(REPO / "src"),
            "APP_ENV": "development",
            "DATABASE_URL": f"sqlite+aiosqlite:///{SVN_DB}",
            "API_TOKEN": API_TOKEN,
            "DEVICE_TOKEN": DEVICE_TOKEN,
            "NOTIFY_CHANNEL": "log",
            "HOST": "127.0.0.1",
            "PORT": str(PORT),
            "ALLOWED_ROOTS": str(WORK),
            "CHECKPOINT_DB": str(ROOT / "checkpoints.db"),
            "EXECUTOR_IDEMPOTENCY_DB": str(ROOT / "executor_idem.db"),
            "INSTANCE_LOCK_NAME": "pr22-real-hb",
            "LOG_LEVEL": "INFO",
            "HOST_TIMEOUT_SLACK_SECONDS": "5",
            "CANCEL_ACK_TIMEOUT_SECONDS": "10",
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

    app = create_app()
    outbound: list[dict[str, Any]] = []
    orig_send = registry.send

    async def spy_send(device_id: str, envelope: Any) -> None:
        outbound.append(
            {
                "t": round(time.monotonic() - T0, 2),
                "type": envelope.type,
                "device_id": device_id,
                "run_id": (envelope.payload or {}).get("run_id"),
            }
        )
        await orig_send(device_id, envelope)

    registry.send = spy_send  # type: ignore[method-assign]

    import uvicorn

    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="warning", lifespan="on")
    )
    server_task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.1)

    global T0
    T0 = time.monotonic()
    timeline: list[dict[str, Any]] = []
    log_lines: list[str] = []

    def note(event: str, **data: Any) -> None:
        entry = {"t": round(time.monotonic() - T0, 2), "event": event, **data}
        timeline.append(entry)
        log_lines.append(json.dumps(entry, ensure_ascii=False))
        print(json.dumps(entry, ensure_ascii=False))

    # 1) 启动真实执行器子进程
    executor_env = {
        **os.environ,
        "PYTHONPATH": str(COPY / "src"),
    }
    executor = subprocess.Popen(
        [
            str(REPO / ".venv/bin/python"), "-m", "agent.executor",
            "--url", f"ws://127.0.0.1:{PORT}/ws/executor",
            "--token", DEVICE_TOKEN,
            "--device-id", DEVICE_ID,
            "--name", "pr22-real-test",
        ],
        cwd=str(COPY),
        env=executor_env,
        stdout=open(OUT / "executor.log", "wb"),
        stderr=subprocess.STDOUT,
    )
    _CLEANUP.append(lambda: executor.kill() if executor.poll() is None else None)
    note("executor_spawned", pid=executor.pid)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if registry.get(DEVICE_ID) is not None:
            break
        await asyncio.sleep(0.2)
    conn = registry.get(DEVICE_ID)
    note(
        "executor_connected",
        device_online=conn is not None,
        agent_ids=list(conn.agent_ids) if conn else None,
    )
    assert conn is not None, "执行器未注册到云端"

    # 2) 种任务（真实数据库 + 真实审批 + 真实子任务），交给真实调度器
    async with db.get_session_factory()() as session:
        service = TaskService(session)
        conv = await service.create_conversation("pr22 heartbeat real")
        task = await service.create_task("PR22 真实心跳验证：运行 180 秒", conv.id)
        await service.mark_planning(task)
        await service.store_subtasks(
            task.id,
            [
                SubtaskPlan(
                    id="s1",
                    title="长时运行",
                    description="sleep 180 以观察 Run 心跳",
                    capability="general_task",
                )
            ],
        )
        await service.set_working_directory(task, str(WORK))
        task = await service.get_task(task.id)
        assert task is not None
        await service.record_approval(task, ApprovalDecision.APPROVE)
        task_id = task.id
    note("task_seeded", task_id=task_id)
    dispatch_task = asyncio.create_task(dispatcher.dispatch_orchestrated(task_id))

    # 3) 等待 run 建立
    run_id: str | None = None
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        if agent_run_broker.pending_count() > 0:
            run_id = next(iter(agent_run_broker._pending))
            break
        await asyncio.sleep(0.2)
    note("run_registered", run_id=run_id, pending=agent_run_broker.pending_count())
    assert run_id is not None, "run 未进入 broker"

    def snapshot() -> dict[str, Any]:
        snap = agent_run_broker.heartbeat_snapshot(run_id)
        c2 = registry.get(DEVICE_ID)
        dev_last = c2.last_seen_at.isoformat() if c2 and c2.last_seen_at else None
        pending = agent_run_broker._pending.get(run_id)
        return {
            "run_id": run_id,
            "seq": snap["sequence"],
            "elapsed": snap["elapsed_seconds"],
            "stale": snap["stale"],
            "progress": snap["progress_message"],
            "age": snap["age_seconds"],
            "pending_state": getattr(pending, "state", None),
            "future_done": pending.future.done() if pending else None,
            "device_online": c2 is not None,
            "device_last_seen": dev_last,
        }

    # 4) 观察第一次 / 第二次心跳（真实 15s 间隔）
    first_seen_seq = 0
    seen_sequences: list[int] = []
    t_start = time.monotonic()
    while time.monotonic() - t_start < 36:
        snap = snapshot()
        if snap["seq"] != first_seen_seq:
            first_seen_seq = snap["seq"]
            seen_sequences.append(first_seen_seq)
            note("heartbeat_observed", **snap)
        await asyncio.sleep(0.5)
    note("phase1_summary", sequences=seen_sequences, **snapshot())
    assert len(seen_sequences) >= 2, f"36s 内未观察到两次 Run 心跳：{seen_sequences}"

    # 5) 暂停执行器进程（SIGSTOP）：Run 心跳与设备心跳同时中断，云端应只把 run 标 stale
    os.kill(executor.pid, signal.SIGSTOP)
    note("executor_sigstop", t=round(time.monotonic() - T0, 2), **snapshot())
    stale_observed_at = None
    retry_or_cancel_during_stale: dict[str, Any] = {}
    t_freeze = time.monotonic()
    while time.monotonic() - t_freeze < 75:
        snap = snapshot()
        if snap["stale"] and stale_observed_at is None:
            stale_observed_at = round(time.monotonic() - T0, 2)
            note("stale_observed", **snap)
            # 记录此刻是否出现重试/新 run/取消指令
            async with db.get_session_factory()() as session:
                from sqlalchemy import select as sa_select

                from agent.db.models import AgentRun, Subtask, Task

                runs = (await session.scalars(
                    sa_select(AgentRun).where(AgentRun.task_id == task_id)
                )).all()
                subtask = (await session.scalars(
                    sa_select(Subtask).where(Subtask.task_id == task_id)
                )).all()
                t_row = await session.get(Task, task_id)
            retry_or_cancel_during_stale = {
                "run_count": len(runs),
                "run_statuses": [r.status for r in runs],
                "subtask_statuses": [s.status for s in subtask],
                "task_status": t_row.status if t_row else None,
                "outbound_types": sorted({o["type"] for o in outbound}),
                "agent_cancel_sent": any(o["type"] == "agent.cancel" for o in outbound),
                "snapshot": snap,
            }
            note("stale_invariants", **retry_or_cancel_during_stale)
            break
        await asyncio.sleep(0.5)
    assert stale_observed_at is not None, "75s 内未观察到 stale（心跳超时 45s）"

    # 6) 恢复执行器：下一次心跳应清除 stale
    os.kill(executor.pid, signal.SIGCONT)
    note("executor_sigcont", **snapshot())
    recovered = False
    t_resume = time.monotonic()
    while time.monotonic() - t_resume < 25:
        snap = snapshot()
        if snap["seq"] > 0 and not snap["stale"]:
            recovered = True
            note("stale_cleared_after_recovery", **snap)
            break
        await asyncio.sleep(0.5)
    assert recovered, "恢复执行器后 25s 内 stale 未清除"

    # 7) 取消任务：云端必须发送 agent.cancel 并核验真实进程树停止
    import httpx

    async with httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{PORT}", headers={"X-API-Token": API_TOKEN}, timeout=20.0
    ) as http:
        resp = await http.post(f"/api/tasks/{task_id}/cancel")
        note("cancel_requested", status=resp.status_code, body=resp.text[:300])
    run_row_before: dict[str, Any] = {}
    deadline = time.monotonic() + 45
    final_state: dict[str, Any] = {}
    while time.monotonic() < deadline:
        async with db.get_session_factory()() as session:
            from sqlalchemy import select as sa_select

            from agent.db.models import AgentRun, Subtask, Task

            runs = (await session.scalars(
                sa_select(AgentRun).where(AgentRun.task_id == task_id)
            )).all()
            subtasks = (await session.scalars(
                sa_select(Subtask).where(Subtask.task_id == task_id)
            )).all()
            t_row = await session.get(Task, task_id)
        final_state = {
            "task_status": t_row.status if t_row else None,
            "subtask_statuses": [s.status for s in subtasks],
            "subtask_errors": [s.error for s in subtasks],
            "runs": [
                {
                    "id": r.id,
                    "status": r.status,
                    "exit_code": r.exit_code,
                    "error": r.error,
                }
                for r in runs
            ],
        }
        if t_row is not None and t_row.status in {"cancelled", "succeeded", "failed", "partial", "rejected"}:
            break
        await asyncio.sleep(0.5)
    note("final_state", **final_state)
    cancel_sent = any(o["type"] == "agent.cancel" for o in outbound)
    cancelled_ack = next(
        (o for o in outbound if o["type"] == "agent.cancelled"), None
    )
    sleep_processes = subprocess.run(["pgrep", "-f", f"sleep {AGENT_SLEEP_SECONDS}"], capture_output=True, text=True)
    note(
        "cancel_verification",
        agent_cancel_sent=cancel_sent,
        agent_cancelled_ack=cancelled_ack,
        real_sleep_process_alive=not wait_process_gone(f"sleep {AGENT_SLEEP_SECONDS}"),
        pgrep_output=sleep_processes.stdout.strip(),
        final_state=final_state,
    )

    # 8) 终态后不应再有新的 Run 心跳
    seq_after_final = snapshot()["seq"]
    await asyncio.sleep(16)
    seq_later = snapshot()["seq"]
    note("no_heartbeat_after_terminal", seq_at_final=seq_after_final, seq_16s_later=seq_later)

    # 9) 设备心跳与 Run 心跳分别识别：检查 outbound（云端→设备）不包含 device.heartbeat，且执行器日志/云端
    heartbeat_types = sorted({o["type"] for o in outbound})
    note("outbound_types", types=heartbeat_types)

    # 清理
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
        "stale_observed_at": stale_observed_at,
        "stale_invariants": retry_or_cancel_during_stale,
        "timeline": timeline,
        "outbound_types": heartbeat_types,
        "final_state": final_state,
        "cancel_sent": cancel_sent,
        "cancelled_ack": cancelled_ack,
        "real_sleep_process_alive_after_cancel": not wait_process_gone(
            f"sleep {AGENT_SLEEP_SECONDS}"
        ),
    }
    (OUT / "real_environment.json").write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (OUT / "timeline.jsonl").write_text("\n".join(log_lines), encoding="utf-8")
    print("REAL_ENV_DONE")


if __name__ == "__main__":
    prepare_copy()
    asyncio.run(main())
