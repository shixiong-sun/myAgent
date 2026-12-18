"""Agent Host 日志事件必须先落库，再向本机执行器 ACK。"""

from types import SimpleNamespace

import pytest

from agent.api.routes import ws as ws_route
from agent.db.models import AgentRun, ExecutionLog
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

    persisted, is_new = await ws_route._persist_agent_event(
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

    persisted = await ws_route._persist_agent_event(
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
