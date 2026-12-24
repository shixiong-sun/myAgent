"""Hermes Gateway session 取消确认测试。"""

from __future__ import annotations  # noqa: I001

import asyncio
import json
import subprocess
from typing import Any

import pytest

from agent.agents.adapters.cli import _OutputCollector, CliAdapter
from agent.agents.adapters.hermes import (
    _GATEWAY_STOP_SCRIPT,
    _stop_gateway_session_sync,
    HermesAdapter,
)
from agent.agents.base import AgentRequest
from agent.agents.registry import AgentRecord


def _adapter() -> HermesAdapter:
    record = AgentRecord(
        id="hermes",
        name="Hermes",
        adapter_type="cli",
        capabilities=["general_task"],
        config={
            "command": ["/usr/local/bin/hermes", "-z", "{prompt}"],
            "bash_args": [],
            "writes_args": [],
        },
        enabled=True,
        status="online",
        max_concurrency=1,
        timeout_seconds=30,
        last_health_at=None,
        last_error=None,
        permission_ceiling={"writes": False, "bash": False},
    )
    return HermesAdapter(record)


def _request() -> AgentRequest:
    return AgentRequest(
        run_id="run-1",
        agent_id="hermes",
        task_id="task-1",
        subtask_id="subtask-1",
        prompt="执行测试任务",
        capability="general_task",
        working_directory=None,
        timeout_seconds=30,
        context={},
    )


def test_hermes_z_template_becomes_stream_json_with_session_identity() -> None:
    """-z 不暴露 session_id；必须改用 chat stream-json 才能绑定 /stop。"""
    adapter = _adapter()
    args, use_stdin = adapter._build_args(_request())

    assert use_stdin is False
    assert args == [
        "/usr/local/bin/hermes",
        "chat",
        "-q",
        "执行测试任务",
        "--format",
        "stream-json",
    ]


@pytest.mark.anyio
async def test_stream_json_reader_captures_session_id_and_final_text() -> None:
    """初始化事件一到达就保存 session_id，终态事件提供最终文本。"""
    adapter = _adapter()
    adapter._session_required.add("run-1")
    stream = asyncio.StreamReader()
    session_id = "20261221_050130_deadbeef"
    stderr = asyncio.StreamReader()
    stderr.feed_data(f"Session: {session_id}\n".encode())
    stderr.feed_eof()
    await adapter._read_stream(
        stderr, _OutputCollector(), None, "log", 0, run_id="run-1"
    )
    assert adapter._session_ids["run-1"] == session_id

    events = [
        {"type": "system", "subtype": "init", "session_id": ""},
        {"type": "text", "text": "正在执行"},
        {
            "type": "result",
            "session_id": session_id,
            "text": "任务完成",
            "exit_code": 0,
        },
    ]
    stream.feed_data(
        "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in events).encode()
    )
    stream.feed_eof()
    collector = _OutputCollector()

    await adapter._read_stream(
        stream, collector, None, "progress", 20, run_id="run-1"
    )

    assert adapter._session_ids["run-1"] == "20261221_050130_deadbeef"
    assert "run-1" in adapter._session_required
    assert collector.text() == "任务完成"


@pytest.mark.anyio
async def test_hermes_cancel_fails_closed_without_gateway_stop_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """即使 CLI viewer 已退出，Gateway session 未确认停止也不能返回 True。"""
    adapter = _adapter()
    adapter._session_ids["run-1"] = "session-1"
    adapter._session_required.add("run-1")

    async def stop_session(_run_id: str, _session_id: str) -> bool:
        return False

    async def local_cancel(_self: CliAdapter, _run_id: str) -> bool:
        return True

    monkeypatch.setattr(adapter, "_stop_gateway_session", stop_session)
    monkeypatch.setattr(CliAdapter, "cancel", local_cancel)

    assert await adapter.cancel("run-1") is False


@pytest.mark.anyio
async def test_hermes_cancel_requires_both_gateway_and_local_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gateway /stop 与本机 CLI viewer 都确认结束后才返回 True。"""
    adapter = _adapter()
    adapter._session_ids["run-1"] = "session-1"
    adapter._session_required.add("run-1")

    async def stop_session(_run_id: str, _session_id: str) -> bool:
        return True

    async def local_cancel(_self: CliAdapter, _run_id: str) -> bool:
        return True

    async def local_stopped(_self: CliAdapter, _run_id: str) -> bool:
        return True

    monkeypatch.setattr(adapter, "_stop_gateway_session", stop_session)
    monkeypatch.setattr(CliAdapter, "cancel", local_cancel)
    monkeypatch.setattr(CliAdapter, "stopped", local_stopped)

    assert await adapter.cancel("run-1") is True
    assert await adapter.stopped("run-1") is True


@pytest.mark.anyio
async def test_hermes_stopped_is_false_when_session_stop_was_not_confirmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """进程组检查为 True 也不能覆盖缺失的 Gateway session 停止证据。"""
    adapter = _adapter()
    adapter._session_required.add("run-1")
    adapter._cancel_requested.add("run-1")

    async def local_stopped(_self: CliAdapter, _run_id: str) -> bool:
        return True

    monkeypatch.setattr(CliAdapter, "stopped", local_stopped)

    assert await adapter.stopped("run-1") is False


def test_gateway_stop_uses_session_scoped_kill_and_verifies_empty_roster(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """控制脚本只能逐个 kill 本 session 的进程，并在 process.list 复查后成功。"""
    executable = tmp_path / "hermes"
    executable.write_text("#!/usr/bin/python3\n", encoding="utf-8")
    captured: dict[str, Any] = {}

    def fake_run(args: list[str], **kwargs: Any) -> Any:
        captured["args"] = args
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(
            args,
            0,
            stdout=json.dumps({
                "killed": 1,
                "remaining_processes": 0,
                "remaining_subagents": 0,
            }),
            stderr="",
        )

    monkeypatch.setattr("agent.agents.adapters.hermes.subprocess.run", fake_run)

    assert _stop_gateway_session_sync(
        str(executable), "session-123", "work-profile"
    ) is True
    assert captured["args"][-2:] == ["session-123", "work-profile"]
    script = captured["args"][2]
    assert script == _GATEWAY_STOP_SCRIPT
    assert 'client.rpc("session.resume"' in script
    assert 'client.rpc("process.kill"' in script
    assert 'client.rpc("subagent.interrupt"' in script
    assert 'client.rpc("process.stop"' not in script
    assert captured["kwargs"]["env"]["HERMES_PROFILE"] == "work-profile"


def test_gateway_stop_fails_closed_when_process_tree_remains(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """任何进程树残留都不能返回停止成功。"""
    executable = tmp_path / "hermes"
    executable.write_text("#!/usr/bin/python3\n", encoding="utf-8")

    def fake_run(args: list[str], **kwargs: Any) -> Any:
        return subprocess.CompletedProcess(
            args,
            2,
            stdout=json.dumps({
                "killed": 1,
                "remaining_processes": 1,
                "remaining_subagents": 0,
            }),
            stderr="",
        )

    monkeypatch.setattr("agent.agents.adapters.hermes.subprocess.run", fake_run)

    assert _stop_gateway_session_sync(str(executable), "session-123") is False
