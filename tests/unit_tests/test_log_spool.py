"""本地 Agent 日志 spool 的持久化、重连与 ACK 测试。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent.executor.client import ExecutorClient
from agent.executor.log_spool import AgentLogSpool
from agent.executor.result_spool import AgentResultSpool
from agent.schemas.enums import MessageType


def test_log_spool_survives_restart_until_cloud_ack(tmp_path: Path) -> None:
    """重建 Spool 对象后未确认日志仍在；只有 ACK 才会删除。"""
    path = tmp_path / "executor.sqlite3"
    first = AgentLogSpool(path)
    log_id = first.append(
        task_id="task_spool",
        run_id="run_spool",
        subtask_id="sub_spool",
        agent_id="hermes",
        kind="agent_log",
        message="[stderr] transient network error",
    )

    assert first.count() == 1
    assert first.mark_sent(log_id) is True
    assert first.pending() == []
    assert first.pending(retry_after_seconds=0)[0]["log_id"] == log_id

    restarted = AgentLogSpool(path)
    restarted.reset_inflight()
    pending = restarted.pending()

    assert len(pending) == 1
    assert pending[0]["log_id"] == log_id
    assert pending[0]["task_id"] == "task_spool"
    assert pending[0]["run_id"] == "run_spool"
    assert pending[0]["message"] == "[stderr] transient network error"

    assert restarted.acknowledge(log_id) is True
    assert restarted.acknowledge(log_id) is False
    assert restarted.count() == 0


def test_log_spool_rejects_unscoped_records(tmp_path: Path) -> None:
    """没有 task_id/run_id 的日志不能进入补传队列。"""
    spool = AgentLogSpool(tmp_path / "executor.sqlite3")

    try:
        spool.append(
            task_id="",
            run_id="run_spool",
            subtask_id=None,
            agent_id=None,
            kind="agent_log",
            message="unscoped",
        )
    except ValueError as exc:
        assert "task_id" in str(exc)
    else:
        raise AssertionError("缺少 task_id 的日志不应被接受")



@pytest.mark.anyio
async def test_client_replays_pending_logs_and_deletes_only_after_ack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """重连补传只标记已发送；收到云端 ACK 后才删除本地记录。"""
    path = tmp_path / "executor.sqlite3"
    settings = SimpleNamespace(
        idempotency_db_path=path,
        executor_ws_url="ws://127.0.0.1:8765/ws/executor",
        device_token=None,
    )
    monkeypatch.setattr("agent.executor.client.get_settings", lambda: settings)
    monkeypatch.setattr("agent.executor.host_runner.get_settings", lambda: settings)

    spool = AgentLogSpool(path)
    log_ids = [
        spool.append(
            task_id="task_replay",
            run_id="run_replay",
            subtask_id="sub_replay",
            agent_id="codex",
            kind="agent_log",
            message=f"[stdout] line-{index}",
        )
        for index in range(3)
    ]

    client = ExecutorClient(
        url="ws://127.0.0.1:8765/ws/executor",
        token="test-token",
        device_id="device_replay",
    )

    class FakeWebSocket:
        def __init__(self) -> None:
            self.sent: list[dict[str, Any]] = []

        async def send(self, raw: str) -> None:
            self.sent.append(json.loads(raw))

    websocket = FakeWebSocket()
    client._host_runner.reset_pending_log_sends()
    await client._flush_pending_agent_logs(websocket)

    assert [item["payload"]["log_id"] for item in websocket.sent] == log_ids
    assert client._host_runner.pending_logs() == []
    assert client._host_runner.pending_log_count() == 3

    for log_id in log_ids:
        await client._on_message(
            websocket,
            json.dumps(
                {
                    "type": MessageType.AGENT_LOG_ACK.value,
                    "payload": {"log_id": log_id},
                }
            ),
        )

    assert client._host_runner.pending_log_count() == 0


@pytest.mark.anyio
async def test_client_replays_pending_results_and_deletes_only_after_ack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """最终结果重连补传；只有云端持久化 ACK 才能删除本地结果。"""
    path = tmp_path / "executor.sqlite3"
    settings = SimpleNamespace(
        idempotency_db_path=path,
        executor_ws_url="ws://127.0.0.1:8765/ws/executor",
        device_token=None,
    )
    monkeypatch.setattr("agent.executor.client.get_settings", lambda: settings)
    monkeypatch.setattr("agent.executor.host_runner.get_settings", lambda: settings)

    spool = AgentResultSpool(path)
    payload = {
        "run_id": "run_result_replay",
        "output": "已经完成的工作结果",
        "exit_code": 0,
        "artifacts": [],
        "meta": {"stopped": True},
    }
    spool.append(
        task_id="task_result_replay",
        run_id="run_result_replay",
        message_type=MessageType.AGENT_COMPLETED.value,
        payload=payload,
    )

    client = ExecutorClient(
        url="ws://127.0.0.1:8765/ws/executor",
        token="test-token",
        device_id="device_result_replay",
    )

    class FakeWebSocket:
        def __init__(self) -> None:
            self.sent: list[dict[str, Any]] = []

        async def send(self, raw: str) -> None:
            self.sent.append(json.loads(raw))

    websocket = FakeWebSocket()
    client._host_runner.reset_pending_result_sends()
    await client._flush_pending_agent_results(websocket)

    assert len(websocket.sent) == 1
    assert websocket.sent[0]["type"] == MessageType.AGENT_COMPLETED.value
    assert websocket.sent[0]["payload"] == payload
    assert client._host_runner.pending_result_count() == 1

    await client._on_message(
        websocket,
        json.dumps(
            {
                "type": MessageType.AGENT_RESULT_ACK.value,
                "payload": {"run_id": "run_result_replay"},
            }
        ),
    )
    assert client._host_runner.pending_result_count() == 0
