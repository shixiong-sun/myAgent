"""Agent 进程登记恢复测试：真实 POSIX 子进程组 + 独立 SQLite。"""

from __future__ import annotations

import asyncio
import json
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


@pytest.mark.skipif(os.name != "posix", reason="进程组身份恢复只在 POSIX 平台验证")
async def test_registry_can_cancel_group_after_leader_exits(
    tmp_path: Path,
) -> None:
    """主进程先退出、子进程仍在原组时，用登记成员身份安全恢复取消。"""
    registry = ProcessRegistry(tmp_path / "executor.db")
    child_code = "import time; time.sleep(60)"
    parent_code = (
        "import subprocess,sys; "
        f"subprocess.Popen([sys.executable, '-c', {child_code!r}], "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)"
    )
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        parent_code,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    assert process.pid is not None
    try:
        await asyncio.wait_for(process.wait(), timeout=3)
        registry.register("run_leader_exited", process.pid, process.pid)

        record = registry.get("run_leader_exited")
        assert record is not None
        assert json.loads(record.member_identities)

        assert await registry.cancel("run_leader_exited", grace_seconds=0.2) is True
        assert "run_leader_exited" not in registry.active_run_ids()
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


@pytest.mark.skipif(os.name != "posix", reason="进程组身份恢复只在 POSIX 平台验证")
async def test_registry_refuses_reused_group_when_leader_is_gone(
    tmp_path: Path,
) -> None:
    """leader 已退出且当前成员不匹配登记快照时，不能误杀复用 PGID 的新进程组。"""
    registry = ProcessRegistry(tmp_path / "executor.db")
    child_code = "import time; time.sleep(60)"
    parent_code = (
        "import subprocess,sys; "
        f"subprocess.Popen([sys.executable, '-c', {child_code!r}], "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)"
    )
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        parent_code,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    assert process.pid is not None
    try:
        await asyncio.wait_for(process.wait(), timeout=3)
        registry.register("run_stale_group_identity", process.pid, process.pid)
        with sqlite3.connect(registry.path) as conn:
            conn.execute(
                "UPDATE active_agent_processes SET member_identities = ? WHERE run_id = ?",
                (json.dumps([[99999999, "wrong-start-token"]]), "run_stale_group_identity"),
            )

        assert await registry.cancel("run_stale_group_identity") is False
        assert registry._group_members(process.pid), "身份不匹配时原进程组不得被终止"
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


@pytest.mark.skipif(os.name != "posix", reason="执行器重启恢复只在 POSIX 平台验证")
async def test_host_runner_recovers_and_cancels_run_after_restart(tmp_path: Path) -> None:
    """HostRunner 重建后应从共享 SQLite 恢复 run，并确认进程组停止。"""
    from agent.executor.host_runner import AgentHostRunner

    db_path = tmp_path / "executor.db"
    first_registry = ProcessRegistry(db_path)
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
        first_registry.register("run_host_restart", process.pid, process.pid)

        restarted_runner = AgentHostRunner(spool_path=db_path)
        assert "run_host_restart" in restarted_runner.active_run_ids()
        assert await restarted_runner.cancel("run_host_restart") is True
        await asyncio.wait_for(process.wait(), timeout=3)
        assert "run_host_restart" not in restarted_runner.active_run_ids()
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        if process.returncode is None:
            await asyncio.wait_for(process.wait(), timeout=3)


@pytest.mark.skipif(os.name != "posix", reason="未知进程身份 fail-closed 只在 POSIX 平台验证")
async def test_host_runner_does_not_claim_unknown_run_stopped(tmp_path: Path) -> None:
    """重启后没有持久化身份记录时，不得把未知 run 当作已停止。"""
    from agent.executor.host_runner import AgentHostRunner

    runner = AgentHostRunner(spool_path=tmp_path / "executor.db")
    assert await runner.cancel("run_without_registry") is False
    assert "run_without_registry" not in runner.active_run_ids()


async def test_stopped_proof_survives_executor_restart_without_process_record(
    tmp_path: Path,
) -> None:
    """取消发生在进程启动前时，HostRunner 的停止证明也必须跨重启保留。"""
    from agent.executor.host_runner import AgentHostRunner

    db_path = tmp_path / "executor.db"
    first_runner = AgentHostRunner(spool_path=db_path)
    first_runner._mark_stopped("run_cancelled_before_start")

    restarted_runner = AgentHostRunner(spool_path=db_path)
    assert (
        restarted_runner._process_registry.is_stopped("run_cancelled_before_start")
        is True
    )
    assert await restarted_runner.cancel("run_cancelled_before_start") is True
    assert "run_cancelled_before_start" not in restarted_runner.active_run_ids()
    assert await restarted_runner.cancel("unknown_run") is False

@pytest.mark.skipif(os.name != "posix", reason="进程组恢复只在 POSIX 平台验证")
def test_register_persists_stop_proof_when_process_already_exited(
    tmp_path: Path,
) -> None:
    """进程在登记前已退出时，也要落停止墓碑，避免重启后丢失停止证明。"""
    registry = ProcessRegistry(tmp_path / "executor.db")
    missing_pid = 2_147_483_647

    registry.register("run_exited_before_registration", missing_pid, missing_pid)

    assert registry.is_stopped("run_exited_before_registration") is True
    assert registry.get("run_exited_before_registration") is None

