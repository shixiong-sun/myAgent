#!/usr/bin/env python3
"""事件可靠性真机验收：起真 uvicorn，跑 4 个故障场景。

为什么要有这个脚本：
    单测用 monkeypatch 把 `_write_batch` 打桩，能证明「重试逻辑存在」，
    但证明不了「真服务 + 真 SQLite + 真 HTTP 流」整条链路的行为。
    外部审查（ChatGPT 第二轮）指出的两条 P1（补投上限、全局流混入日志）
    只有在真服务上才看得见。

四个场景：
    S1 断线补投：读到一半断开，带 after=<最后收到的 id> 重连，只补后面的
    S2 重启恢复：SIGTERM 杀掉云端，同库重启，历史事件仍然回放得出来
    S3 离线积压：攒 1500 条后重连，必须一条不漏地补齐（以前单页 1000 条会静默丢 500）
    S4 白名单：run_log / log 属于排障日志，不许出现在全局流（手机会被刷屏）

用法：
    uv run python scripts/verify_events_reliability.py
    uv run python scripts/verify_events_reliability.py --keep   # 保留临时目录与日志

退出码 0 = 四个场景全过。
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
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

REPO = Path(__file__).resolve().parent.parent
API_TOKEN = "verify_events_token"


def log(message: str) -> None:
    """带时间戳的进度输出（脚本可能跑几十秒，用户要看得出卡在哪）。"""
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def free_port() -> int:
    """系统分配一个空闲端口（写死端口会和本机正在跑的服务撞车）。"""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def make_env(port: int, db: Path, workdir: Path) -> dict[str, str]:
    """服务进程环境：临时库、本地令牌、开发模式（不要求执行器在线）。"""
    env = dict(os.environ)
    env.update(
        {
            "DATABASE_URL": f"sqlite+aiosqlite:///{db}",
            "HOST": "127.0.0.1",
            "PORT": str(port),
            "API_TOKEN": API_TOKEN,
            "DEVICE_TOKEN": "verify_device_token",
            "NOTIFY_CHANNEL": "log",
            "APP_ENV": "development",
            "ORCHESTRATOR_MODE": "agents",
            "ALLOWED_ROOTS": str(workdir),
            # 事件补投的分页大小故意设小，让「跨页」在本机几秒内就能验证
            "EVENT_RETENTION_DAYS": "7",
        }
    )
    return env


def spawn_server(port: int, env: dict[str, str], logfile: Path) -> subprocess.Popen[bytes]:
    """后台起 uvicorn（独立进程组，方便整组清理）。

    start_new_session 是必须的：`uv run` 只是包装进程，
    只 kill 它会留下真正的 uvicorn 占着端口，重启场景会连到旧进程。
    """
    handle = logfile.open("ab")
    return subprocess.Popen(
        [
            "uv",
            "run",
            "uvicorn",
            "agent.api.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        cwd=str(REPO),
        env=env,
        stdout=handle,
        stderr=handle,
        start_new_session=True,
    )


def stop_server(process: subprocess.Popen[bytes] | None) -> None:
    """SIGTERM 整个进程组，10 秒不退就 SIGKILL（macOS 没有 timeout 命令）。"""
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


def wait_ready(base: str, timeout: float = 60) -> dict[str, Any]:
    """轮询 /health 直到服务就绪（不用 sleep 猜时间）。"""
    deadline = time.time() + timeout
    last: dict[str, Any] = {}
    while time.time() < deadline:
        try:
            response = httpx.get(f"{base}/health", timeout=2, trust_env=False)
            if response.status_code == 200:
                last = response.json()
                return last
        except Exception:  # noqa: BLE001 - 还没起来
            pass
        time.sleep(0.3)
    raise SystemExit(f"服务没就绪：{last}")


def client(base: str) -> httpx.Client:
    """带令牌的客户端。trust_env=False：系统代理会劫走 127.0.0.1。"""
    return httpx.Client(
        base_url=base,
        headers={"X-API-Token": API_TOKEN},
        timeout=30,
        trust_env=False,
    )


def insert_events(db: Path, rows: list[tuple[str, str, str]]) -> int:
    """直接往 execution_logs 插事件行，返回最后一条 id。

    为什么不走 HTTP：这条链路上「事件从哪来」不重要，重要的是
    真 SQLite + 真 replay 查询 + 真 SSE 流；用 SQL 造数据能精确控制规模（1500 条）。
    写入路径本身（重试、队列丢弃、关闭刷盘）由 tests/unit_tests/test_event_store.py 覆盖。
    """
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    stamped = [
        (task_id, kind, "info", message, None, None, now.strftime("%Y-%m-%d %H:%M:%S.%f"))
        for task_id, kind, message in rows
    ]
    conn = sqlite3.connect(db, timeout=30)
    try:
        conn.executemany(
            "insert into execution_logs "
            "(task_id, kind, level, message, subtask_id, agent_id, created_at) "
            "values (?, ?, ?, ?, ?, ?, ?)",
            stamped,
        )
        conn.commit()
        row = conn.execute("select max(id) from execution_logs").fetchone()
        return int(row[0] or 0)
    finally:
        conn.close()


def read_sse(
    base: str,
    *,
    path: str = "/api/events",
    after: int | None = None,
    seconds: float = 8.0,
    want: int | None = None,
) -> tuple[list[dict[str, Any]], list[int]]:
    """读一段 SSE，返回 (事件列表, 携带的 id 列表)。

    read 超时必须大于服务端心跳 15s，否则「两个事件之间没数据」会被判成 ReadTimeout。
    want 给定时，收够这么多条就主动断开（流本身永不结束）。
    """
    params = {"after": after} if after is not None else None
    events: list[dict[str, Any]] = []
    ids: list[int] = []
    current_id: int | None = None
    deadline = time.time() + seconds
    stream_timeout = httpx.Timeout(connect=10.0, read=20.0, write=10.0, pool=10.0)
    with client(base) as http, http.stream(
        "GET", path, params=params, timeout=stream_timeout
    ) as response:
        assert response.status_code == 200, response.read()
        for line in response.iter_lines():
            if not line:
                continue
            if line.startswith("id: "):
                current_id = int(line[4:].strip())
            elif line.startswith("data: "):
                payload = json.loads(line[6:])
                events.append(payload)
                if current_id is not None:
                    ids.append(current_id)
                current_id = None
                if want is not None and len(events) >= want:
                    break
            if time.time() > deadline:
                break
    return events, ids


# --------------------------------------------------------------------- 场景
def scenario_s1_reconnect(base: str, db: Path) -> None:
    """S1 断线补投：断开后带 after 重连，只补后面的事件。"""
    task = "verify_s1"
    last_id = insert_events(
        db, [(task, "subtask_started", f"s1-{idx}") for idx in range(5)]
    )
    all_events, all_ids = read_sse(base, after=last_id - 5, want=5)
    assert len(all_events) == 5, f"S1 首次连接应收到 5 条，实际 {len(all_events)}"
    assert all_ids == sorted(all_ids), "S1 事件 id 必须递增"

    # 模拟「读到第 3 条就断线」
    resume_from = all_ids[2]
    insert_events(db, [(task, "subtask_completed", "s1-断线后发生的")])
    # 断线之后还有 3 条没确认：s1-3、s1-4、断线期间新产生的那条
    tail, _ = read_sse(base, after=resume_from, want=3)
    messages = [event["message"] for event in tail]
    assert "s1-3" in messages, f"S1 补投漏了第 4 条：{messages}"
    assert "s1-断线后发生的" in messages, f"S1 补投漏了断线期间的新事件：{messages}"
    assert "s1-0" not in messages, f"S1 重复回放了已确认收到的事件：{messages}"


def scenario_s2_restart(base: str, db: Path, port: int, env: dict[str, str],
                        logfile: Path, server: subprocess.Popen[bytes]) -> subprocess.Popen[bytes]:
    """S2 重启恢复：杀掉云端再起，历史事件仍能回放。"""
    task = "verify_s2"
    last_id = insert_events(db, [(task, "task_status", "s2-重启前")])
    before, _ = read_sse(base, after=last_id - 1, want=1)
    assert before and before[0]["message"] == "s2-重启前", "S2 重启前就读不到，前置条件不成立"

    log("S2：SIGTERM 停云端…")
    stop_server(server)
    log("S2：同库重启…")
    restarted = spawn_server(port, env, logfile)
    wait_ready(base)

    after_restart, _ = read_sse(base, after=last_id - 1, want=1)
    assert after_restart, "S2 重启后历史事件没了"
    assert after_restart[0]["message"] == "s2-重启前", (
        f"S2 重启后回放内容不对：{after_restart[0]}"
    )
    return restarted


def scenario_s3_backlog(base: str, db: Path, backlog: int = 1500) -> None:
    """S3 离线积压：攒 1500 条后重连必须补齐（以前单页上限会静默丢）。"""
    task = "verify_s3"
    cursor = insert_events(db, [(task, "subtask_started", "s3-游标")])
    log(f"S3：插入 {backlog} 条积压事件…")
    insert_events(
        db, [(task, "subtask_started", f"s3-{idx}") for idx in range(backlog)]
    )
    events, ids = read_sse(base, after=cursor, seconds=60, want=backlog)
    assert len(events) == backlog, (
        f"S3 积压 {backlog} 条只补回 {len(events)} 条 —— 分页失效，客户端会永久丢事件"
    )
    assert len(set(ids)) == backlog, "S3 事件 id 有重复"
    assert events[0]["message"] == "s3-0" and events[-1]["message"] == f"s3-{backlog - 1}"


def scenario_s4_global_whitelist(base: str, db: Path) -> None:
    """S4 白名单：run_log / log 不许出现在全局流。"""
    task = "verify_s4"
    cursor = insert_events(db, [(task, "task_status", "s4-基线")])
    insert_events(
        db,
        [
            (task, "run_log", "s4-Agent-输出-不该出现"),
            (task, "log", "s4-普通日志-不该出现"),
            (task, "subtask_completed", "s4-子任务完成"),
            (task, "reminder", "s4-提醒"),
        ],
    )
    events, _ = read_sse(base, after=cursor, want=2)
    kinds = [event["kind"] for event in events]
    messages = [event["message"] for event in events]
    assert kinds == ["subtask_completed", "reminder"], f"S4 全局流混进了噪音：{kinds}"
    assert not any("不该出现" in message for message in messages), (
        f"S4 排障日志泄漏到手机推送：{messages}"
    )


def main() -> int:
    """起服务 → 依次跑 4 个场景 → 清理。"""
    parser = argparse.ArgumentParser(description="事件可靠性真机验收")
    parser.add_argument("--keep", action="store_true", help="保留临时目录与日志")
    args = parser.parse_args()

    workdir = Path(tempfile.mkdtemp(prefix="verify_events_"))
    db = workdir / "events.db"
    logfile = workdir / "server.log"
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    env = make_env(port, db, workdir)
    server: subprocess.Popen[bytes] | None = None
    failures: list[str] = []
    log(f"临时目录 {workdir}，端口 {port}")
    try:
        server = spawn_server(port, env, logfile)
        health = wait_ready(base)
        log(f"服务就绪：{health}")

        steps: list[tuple[str, Any]] = [
            ("S1 断线补投", lambda: scenario_s1_reconnect(base, db)),
        ]
        for name, step in steps:
            try:
                step()
                log(f"{name} ✅")
            except AssertionError as exc:
                failures.append(f"{name}：{exc}")
                log(f"{name} ❌ {exc}")

        try:
            server = scenario_s2_restart(base, db, port, env, logfile, server)
            log("S2 重启恢复 ✅")
        except AssertionError as exc:
            failures.append(f"S2 重启恢复：{exc}")
            log(f"S2 重启恢复 ❌ {exc}")

        for name, step in [
            ("S3 离线积压 1500 条", lambda: scenario_s3_backlog(base, db)),
            ("S4 全局流白名单", lambda: scenario_s4_global_whitelist(base, db)),
        ]:
            try:
                step()
                log(f"{name} ✅")
            except AssertionError as exc:
                failures.append(f"{name}：{exc}")
                log(f"{name} ❌ {exc}")

        health = wait_ready(base)
        stats = health.get("events", {})
        log(f"事件写入指标：{stats}")
        if stats.get("write_failed"):
            failures.append(f"写库失败计数非零：{stats}")
    finally:
        stop_server(server)
        if args.keep:
            log(f"保留现场：{workdir}")
        else:
            shutil.rmtree(workdir, ignore_errors=True)

    if failures:
        log("失败项：")
        for item in failures:
            log(f"  - {item}")
        return 1
    log("四个场景全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
