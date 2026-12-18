"""Agent 终态结果在云端 ACK 前必须留在本机 outbox。"""

import json

import pytest

from agent.executor.client import ExecutorClient
from agent.executor.idempotency import IdempotencyStore
from agent.schemas.enums import MessageType


class _FakeWebSocket:
    def __init__(self) -> None:
        self.sent: list[dict[str, object]] = []

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))


def test_idempotency_store_lists_and_deletes_outbox_keys(tmp_path) -> None:
    store = IdempotencyStore(tmp_path / "idempotency.db")
    store.put("agent_run:run-1", {"message_type": "agent.completed"})
    store.put("task:task-1:1", {"status": "completed"})

    assert store.list_prefix("agent_run:") == [
        ("agent_run:run-1", {"message_type": "agent.completed"})
    ]
    assert store.delete("agent_run:run-1") is True
    assert store.list_prefix("agent_run:") == []


@pytest.mark.anyio
async def test_reconnect_flushes_agent_result_outbox(tmp_path) -> None:
    client = ExecutorClient.__new__(ExecutorClient)
    client.device_id = "mac-1"
    client._store = IdempotencyStore(tmp_path / "idempotency.db")
    client._store.put(
        "agent_run:run-1",
        {
            "message_type": MessageType.AGENT_COMPLETED.value,
            "task_id": "task-1",
            "payload": {"run_id": "run-1", "status": "completed", "output": "done"},
        },
    )
    websocket = _FakeWebSocket()

    await client._flush_agent_results(websocket)

    assert len(websocket.sent) == 1
    assert websocket.sent[0]["type"] == MessageType.AGENT_COMPLETED.value
    assert websocket.sent[0]["payload"]["run_id"] == "run-1"
    assert client._store.list_prefix("agent_run:")


@pytest.mark.anyio
async def test_cloud_ack_deletes_persisted_agent_result(tmp_path) -> None:
    client = ExecutorClient.__new__(ExecutorClient)
    client._store = IdempotencyStore(tmp_path / "idempotency.db")
    client._store.put("agent_run:run-1", {"message_type": MessageType.AGENT_FAILED.value})

    await client._on_message(
        _FakeWebSocket(),
        json.dumps(
            {
                "type": MessageType.AGENT_RESULT_ACK.value,
                "payload": {"run_id": "run-1"},
            }
        ),
    )

    assert client._store.list_prefix("agent_run:") == []
