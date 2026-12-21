"""Agent 原始日志落库与任务日志游标分页测试。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import agent.services.event_store as event_store_module
from agent.db.models import Base, ExecutionLog
from agent.schemas.enums import MessageType
from agent.schemas.messages import WsEnvelope
from agent.services.event_store import EventStore
from agent.services.task_service import TaskService

pytestmark = pytest.mark.anyio


@pytest.fixture
async def session_factory(
    tmp_path: Path,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'agent-logs.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        await engine.dispose()


async def test_ws_agent_log_is_persisted_with_run_identity(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """收到 agent.log 后既实时推给 broker，也写入可查询的 execution_logs。"""
    from agent.api.routes.ws import _handle_message
    from agent.services.registry import registry

    acknowledgements: list[tuple[str, WsEnvelope]] = []

    async def fake_send(device_id: str, envelope: WsEnvelope) -> None:
        acknowledgements.append((device_id, envelope))

    monkeypatch.setattr(registry, "send", fake_send)
    store = EventStore(session_factory=session_factory)
    monkeypatch.setattr(event_store_module, "event_store", store)

    from agent.agents.adapters.host import agent_run_broker

    delivered: list[tuple[str, str]] = []
    run_id = "run_agent_log_persist"
    agent_run_broker.register(
        run_id,
        "device_log_test",
        5,
        on_event=lambda kind, message: delivered.append((kind, message)),
    )
    try:
        await _handle_message(
            WsEnvelope(
                type=MessageType.AGENT_LOG.value,
                device_id="device_log_test",
                task_id="task_log_test",
                payload={
                    "run_id": run_id,
                    "subtask_id": "subtask_log_test",
                    "agent_id": "claude_code",
                    "message": "stderr: permission denied",
                    "log_id": "source_event_log_1",
                },
            ),
            device_id="device_log_test",
        )

        assert delivered == [("log", "stderr: permission denied")]
        async with session_factory() as session:
            row = await session.scalar(
                select(ExecutionLog).where(ExecutionLog.run_id == run_id)
            )
        assert row is not None
        assert row.task_id == "task_log_test"
        assert row.subtask_id == "subtask_log_test"
        assert row.agent_id == "claude_code"
        assert row.device_id == "device_log_test"
        assert row.kind == "agent_log"
        assert row.message == "stderr: permission denied"
        assert row.source_event_id == "source_event_log_1"
        assert len(acknowledgements) == 1
        assert acknowledgements[0][0] == "device_log_test"
        assert acknowledgements[0][1].type == MessageType.AGENT_LOG_ACK.value
        assert acknowledgements[0][1].payload["log_id"] == "source_event_log_1"

        # Host 未收到 ACK 时重发同一 log_id，云端只保留一条记录并再次 ACK。
        await _handle_message(
            WsEnvelope(
                type=MessageType.AGENT_LOG.value,
                device_id="device_log_test",
                task_id="task_log_test",
                payload={
                    "run_id": run_id,
                    "subtask_id": "subtask_log_test",
                    "agent_id": "claude_code",
                    "message": "stderr: permission denied",
                    "log_id": "source_event_log_1",
                },
            ),
            device_id="device_log_test",
        )
        async with session_factory() as session:
            rows = (
                await session.scalars(
                    select(ExecutionLog).where(ExecutionLog.run_id == run_id)
                )
            ).all()
        assert len(rows) == 1
        assert len(acknowledgements) == 2
    finally:
        agent_run_broker.forget(run_id)


async def test_task_logs_support_after_id_pagination(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """日志超过单页上限后，客户端可用 after_id 接着读取，不会永远只看到头部。"""
    async with session_factory() as session:
        session.add_all(
            [
                ExecutionLog(task_id="task_page_logs", kind="agent_log", message=f"log-{i}")
                for i in range(5)
            ]
        )
        await session.commit()
        first_page = await TaskService(session).logs_of(
            "task_page_logs", limit=2, after_id=0
        )
        assert [row.message for row in first_page] == ["log-0", "log-1"]

        next_page = await TaskService(session).logs_of(
            "task_page_logs", limit=2, after_id=first_page[-1].id
        )
        assert [row.message for row in next_page] == ["log-2", "log-3"]


async def test_agent_log_ack_waits_for_database_commit(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """带 spool ID 的日志只有事务提交后才 ACK，不能只因入队成功就确认。"""
    store = EventStore(session_factory=session_factory)
    await store.start()
    original = store._write_batch
    entered = asyncio.Event()
    release = asyncio.Event()

    async def delayed_write(events: list[dict[str, Any]]) -> None:
        entered.set()
        await release.wait()
        await original(events)

    monkeypatch.setattr(store, "_write_batch", delayed_write)
    record_task = asyncio.create_task(
        store.record_audit(
            task_id="task_ack_commit",
            run_id="run_ack_commit",
            source_event_id="spool_ack_commit",
            message="persist before ACK",
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        assert not record_task.done(), "入队不能提前完成 ACK"
        release.set()
        await asyncio.wait_for(record_task, timeout=2)

        async with session_factory() as session:
            row = await session.scalar(
                select(ExecutionLog).where(
                    ExecutionLog.source_event_id == "spool_ack_commit"
                )
            )
        assert row is not None
        assert row.message == "persist before ACK"
    finally:
        release.set()
        await store.stop()


async def test_agent_log_ack_waiter_is_released_when_writer_is_forced_to_stop(
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """writer 超时关闭时必须取消未完成 ACK Future，不能挂死 WebSocket handler。"""
    store = EventStore(session_factory=session_factory, stop_timeout=0.01)
    await store.start()
    entered = asyncio.Event()

    async def blocked_write(_events: list[dict[str, Any]]) -> None:
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(store, "_write_batch", blocked_write)
    record_task = asyncio.create_task(
        store.record_audit(
            task_id="task_ack_stop",
            run_id="run_ack_stop",
            source_event_id="spool_ack_stop",
            message="writer will be stopped",
        )
    )
    await asyncio.wait_for(entered.wait(), timeout=2)

    await store.stop()
    with pytest.raises(asyncio.CancelledError):
        await record_task
    assert store.forced_stops == 1
