"""Agent Host 日志事件必须先落库，再向本机执行器 ACK。"""

import asyncio
import json
from types import SimpleNamespace

import pytest

from agent.api.routes import ws as ws_route
from agent.db.models import AgentRun, ExecutionLog
from agent.executor.client import ExecutorClient
from agent.schemas.enums import MessageType


class _FakeSession:
    def __init__(self, run, existing_id=None):
        self.run = run
        self.existing_id = existing_id
        self.added = []
        self.committed = False

    async def get(self, model, run_id):
        assert model is AgentRun
        return self.run

    async def scalar(self, statement):
        return self.existing_id

    def add(self, row):
        self.added.append(row)

    async def commit(self):
        self.committed = True

    async def rollback(self):
        self.committed = False


class _FakeSessionContext:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, exc_type, exc, traceback):
        return None


@pytest.mark.anyio
async def test_agent_log_event_is_persisted_with_idempotency_key(monkeypatch: pytest.MonkeyPatch) -> None:
    run = SimpleNamespace(task_id="task-1", subtask_id="sub-1", agent_id="claude")
    session = _FakeSession(run)
    monkeypatch.setattr(
        ws_route,
        "get_session_factory",
        lambda: lambda: _FakeSessionContext(session),
    )

    persisted, is_new, _task_id, _subtask_id, _agent_id, _stored_message = await ws_route._persist_agent_event(
        "run-1",
        "evt-1",
        {"message": "检查完成"},
        MessageType.AGENT_LOG,
        "mac-1",
    )

    assert persisted is True
    assert is_new is True
    assert session.committed is True
    assert len(session.added) == 1
    row = session.added[0]
    assert isinstance(row, ExecutionLog)
    assert row.event_id == "evt-1"
    assert row.task_id == "task-1"
    assert row.subtask_id == "sub-1"
    assert row.agent_id == "claude"
    assert row.device_id == "mac-1"
    assert row.message == "检查完成"


@pytest.mark.anyio
async def test_duplicate_agent_event_is_ack_safe_without_new_log(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = SimpleNamespace(task_id="task-1", subtask_id=None, agent_id="claude")
    session = _FakeSession(run, existing_id=42)
    monkeypatch.setattr(
        ws_route,
        "get_session_factory",
        lambda: lambda: _FakeSessionContext(session),
    )

    persisted, is_new, _task_id, _subtask_id, _agent_id, _stored_message = await ws_route._persist_agent_event(
        "run-1",
        "evt-1",
        {"message": "重复日志"},
        MessageType.AGENT_LOG,
        "mac-1",
    )

    assert persisted is True
    assert is_new is False
    assert session.added == []
    assert session.committed is False


class _FakeOutbox:
    def __init__(self):
        self.items = {}
        self.deleted = []

    def put(self, key, value):
        self.items[key] = value
        return True

    def delete(self, key):
        self.deleted.append(key)
        self.items.pop(key, None)


class _FakeHostRunner:
    async def handle_run(self, send, payload):
        await send(
            MessageType.AGENT_LOG,
            "task-1",
            {"run_id": payload["run_id"], "message": "持久化日志"},
        )


@pytest.mark.anyio
async def test_agent_result_receipt_preserves_host_audit_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回执持久化与 finish_run 并发时，不能覆盖 AgentResult.meta 审计字段。"""
    run = SimpleNamespace(
        task_id="task-1",
        subtask_id="sub-1",
        agent_id="claude",
        meta={"existing": "keep-me"},
    )
    session = _FakeSession(run)
    monkeypatch.setattr(
        ws_route,
        "get_session_factory",
        lambda: lambda: _FakeSessionContext(session),
    )
    payload = {
        "run_id": "run-1",
        "output": "完成",
        "exit_code": 0,
        "meta": {
            "binary": "/tmp/fake/bin/claude",
            "permission_audit": {"effective_allow_writes": False},
        },
    }

    persisted = await ws_route._persist_agent_result(
        "run-1", payload, MessageType.AGENT_COMPLETED, accepted=True
    )

    assert persisted is True
    assert session.committed is True
    assert run.meta["existing"] == "keep-me"
    assert run.meta["binary"] == "/tmp/fake/bin/claude"
    assert run.meta["permission_audit"] == {"effective_allow_writes": False}
    assert run.meta["host_result_delivery"] == "accepted"
    assert run.meta["host_result_receipt"]["payload"] == payload


@pytest.mark.anyio
async def test_executor_outboxes_agent_logs_before_socket_send() -> None:
    client = ExecutorClient.__new__(ExecutorClient)
    client._store = _FakeOutbox()
    client._host_runner = _FakeHostRunner()
    client._websocket = None
    client._event_outbox_lock = asyncio.Lock()

    await client._run_agent(None, {"task_id": "task-1", "payload": {"run_id": "run-1"}})

    assert len(client._store.items) == 1
    key, entry = next(iter(client._store.items.items()))
    assert key.startswith("agent_event:run-1:")
    assert entry["message_type"] == MessageType.AGENT_LOG.value
    assert entry["payload"]["event_id"]


@pytest.mark.anyio
async def test_executor_deletes_agent_event_only_after_cloud_ack() -> None:
    client = ExecutorClient.__new__(ExecutorClient)
    client._store = _FakeOutbox()
    key = "agent_event:run-1:evt-1"
    client._store.put(key, {"payload": {"event_id": "evt-1"}})

    await client._on_message(
        None,
        json.dumps(
            {
                "type": MessageType.AGENT_EVENT_ACK.value,
                "payload": {"run_id": "run-1", "event_id": "evt-1"},
            }
        ),
    )

    assert client._store.deleted == [key]
    assert key not in client._store.items
