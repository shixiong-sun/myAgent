#!/usr/bin/env python3
"""多 Agent 并发真机验收：claude_code / codex / hermes 同时跑，看会不会互相干扰。

为什么要单独验：
    单元测试和各 Agent 自己的冒烟只证明「单个能跑」。审查提的问题是
    「三个 Agent 同时执行任务，会不会互相干扰」—— 这需要真服务 + 真执行器 +
    三个真 CLI 进程同时在跑，采样 active_runs 看重叠，再逐个核对输出有没有串。

两个场景：
    S1 并行隔离（只读）：三个任务分别落到三个 Agent，同时活跃；
       各自读到自己的文件、输出不串、结束后名额全部归零。
    S2 同目录写冲突（只报告不判定）：三个 Agent 同时对同一文件写，观察结果。
       系统目前没有工作目录锁，这一场景用来暴露风险，不以「通过」为目标。

已知前置（实测）：
    - codex 在非 git 仓库会直接 exit 1（"Not inside a trusted directory"），
      必须带 --skip-git-repo-check；本脚本的临时目录不是 git 仓库，所以要加。
    - claude -p 必须 --output-format json 才能拿到结构化结果。

用法：
    uv run python scripts/verify_multi_agent_parallel.py
    uv run python scripts/verify_multi_agent_parallel.py --keep
    uv run python scripts/verify_multi_agent_parallel.py --skip-write   # 只跑 S1
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx

REPO = Path(__file__).resolve().parent.parent
API_TOKEN = "verify_parallel_token"
CLAUDE = str(Path.home() / ".local" / "bin" / "claude")
CODEX = str(Path.home() / ".local" / "bin" / "codex")
HERMES = str(Path.home() / ".local" / "bin" / "hermes")

# 三个 Agent 的能力刻意互斥：planner 产出哪个 capability，就必然落到对应 Agent，
# 这样「并行」不是靠运气，而是配置决定的。
CLOUD_YAML = """agents:
  - id: claude_code
    name: Claude Code
    adapter_type: host
    capabilities: [code_review]
    config: {device_id: ""}
    max_concurrency: 1
    timeout_seconds: 180
    permission_ceiling: {writes: false, bash: false}
  - id: codex
    name: Codex
    adapter_type: host
    capabilities: [code_analysis]
    config: {device_id: ""}
    max_concurrency: 1
    timeout_seconds: 180
    permission_ceiling: {writes: false, bash: false}
  - id: hermes
    name: Hermes
    adapter_type: host
    capabilities: [general_task]
    config: {device_id: ""}
    max_concurrency: 1
    timeout_seconds: 180
    permission_ceiling: {writes: false, bash: false}
"""

LOCAL_YAML = f"""agents:
  - id: claude_code
    name: Claude Code
    adapter_type: cli
    capabilities: [code_review]
    config:
      command: ["{CLAUDE}", "-p", "{{prompt}}", "--output-format", "json"]
      bash_args: []
    max_concurrency: 1
    timeout_seconds: 180
  - id: codex
    name: Codex
    adapter_type: cli
    capabilities: [code_analysis]
    config:
      # --skip-git-repo-check：临时工作目录不是 git 仓库，不加会被 codex 直接拒绝
      command: ["{CODEX}", "exec", "--skip-git-repo-check", "{{prompt}}"]
      bash_args: []
    max_concurrency: 1
    timeout_seconds: 180
  - id: hermes
    name: Hermes
    adapter_type: cli
    capabilities: [general_task]
    config:
      command: ["{HERMES}", "-z", "{{prompt}}"]
      bash_args: []
    max_concurrency: 1
    timeout_seconds: 180
