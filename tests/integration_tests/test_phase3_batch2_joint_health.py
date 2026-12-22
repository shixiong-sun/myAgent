"""联合验收（F7 + F8）：死信统计正确、上报到 /health、且不再重发。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytestmark = pytest.mark.anyio


class _ClientSocket:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))


def _client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from agent.executor.client import ExecutorClient

    settings = SimpleNamespace(
        idempotency_db_path=tmp_path / "joint-executor.sqlite3",
        executor_ws_url="ws://127.0.0.1:8765/ws/executor",
        device_token=None,
    )
    monkeypatch.setattr("agent.executor.client.get_settings", lambda: settings)
    monkeypatch.setattr("agent.executor.host_runner.get_settings", lambda: settings)
    return ExecutorClient(
        url="ws://127.0.0.1:8765/ws/executor",
        token="test-token",
        device_id="mac_joint",
    )


async def test_joint_f7_f8_dead_letter_reported_to_health_and_not_resent(
    client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent.api.routes.ws import _handle_message
    from agent.schemas.enums import MessageType
    from agent.schemas.messages import WsEnvelope
    from agent.services.registry import DeviceConnection, registry

    executor = _client(tmp_path, monkeypatch)
    runner = executor._host_runner

    # 1) 一条待确认 + 一条被云端永久拒绝进入死信
    record = runner._result_outbox.enqueue(
        run_id="run_joint_dead",
        task_id="task_joint_dead",
        agent_id="claude_code",
        subtask_id=None,
        status="completed",
        payload={"run_id": "run_joint_dead", "output": "done", "exit_code": 0, "meta": {"stopped": True}},
    )
    rejected_id = record["result_id"]
    await executor._on_message(
        _ClientSocket(),
        json.dumps(
            {
                "type": MessageType.AGENT_RESULT_REJECTED.value,
                "payload": {"result_id": rejected_id, "reason": "该 run 已有不同的历史终态结果"},
            }
        ),
    )
    pending_record = runner._result_outbox.enqueue(
        run_id="run_joint_pending",
        task_id="task_joint_pending",
        agent_id="claude_code",
        subtask_id=None,
        status="completed",
        payload={"run_id": "run_joint_pending", "output": "done", "exit_code": 0, "meta": {"stopped": True}},
    )
    stats = {"available": True, **runner.result_outbox_stats()}
    assert stats["pending_results"] == 1
    assert stats["dead_letter_results"] == 1

    # 2) 执行端心跳把指标报给云端（真实 _handle_message 心跳路径）
    sock = _ClientSocket()
    registry._devices["mac_joint"] = DeviceConnection(
        device_id="mac_joint",
        name="mac_joint",
        hostname="mac_joint",
        platform="macOS",
        websocket=sock,
        agent_ids=["claude_code"],
    )
    try:
        await _handle_message(
            WsEnvelope(
                type=MessageType.DEVICE_HEARTBEAT.value,
                device_id="mac_joint",
                payload={"result_outbox_stats": stats},
            ),
            device_id="mac_joint",
        )
        outbox = (await client.get("/health")).json()["agent_result_outbox"]
        assert outbox["pending_results"] == 1
        assert outbox["dead_letter_results"] == 1
        assert outbox["reported_devices"] == 1
        assert outbox["unavailable_devices"] == 0
        device_row = outbox["devices"][0]
        assert device_row["device_id"] == "mac_joint"
        assert device_row["pending_results"] == 1
        assert device_row["dead_letter_results"] == 1
    finally:
        registry._devices.pop("mac_joint", None)

    # 3) 重启执行端：只有待确认那条会被补传，死信不重发
    restarted = _client(tmp_path, monkeypatch)
    socket = _ClientSocket()
    await restarted._on_message(
        socket,
        json.dumps({"type": MessageType.DEVICE_REGISTERED.value, "payload": {"device_id": "mac_joint"}}),
    )
    assert restarted._result_flush_task is not None
    await restarted._result_flush_task
    sent_run_ids = [
        message["payload"].get("run_id")
        for message in socket.sent
        if message["type"] in ("agent.completed", "agent.failed")
    ]
    assert sent_run_ids == ["run_joint_pending"]
    assert sent_run_ids != ["run_joint_dead"]
    assert restarted._host_runner.pending_result_count() == 1
    assert restarted._host_runner.get_result(rejected_id) is not None
    assert [item["result_id"] for item in restarted._host_runner.dead_letter_results()] == [rejected_id]
    assert pending_record["result_id"] not in {item["result_id"] for item in restarted._host_runner.dead_letter_results()}
