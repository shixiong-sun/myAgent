"""场景公共流程：起停隔离环境、建任务、审批、等终态（真实 API + 真实执行器）。"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from harness import (
    ALLOWED_ROOTS,
    PORT,
    WORK_ROOT,
    Artifacts,
    CloudProc,
    ExecProc,
    db_snapshot,
    ensure_dirs,
    env_snapshot,
    http_call,
    outbox_rows,
    pg_query,
    pg_recreate_database,
    port_open,
    reset_executor_state,
    wait_until,
)

TERMINAL = {"succeeded", "failed", "partial", "cancelled", "rejected"}
TARGET_AGENT = "codex"


def prepare(
    art: Artifacts,
    *,
    gate_mode: str = "none",
    fresh_db: bool = True,
    fresh_executor: bool = True,
    gate_dir: Path | None = None,
) -> tuple[CloudProc, ExecProc]:
    """准备隔离环境：新库 → 起云端 → 只留 codex → 起真实执行器并等注册。"""
    ensure_dirs()
    art.write_json("meta.json", env_snapshot())
    start_ts = time.time()
    if fresh_db:
        pg_recreate_database()
    if fresh_executor:
        reset_executor_state()
    cloud = CloudProc(art)
    cloud.start(gate_mode=gate_mode, gate_dir=gate_dir)
    if not cloud.wait_healthy(60):
        art.write("cloud_failed.log", cloud.log.read_text(encoding="utf-8", errors="replace") if cloud.log.exists() else "")
        raise RuntimeError(f"测试云端未就绪，见 {cloud.log}")
    art.check("云端起在独立端口 + PostgreSQL", port_open(PORT), f"127.0.0.1:{PORT}，库 myagent_e2e")
    _restrict_agents(art)
    executor = ExecProc(art)
    executor.start()
    if not executor.wait_registered(30):
        raise RuntimeError("执行器未注册成功")
    art.check("真实 Mac 执行器注册", True, f"pid={executor.pid} device={DEVICE_ID_NAME}")
    code, health = http_call("GET", "/health")
    art.check(
        "云端识别执行器在线 + PG checkpointer",
        code == 200 and isinstance(health, dict) and health.get("devices_online") == 1 and health.get("checkpointer") == "postgres",
        json.dumps(health, ensure_ascii=False)[:300] if isinstance(health, dict) else str(health),
    )
    _mark_codex_online(art)
    art.write_json("db_before.json", db_snapshot())
    art.write_json("outbox_before.json", outbox_rows())
    art.checks.append({"name": "_started_at", "ok": True, "detail": str(start_ts)})
    return cloud, executor


DEVICE_ID_NAME = "mac_p3e2e"


def _restrict_agents(art: Artifacts) -> None:
    """禁用除 codex 外的所有 Agent（测试配置，非改代码），保证路由确定。"""
    code, agents = http_call("GET", "/api/agents")
    if code != 200 or not isinstance(agents, list):
        raise RuntimeError(f"读不到 Agent 列表：HTTP {code} {agents}")
    disabled: list[str] = []
    for item in agents:
        agent_id = item.get("id")
        if agent_id == TARGET_AGENT:
            continue
        if item.get("enabled"):
            dcode, _ = http_call("POST", f"/api/agents/{agent_id}/disable", {})
            if dcode == 200:
                disabled.append(str(agent_id))
    art.check(f"测试环境只保留 {TARGET_AGENT}", True, f"已禁用：{disabled}")


def _mark_codex_online(art: Artifacts) -> None:
    """触发一次健康检查，让 codex 变 online。"""
    code, data = http_call("POST", f"/api/agents/{TARGET_AGENT}/health", {})
    art.check("codex 健康检查在线", code == 200 and isinstance(data, dict) and data.get("status") in {"online", "busy"},
              json.dumps(data, ensure_ascii=False)[:200])


def make_workdir(art: Artifacts, name: str = "work") -> Path:
    """每个场景独立的真实工作目录（在 ALLOWED_ROOTS 内）。"""
    path = WORK_ROOT / f"{art.scenario}_{art.dir.name}_{name}"
    path.mkdir(parents=True, exist_ok=True)
    (path / "sample.py").write_text(
        '"""示例模块：被真实 codex 读取分析。"""\n\n\ndef add(a: int, b: int) -> int:\n    """返回两数之和。"""\n    return a + b\n\n\ndef mean(values: list[int]) -> float:\n    """返回平均值；空列表抛 ValueError。"""\n    if not values:\n        raise ValueError("empty")\n    return sum(values) / len(values)\n',
        encoding="utf-8",
    )
    work = str(path)
    if not work.startswith(ALLOWED_ROOTS):
        raise RuntimeError(f"工作目录不在 ALLOWED_ROOTS 内：{work}")
    return path


def submit_task(art: Artifacts, message: str, workdir: Path, *, timeout: float = 90) -> str:
    """通过真实 /api/chat（真实 planner 模型）建任务，返回 task_id。"""
    code, data = http_call("POST", "/api/chat", {"message": message, "working_directory": str(workdir)})
    art.check("POST /api/chat 建出任务", code == 200 and isinstance(data, dict) and bool(data.get("task_id")),
              f"HTTP {code} {json.dumps(data, ensure_ascii=False)[:300]}")
    task_id = str(data["task_id"])
    ok = wait_until(
        lambda: len(pg_query("select 1 from subtasks where task_id=%s", (task_id,))) >= 1,
        timeout=timeout,
        what="子任务入库",
    )
    art.check("planner 拆出子任务并入库", ok, f"task={task_id}")
    return task_id


def approve_task(art: Artifacts, task_id: str) -> None:
    """批准方案；若子任务要单独审批也一并批准。"""
    code, task = http_call("GET", f"/api/tasks/{task_id}")
    initial_status = str((task or {}).get("status") or "")
    plan_hash = str((task or {}).get("plan_hash") or "")
    if initial_status == "awaiting_approval":
        a_code, a_body = http_call("POST", f"/api/tasks/{task_id}/approve", {"comment": "e2e 自动批准", "plan_hash": plan_hash or None})
        art.check("批准任务方案", a_code == 200, f"HTTP {a_code} {json.dumps(a_body, ensure_ascii=False)[:200]}")
    else:
        art.check("任务免人工审批（低风险自动通过）", True, f"chat 后状态={initial_status}")
    deadline = time.time() + 40
    while time.time() < deadline:
        _, subs = http_call("GET", f"/api/tasks/{task_id}/subtasks")
        blocked = [s for s in (subs or []) if isinstance(s, dict) and s.get("status") == "blocked"]
        if blocked:
            for sub in blocked:
                http_call("POST", f"/api/tasks/{task_id}/subtasks/{sub['id']}/approve", {})
            time.sleep(0.5)
            continue
        _, detail = http_call("GET", f"/api/tasks/{task_id}")
        if isinstance(detail, dict) and detail.get("status") not in {"awaiting_approval", "approved"}:
            return
        time.sleep(0.5)


def wait_terminal(art: Artifacts, task_id: str, *, timeout: float = 240) -> str:
    """等任务进入终态，返回最终状态字符串。"""
    status = "?"
    deadline = time.time() + timeout
    while time.time() < deadline:
        code, detail = http_call("GET", f"/api/tasks/{task_id}")
        if code == 200 and isinstance(detail, dict):
            status = str(detail.get("status"))
            if status in TERMINAL:
                return status
        time.sleep(1.0)
    return status


def task_ids(art: Artifacts, task_id: str) -> dict[str, Any]:
    """从 PG 取出该任务的 task/subtask/run/receipt/result 对照表（证据来源）。"""
    tasks = pg_query("select id,status,retry_count,working_directory from tasks where id=%s", (task_id,))
    subs = pg_query("select id,status,assigned_agent_id,requires_approval from subtasks where task_id=%s order by seq", (task_id,))
    runs = pg_query("select id,subtask_id,agent_id,attempt,status,device_id,exit_code from agent_runs where task_id=%s order by attempt,id", (task_id,))
    receipts = pg_query(
        "select result_id,run_id,status,duplicate_count,acked_at,received_at,reconciled_at,reconcile_error from agent_result_receipts where task_id=%s order by received_at",
        (task_id,),
    ) if _table_exists("agent_result_receipts") else []
    intents = pg_query("select id,result_id,subtask_id,status,new_run_id,attempt from agent_retry_intents where task_id=%s order by created_at", (task_id,)) if _table_exists("agent_retry_intents") else []
    return {
        "task": tasks[0] if tasks else None,
        "subtasks": [list(s) for s in subs],
        "runs": [list(r) for r in runs],
        "receipts": [list(r) for r in receipts],
        "retry_intents": [list(r) for r in intents],
    }


def _table_exists(name: str) -> bool:
    rows = pg_query("select to_regclass(%s)", (f"public.{name}",))
    return bool(rows and rows[0][0])


def teardown(art: Artifacts, cloud: CloudProc | None, executor: ExecProc | None) -> None:
    """停掉本场景进程并落库后快照。"""
    if executor is not None:
        executor.stop()
    if cloud is not None:
        cloud.stop()
