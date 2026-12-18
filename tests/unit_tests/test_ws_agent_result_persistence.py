"""云端必须先持久化 Agent 结果，才能 ACK 执行器 outbox。"""

from types import SimpleNamespace

import pytest

from agent.api.routes import ws as ws_route
from agent.schemas.enums import MessageType


class _FakeSession:
    def __init__(self, row: object) -> None:
        self.row = row
        self.committed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return None

    async def get(self, model, run_id: str):
        return self.row

    async def commit(self) -> None:
        self.committed = True


class _FakeFactory:
    def __init__(self, session: _FakeSession) -> None:
        self.session = session

    def __call__(self) -> _FakeSession:
        return self.session


@pytest.mark.anyio
async def test_accepted_agent_result_is_persisted_before_ack(monkeypatch: pytest.MonkeyPatch) -> None:
    row = SimpleNamespace(
        status="running", meta={}, output=None, error=None, exit_code=None, finished_at=None
    )
    session = _FakeSession(row)
    monkeypatch.setattr(ws_route, "get_session_factory", lambda: _FakeFactory(session))

    persisted = await ws_route._persist_agent_result(
        "run-1",
        {"run_id": "run-1", "output": "completed output", "exit_code": 0, "meta": {"binary": "claude"}},
        MessageType.AGENT_COMPLETED,
        accepted=True,
    )

    assert persisted is True
    assert session.committed is True
    # 状态与并发名额由 TaskService.finish_run 原子收尾，网关只持久化回执。
    assert row.status == "running"
    assert row.output is None
    assert row.meta["host_result_delivery"] == "accepted"
    assert row.meta["host_result_receipt"]["payload"]["output"] == "completed output"


@pytest.mark.anyio
async def test_late_agent_result_is_saved_without_reopening_timed_out_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = SimpleNamespace(
        status="timeout", meta={"existing": "value"}, output=None, error="timed out",
        exit_code=None, finished_at=None,
    )
    session = _FakeSession(row)
    monkeypatch.setattr(ws_route, "get_session_factory", lambda: _FakeFactory(session))

    persisted = await ws_route._persist_agent_result(
        "run-1",
        {"run_id": "run-1", "output": "late output", "meta": {}},
        MessageType.AGENT_COMPLETED,
        accepted=False,
    )

    assert persisted is True
    assert row.status == "timeout"
    assert row.meta["existing"] == "value"
    assert row.meta["late_result"]["payload"]["output"] == "late output"


@pytest.mark.anyio
async def test_agent_result_is_not_acknowledged_when_persistence_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = SimpleNamespace(status="running", meta={})

    class BrokenSession(_FakeSession):
        async def commit(self) -> None:
            raise RuntimeError("database unavailable")

    session = BrokenSession(row)
    monkeypatch.setattr(ws_route, "get_session_factory", lambda: _FakeFactory(session))

    persisted = await ws_route._persist_agent_result(
        "run-1", {"run_id": "run-1"}, MessageType.AGENT_FAILED, accepted=True
    )
    assert persisted is False