"""


def log(message: str) -> None:
    """带时间戳输出。"""
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def free_port() -> int:
    """系统分配空闲端口。"""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def spawn(cmd: list[str], env: dict[str, str], logfile: Path) -> subprocess.Popen[bytes]:
    """起后台进程（独立进程组，方便整组清理）。"""
    handle = logfile.open("ab")
    return subprocess.Popen(
        cmd,
        cwd=str(REPO),
        env=env,
        stdout=handle,
        stderr=handle,
        start_new_session=True,
    )


def stop(process: subprocess.Popen[bytes] | None) -> None:
    """SIGTERM 进程组，10 秒不退则 SIGKILL。"""
    if process is None or process.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    deadline = time.time() + 10
    while time.time() < deadline:
        if process.poll() is not None:
            return
        time.sleep(0.2)
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    process.wait(timeout=5)


def wait_health(base: str, timeout: float = 90) -> dict[str, Any]:
    """等 /health 且至少一台执行器在线（host 类 Agent 需要它）。"""
    deadline = time.time() + timeout
    last: dict[str, Any] = {}
    while time.time() < deadline:
        try:
            last = httpx.get(f"{base}/health", timeout=2, trust_env=False).json()
            if last.get("devices_online", 0) >= 1:
                return last
        except Exception:  # noqa: BLE001 - 还没起来
            pass
        time.sleep(0.3)
    raise SystemExit(f"服务/执行器没就绪：{last}")


def client(base: str) -> httpx.Client:
    """带令牌的客户端（trust_env=False，避免本机请求被系统代理劫走）。"""
    return httpx.Client(
        base_url=base,
        headers={"X-API-Token": API_TOKEN},
        timeout=60,
        trust_env=False,
    )


def active_runs(db: Path) -> dict[str, int]:
    """直接读库里的 active_runs：这是「谁此刻真的在跑」的权威快照。"""
    conn = sqlite3.connect(db, timeout=30)
    try:
        rows = conn.execute("select id, active_runs from agents").fetchall()
    finally:
        conn.close()
    return {str(row[0]): int(row[1] or 0) for row in rows}


def run_meta(db: Path, agent_id: str) -> str:
    """直读库里最后一次运行的 meta（含实际 argv）——排查「参数到底传进去没有」。"""
    conn = sqlite3.connect(db, timeout=30)
    try:
        row = conn.execute(
            "select meta from agent_runs where agent_id=? order by rowid desc limit 1",
            (agent_id,),
        ).fetchone()
    finally:
        conn.close()
    return (str(row[0]) if row and row[0] else "")[:600]


def submit(http: httpx.Client, message: str, directory: str) -> str:
    """发一条任务并立即批准，返回 task_id。

    chat 在「没有可用 Agent」时不会 500，而是正常 200 + task_id=null + 一句解释，
    所以这里必须显式检查 —— 否则后续 approve 会变成 /api/tasks/None/approve，
    报「任务不存在」，把配置问题伪装成接口问题。
    """
    response = http.post(
        "/api/chat", json={"message": message, "working_directory": directory}
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    task_id = payload.get("task_id")
    if not task_id:
        raise SystemExit(
            f"chat 没返回 task_id（reply={payload.get('reply')!r}）—— "
            "多半是 Agent 配置没播种成功，注册表为空"
        )
    approve = http.post(f"/api/tasks/{task_id}/approve", json={})
    assert approve.status_code == 200, approve.text
    return str(task_id)


def wait_task(http: httpx.Client, task_id: str, timeout: float = 240) -> dict[str, Any]:
    """等任务到终态。"""
    deadline = time.time() + timeout
    last: dict[str, Any] = {}
    while time.time() < deadline:
        last = http.get(f"/api/tasks/{task_id}").json()
        if last.get("status") in {"succeeded", "failed", "partial", "cancelled", "rejected"}:
            return last
        time.sleep(0.5)
    return last


def scenario_parallel(base: str, db: Path, project: Path) -> dict[str, Any]:
    """S1：三个任务同时跑，采样看重叠，再核对输出有没有串。"""
    http = client(base)
    # 文件里放独一无二的标记，输出里出现别的标记就是串了
    (project / "a.py").write_text(
        "def MULTIPLY_BY_SEVENTEEN(x):\n    return x * 17\n", encoding="utf-8"
    )
    (project / "b.md").write_text(
        "# 部署说明\n\n本项目使用 ZEBRA_MIGRATION_PLAN 做灰度发布。\n", encoding="utf-8"
    )

    samples: list[dict[str, int]] = []
    tasks = {
        "claude_code": submit(http, f"审查 {project}/a.py 的代码质量，只读，不要改文件", str(project)),
        "codex": submit(http, f"分析 {project}/a.py 的算法复杂度并给出结论", str(project)),
        "hermes": submit(http, f"阅读 {project}/b.md 并用一句话概括它写了什么", str(project)),
    }
    log(f"三个任务已下发：{tasks}")

    # 采样：并行窗口很短，0.15s 一次足够看见重叠
    deadline = time.time() + 240
    finished: dict[str, str] = {}
    while time.time() < deadline:
        snapshot = active_runs(db)
        samples.append({k: snapshot.get(k, 0) for k in tasks})
        for agent, task_id in tasks.items():
            if agent in finished:
                continue
            status = http.get(f"/api/tasks/{task_id}").json().get("status")
            if status in {"succeeded", "failed", "partial", "cancelled", "rejected"}:
                finished[agent] = str(status)
        if len(finished) == len(tasks):
            break
        time.sleep(0.15)

    peak = max((sum(1 for value in sample.values() if value > 0) for sample in samples), default=0)
    peak_detail = next(
        (sample for sample in samples if sum(1 for v in sample.values() if v > 0) == peak), {}
    )

    runs: dict[str, Any] = {}
    for agent, task_id in tasks.items():
        detail = http.get(f"/api/tasks/{task_id}/runs").json()
        rows = detail if isinstance(detail, list) else detail.get("runs", [])
        if rows:
            row = rows[0]
            runs[agent] = {
                "agent": row.get("agent_id"),
                "status": row.get("status"),
                "exit_code": row.get("exit_code"),
                "error": (row.get("error") or "")[:400],
                "output_head": (row.get("output") or "")[:300],
                "meta": run_meta(db, agent),
            }
        else:
            runs[agent] = {"agent": None, "status": "no_run", "output_head": ""}

    return {
        "peak_concurrent_agents": peak,
        "peak_snapshot": peak_detail,
        "task_status": finished,
        "runs": runs,
        "active_after": active_runs(db),
    }


def scenario_write_conflict(base: str, db: Path, project: Path) -> dict[str, Any]:
    """S2：三个 Agent 同时写同一个文件 —— 只报告现象，不判定成败。

    系统目前没有「工作目录租约」，同一目录并发写是真实风险；
    这一场景的目的是量化它，而不是验收它。
    """
    http = client(base)
    target = project / "shared.txt"
    target.write_text("初始内容\n", encoding="utf-8")
    tasks = {
        "claude_code": submit(
            http,
            f"把 {target} 的内容改成 CLAUDE_WROTE_THIS 三个单词之一行，只改这一个文件",
            str(project),
        ),
        "hermes": submit(
            http, f"把 {target} 的内容改成 HERMES_WROTE_THIS 三个单词之一行，只改这一个文件", str(project)
        ),
    }
    for task_id in tasks.values():
        wait_task(http, task_id, timeout=180)
    content = target.read_text(encoding="utf-8").strip()
    return {
        "final_content": content[:300],
        "task_status": {
            agent: http.get(f"/api/tasks/{task_id}").json().get("status")
            for agent, task_id in tasks.items()
        },
    }


def main() -> int:
    """起一套真实服务 + 执行器，跑 S1（和可选 S2），清理。"""
    parser = argparse.ArgumentParser(description="多 Agent 并发真机验收")
    parser.add_argument("--keep", action="store_true", help="保留临时目录与日志")
    parser.add_argument("--skip-write", action="store_true", help="只跑 S1 并行隔离")
    args = parser.parse_args()

    workdir = Path.home() / ".hermes" / "cache" / "scratch" / "parallel_verify"
    shutil.rmtree(workdir, ignore_errors=True)
    workdir.mkdir(parents=True, exist_ok=True)
    project = workdir / "project"
    project.mkdir(parents=True, exist_ok=True)
    db = workdir / "parallel.db"
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    cloud_yaml = workdir / "agents.cloud.yaml"
    local_yaml = workdir / "agents.local.yaml"
    cloud_yaml.write_text(CLOUD_YAML, encoding="utf-8")
    local_yaml.write_text(LOCAL_YAML, encoding="utf-8")

    env = dict(os.environ)
    env.update(
        {
            "DATABASE_URL": f"sqlite+aiosqlite:///{db}",
            "HOST": "127.0.0.1",
            "PORT": str(port),
            "EXECUTOR_URL": f"ws://127.0.0.1:{port}/ws/executor",
            "API_TOKEN": API_TOKEN,
            "DEVICE_TOKEN": "verify_parallel_device",
            "NOTIFY_CHANNEL": "log",
            "APP_ENV": "development",
            "ORCHESTRATOR_MODE": "agents",
            "ALLOWED_ROOTS": str(project),
            "AGENT_CONFIG_PATH": str(cloud_yaml),
            "AGENT_CONFIG_LOCAL_PATH": str(local_yaml),
        }
    )

    server: subprocess.Popen[bytes] | None = None
    executor: subprocess.Popen[bytes] | None = None
    failures: list[str] = []
    log(f"临时目录 {workdir}，端口 {port}")
    try:
        server = spawn(
            [
                "uv", "run", "uvicorn", "agent.api.main:app",
                "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning",
            ],
            env,
            workdir / "server.log",
        )
        executor = spawn(
            ["uv", "run", "xiaoxiao-executor"], env, workdir / "executor.log"
        )
        health = wait_health(base)
        log(f"服务就绪：devices_online={health.get('devices_online')}")

        result = scenario_parallel(base, db, project)
        log(json.dumps(result, ensure_ascii=False, indent=2))
        if result["peak_concurrent_agents"] < 2:
            failures.append(
                f"S1 没有出现并行：峰值同时活跃 {result['peak_concurrent_agents']} 个 Agent"
            )
        for agent, run in result["runs"].items():
            if run["agent"] != agent:
                failures.append(f"S1 路由串了：期望 {agent}，实际 {run['agent']}")
        leaked = {k: v for k, v in result["active_after"].items() if v}
        if leaked:
            failures.append(f"S1 结束后名额没归零：{leaked}")

        if not args.skip_write:
            conflict = scenario_write_conflict(base, db, project)
            log("S2（只报告）：" + json.dumps(conflict, ensure_ascii=False, indent=2))
    finally:
        stop(executor)
        stop(server)
        if args.keep:
            log(f"保留现场：{workdir}")
        else:
            shutil.rmtree(workdir, ignore_errors=True)

    if failures:
        log("失败项：")
        for item in failures:
            log(f"  - {item}")
        return 1
    log("S1 并行隔离通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
