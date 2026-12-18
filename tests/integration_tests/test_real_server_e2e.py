"""B11 真实服务器端到端：真 uvicorn + 真 TCP/HTTP + 真 WebSocket + 真子进程。

这条用例刻意不用 ASGITransport、不 monkeypatch 任何适配器、不打真实 LLM：
    1. 把 tests/fakes/fake_agent.py 复制成 tmp/bin/claude（真可执行文件）；
    2. 起真实 uvicorn（系统分配端口）与真实执行器（python -m agent.executor）；
    3. 直接往 SQLite 插已审批的任务 + 两个子任务（依赖关系：review → host）；
    4. 走真实 HTTP：POST /approve → 轮询终态 → 校验 /subtasks、/runs、/report、SSE；
    5. finally 里按进程组清理，连跑多遍也不会留下孤儿进程。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import httpx

from tests.integration_tests.real_process_helpers import (
    E2E_API_TOKEN,
    build_process_env,
    free_port,
    insert_approved_task,
    install_fake_claude,
    start_executor,
    start_uvicorn,
    wait_for_health,
    write_agents_yaml,
)

TASK_ID = "task_b11_e2e"
REVIEW_ID = "sub_b11_review"
HOST_ID = "sub_b11_host"
TERMINAL = {"succeeded", "partial", "failed", "rejected", "cancelled"}


def _consume_sse(
    url: str,
    headers: dict[str, str],
    events: list[dict[str, Any]],
    errors: list[str],
    ready: threading.Event,
    done: threading.Event,
) -> None:
    """后台线程：连上 SSE 后持续收事件，任务关闭时自然结束。"""
    try:
        with httpx.Client(
            trust_env=False, timeout=httpx.Timeout(30.0, read=30.0)
        ) as client:
            with client.stream("GET", url, headers=headers) as response:
                response.raise_for_status()
                ready.set()
                for line in response.iter_lines():
                    if line.startswith("data: "):
                        events.append(json.loads(line[len("data: ") :]))
    except Exception as exc:  # noqa: BLE001 - 错误原文带回主线程断言
        errors.append(f"{type(exc).__name__}：{exc}")
    finally:
        done.set()


def _wait_devices_online(
    base_url: str,
    executor: Any,
    headers: dict[str, str],
    timeout: float = 30.0,
) -> dict[str, Any]:
    """轮询云端 /health，直到执行器真连上（devices_online >= 1）。"""
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        if not executor.alive():
            raise AssertionError(
                "执行器提前退出\n"
                f"--- 执行器日志 ---\n{executor.logs()}"
            )
        try:
            response = httpx.get(
                f"{base_url}/health", headers=headers, timeout=2.0, trust_env=False
            )
            if response.status_code == 200:
                last = response.json()
                if int(last.get("devices_online") or 0) >= 1:
                    return last
        except Exception:  # noqa: BLE001 - 服务器刚起时连接被拒是正常的
            pass
        time.sleep(0.2)
    raise AssertionError(
        f"执行器未在 {timeout}s 内上线，最后 health={last}\n"
        f"--- 执行器日志 ---\n{executor.logs()}"
    )


def _wait_task_terminal(
    client: httpx.Client, task_id: str, timeout: float = 60.0
) -> dict[str, Any]:
    """轮询任务详情直到终态；超时给出最后状态与任务错误。"""
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        response = client.get(f"/api/tasks/{task_id}")
        assert response.status_code == 200, response.text
        last = response.json()
        if last.get("status") in TERMINAL:
            return last
        time.sleep(0.1)
    raise AssertionError(
        f"任务 {task_id} 未在 {timeout}s 内到达终态，"
        f"最后状态={last.get('status')}，error={last.get('error')!r}"
    )


def test_real_server_end_to_end(tmp_path: Path) -> None:
    """真服务器 + 真执行器：两条子任务分别由本机 CLI 与 Host Agent 真跑完。"""
    bin_dir = install_fake_claude(tmp_path)
    agents_yaml = write_agents_yaml(tmp_path)
    workdir = tmp_path / "work"
    workdir.mkdir()
    db_path = tmp_path / "e2e.db"
    port = free_port()
    base_url = f"http://127.0.0.1:{port}"
    headers = {"X-API-Token": E2E_API_TOKEN}
    env = build_process_env(
        bin_dir=bin_dir,
        agents_yaml=agents_yaml,
        db_path=db_path,
        checkpoint_db=tmp_path / "checkpoints.db",
        idempotency_db=tmp_path / "executor_idempotency.db",
        extra={"ALLOWED_ROOTS": str(tmp_path)},
    )

    cloud = None
    executor = None
    sse_thread: threading.Thread | None = None
    try:
        # ------------------------------------------------------------ 1. 起云端
        cloud = start_uvicorn(port, env, tmp_path / "cloud.log")
        wait_for_health(
            cloud, base_url, E2E_API_TOKEN, timeout=30.0
        )

        # ------------------------------------------------------------ 2. 插已审批任务
        plan_hash = insert_approved_task(
            db_path,
            task_id=TASK_ID,
            subtasks=[
                {
                    "id": REVIEW_ID,
                    "title": "审查代码",
                    "description": "阅读目标文件并给出审查结论",
                    "capability": "code_review",
                    "depends_on": [],
                },
                {
                    "id": HOST_ID,
                    "title": "整理文件",
                    "description": "在本机完成文件整理",
                    "capability": "file_operations",
                    "depends_on": [REVIEW_ID],
                },
            ],
            working_directory=str(workdir),
        )

        # ------------------------------------------------------------ 3. 起执行器并等上线
        executor = start_executor(
            f"ws://127.0.0.1:{port}/ws/executor",
            env,
            tmp_path / "executor.log",
        )
        health = _wait_devices_online(base_url, executor, headers)
        assert int(health["devices_online"]) >= 1

        # ------------------------------------------------------------ 4. 先订阅 SSE，再批准
        events: list[dict[str, Any]] = []
        sse_errors: list[str] = []
        sse_ready = threading.Event()
        sse_done = threading.Event()
        sse_thread = threading.Thread(
            target=_consume_sse,
            args=(
                f"{base_url}/api/tasks/{TASK_ID}/events",
                headers,
                events,
                sse_errors,
                sse_ready,
                sse_done,
            ),
            daemon=True,
        )
        sse_thread.start()
        assert sse_ready.wait(10.0), (
            f"SSE 连接未就绪：{sse_errors}\n--- 云端日志 ---\n{cloud.logs()}"
        )

        with httpx.Client(
            base_url=base_url, headers=headers, timeout=30.0, trust_env=False
        ) as client:
            approved = client.post(
                f"/api/tasks/{TASK_ID}/approve",
                json={"comment": "B11 真实链路", "plan_hash": plan_hash},
            )
            assert approved.status_code == 200, approved.text

            final = _wait_task_terminal(client, TASK_ID, timeout=60.0)
            assert final["status"] == "succeeded", (
                f"任务未成功：{final.get('status')}，error={final.get('error')!r}\n"
                f"--- 云端日志 ---\n{cloud.logs()}\n"
                f"--- 执行器日志 ---\n{executor.logs()}"
            )

            # ---- 子任务：两条都 completed，且分别由正确 Agent 承接 ----
            subtasks = client.get(f"/api/tasks/{TASK_ID}/subtasks").json()
            by_capability = {row["capability"]: row for row in subtasks}
            assert [row["status"] for row in subtasks] == ["completed", "completed"]
            assert by_capability["code_review"]["agent_id"] == "claude_code"
            assert by_capability["file_operations"]["agent_id"] == "host_agent"
            assert by_capability["file_operations"]["dependencies"] == [REVIEW_ID]

            # ---- 运行记录：两条 exit_code=0，输出来自真实 fake Agent 子进程 ----
            runs = client.get(f"/api/tasks/{TASK_ID}/runs").json()
            assert len(runs) == 2, runs
            by_agent = {run["agent_id"]: run for run in runs}
            assert set(by_agent) == {"claude_code", "host_agent"}
            for run in runs:
                assert run["status"] == "completed"
                assert run["exit_code"] == 0

            # ---- 汇总报告：固定三段中文标题必须出现 ----
            report = client.get(f"/api/tasks/{TASK_ID}/report")
            assert report.status_code == 200, report.text
            payload = report.json()
            assert payload["status"] == "succeeded"
            markdown = payload["markdown"]
            for section in ("总体结论", "执行时间线", "各 Agent 结果要点"):
                assert section in markdown, markdown

        # ---- SSE：至少一条真实事件（批准/状态迁移/子任务进度） ----
        assert sse_done.wait(30.0), (
            f"SSE 未在任务结束后关闭：{sse_errors}\n--- 云端日志 ---\n{cloud.logs()}"
        )
        assert sse_thread is not None
        sse_thread.join(timeout=5.0)
        assert not sse_errors, sse_errors
        assert events, "SSE 没有收到任何事件"
        assert any(event.get("kind") == "task_status" for event in events), events

        # ---- 直接读库：完整 output（API 只回尾部 500 字）证明是真子进程输出 ----
        conn = sqlite3.connect(db_path, timeout=30)
        try:
            approval = conn.execute(
                "SELECT decision, plan_hash FROM task_approvals WHERE task_id = ?",
                (TASK_ID,),
            ).fetchone()
            assert approval == ("approve", plan_hash), approval

            rows = conn.execute(
                "SELECT agent_id, output, exit_code, meta FROM agent_runs "
                "WHERE task_id = ? ORDER BY started_at",
                (TASK_ID,),
            ).fetchall()
        finally:
            conn.close()
        assert len(rows) == 2, rows
        db_by_agent = {row[0]: row for row in rows}
        cli_output = db_by_agent["claude_code"][1] or ""
        host_output = db_by_agent["host_agent"][1] or ""
        assert cli_output.startswith("claude 假结果："), cli_output
        # Host 侧走通用 CLI 适配器，落库的是 fake claude 的原始 JSON（含 result 字段）
        assert '"result"' in host_output, host_output
        assert "claude 假结果" in host_output, host_output
        for row in rows:
            assert row[2] == 0
            meta = json.loads(row[3] or "{}")
            assert str(meta.get("binary", "")).endswith("/bin/claude"), meta
    finally:
        if executor is not None:
            executor.stop()
        if cloud is not None:
            cloud.stop()
