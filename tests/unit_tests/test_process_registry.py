"""Agent 进程登记恢复测试：真实 POSIX 子进程组 + 独立 SQLite。"""

from __future__ import annotations

import asyncio
import os
import signal
import sqlite3
import sys
from pathlib import Path

import pytest

from agent.executor.process_registry import ProcessRegistry

pytestmark = pytest.mark.anyio


@pytest.mark.skipif(os.name != "posix", reason="进程组恢复只在 POSIX 平台验证")
async def test_new_registry_instance_can_cancel_previous_process_group(
    tmp_path: Path,
) -> None:
    """模拟执行器重启：新 Registry 从 SQLite 找回 run 并终止整个进程组。"""
    db_path = tmp_path / "executor.db"
    first_registry = ProcessRegistry(db_path)
    child_code = (
        "import subprocess,sys,time; "
        "subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); "
        "time.sleep(60)"
    )
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        child_code,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    assert process.pid is not None
    try:
        first_registry.register("run_restart_recovery", process.pid, process.pid)

        # 新对象代表执行器重启后重新打开同一个本地 SQLite 文件。
        restarted_registry = ProcessRegistry(db_path)
        assert "run_restart_recovery" in restarted_registry.active_run_ids()

        stopped = await restarted_registry.cancel(
            "run_restart_recovery", grace_seconds=0.2
        )
        assert stopped is True
        await asyncio.wait_for(process.wait(), timeout=3)
        assert "run_restart_recovery" not in restarted_registry.active_run_ids()
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        if process.returncode is None:
            await asyncio.wait_for(process.wait(), timeout=3)


@pytest.mark.skipif(os.name != "posix", reason="进程组身份校验只在 POSIX 平台验证")
async def test_registry_refuses_to_kill_reused_pid_identity(
    tmp_path: Path,
) -> None:
    """PID/启动时间不匹配时必须拒绝 kill，避免误杀系统复用后的其他进程。"""
    registry = ProcessRegistry(tmp_path / "executor.db")
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import time; time.sleep(60)",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    assert process.pid is not None
    try:
        registry.register("run_identity_mismatch", process.pid, process.pid)
        with sqlite3.connect(registry.path) as conn:
            conn.execute(
                "UPDATE active_agent_processes SET leader_started_at = ? WHERE run_id = ?",
                ("deliberately-wrong-start-token", "run_identity_mismatch"),
            )

        assert await registry.cancel("run_identity_mismatch") is False
        assert process.returncode is None, "身份不匹配时不得终止进程"
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        if process.returncode is None:
            await asyncio.wait_for(process.wait(), timeout=3)
