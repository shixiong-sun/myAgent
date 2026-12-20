"""Executor WebSocket 取消回执发送测试。"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from agent.executor.client import ExecutorClient
from agent.schemas.enums import MessageType


class _WebSocket:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))


@pytest.mark.anyio
async def test_agent_cancelled_ack_uses_current_websocket() -> None:
    """AGENT_CANCELLED 必须使用当前连接，不能引用尚未赋值的 target。"""
    client = ExecutorClient.__new__(ExecutorClient)
    client._websocket = None
    client.device_id = "mac-test"
    websocket = _WebSocket()

    async def handle_run(send: Any, _payload: dict[str, Any]) -> None:
        await send(
            MessageType.AGENT_CANCELLED,
            "task-1",
            {"run_id": "run-1", "stopped": True},
        )

    client._host_runner = SimpleNamespace(handle_run=handle_run)

    await client._run_agent(
        websocket,
        {"task_id": "task-1", "payload": {"run_id": "run-1"}},
    )

    assert len(websocket.sent) == 1
    assert websocket.sent[0]["type"] == MessageType.AGENT_CANCELLED.value
    assert websocket.sent[0]["payload"] == {"run_id": "run-1", "stopped": True}
