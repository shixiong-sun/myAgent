"""批次 3：事件持久化 / 断线补投 / 清理。

三个必须钉死的点：
    1. 没有 SSE 订阅者时事件也要落库（以前是直接 return，用户没开页面就全丢）；
    2. replay 的 after_id 语义（after>0 取其后，after=0 取最近 N 条）；
    3. 清理只删事件行，审计行（kind=agent_run）留着。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agent.core.utils import utcnow
from agent.db.models import Base, ExecutionLog
from agent.services.event_store import EventStore
from agent.services.monitor import task_event_bus

pytestmark = pytest.mark.anyio


@pytest.fixture
async def store(tmp_path: Any) -> AsyncIterator[EventStore]:
    """独立库 + 独立 EventStore（不碰全局单例）。"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'events.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
        engine, expire_on_commit=False
    )
    instance = EventStore(session_factory=factory)
    await instance.start()
    try:
        yield instance
    finally:
        await instance.stop()
        await engine.dispose()


async def _wait_rows(
    store: EventStore, expected: int, timeout: float = 5.0
) -> list[dict[str, Any]]:
    """轮询等 writer 落库（异步批量，不能假设立刻可见）。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    rows: list[dict[str, Any]] = []
    while loop.time() < deadline:
        rows = await store.replay(task_id=None, after_id=0, limit=100)
        if len(rows) >= expected:
            return rows
        await asyncio.sleep(0.02)
    return rows


async def test_publish_persists_without_subscribers(
    store: EventStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """没有订阅者也要落库：这是「用户没打开进度页」的场景。"""
    # publish 内部是局部 import，patch 模块属性即可生效
    monkeypatch.setattr("agent.services.event_store.event_store", store)

    assert task_event_bus.subscriber_count("task_evt") == 0
    task_event_bus.publish(
        "task_evt", "subtask_started", "子任务开始", subtask_id="sub_1", agent_id="claude_code"
    )
    rows = await _wait_rows(store, 1)

    assert len(rows) == 1
    row = rows[0]
    assert row["task_id"] == "task_evt"
    assert row["kind"] == "subtask_started"
    assert row["subtask_id"] == "sub_1"
    assert row["agent_id"] == "claude_code"
    assert row["message"] == "子任务开始"


async def test_replay_after_id_and_tail(store: EventStore) -> None:
    """after>0 只补其后的事件；after=0 返回最近的尾部（顺序仍是时间正序）。"""
    for idx in range(5):
        store.record(
            task_id="task_tail", kind="run_log", message=f"第 {idx} 行"
        )
    rows = await _wait_rows(store, 5)
    assert [row["message"] for row in rows] == [f"第 {idx} 行" for idx in range(5)]

    first_id = rows[1]["id"]
    after = await store.replay(task_id="task_tail", after_id=int(first_id))
    assert [row["message"] for row in after] == ["第 2 行", "第 3 行", "第 4 行"]

    tail = await store.replay(task_id="task_tail", after_id=0, limit=2)
    assert [row["message"] for row in tail] == ["第 3 行", "第 4 行"]


async def test_replay_is_scoped_to_task(store: EventStore) -> None:
    """任务级回放不会串到别的任务。"""
    store.record(task_id="task_a", kind="run_log", message="A")
    store.record(task_id="task_b", kind="run_log", message="B")
    await _wait_rows(store, 2)

    assert [row["message"] for row in await store.replay(task_id="task_a")] == ["A"]
    # 全局回放看得到两条
    assert len(await store.replay(task_id=None, limit=10)) == 2


async def test_purge_keeps_audit_rows(store: EventStore) -> None:
    """清理只删过期事件；agent_run 审计行保留。"""
    old = utcnow() - timedelta(days=30)
    store.record(task_id="task_old", kind="run_log", message="很久以前", at=old)
    store.record(task_id="task_old", kind="agent_run", message="审计", at=old)
    store.record(task_id="task_new", kind="run_log", message="刚刚")
    await _wait_rows(store, 3)

    removed = await store.purge(days=7)

    assert removed == 1
    # replay 只回放进度事件（agent_run 是审计，走 /logs 查）
    remaining = await store.replay(task_id=None, limit=10)
    assert [row["message"] for row in remaining] == ["刚刚"]

    # 审计行必须还在库里
    async with store._factory()() as session:  # noqa: SLF001 - 测试里直接看库
        audit = (
            await session.scalars(
                select(ExecutionLog).where(ExecutionLog.kind == "agent_run")
            )
        ).all()
    assert len(audit) == 1
    assert audit[0].message == "审计"


async def test_stop_flushes_pending_events(tmp_path: Any) -> None:
    """进程退出前把队列里的尾巴刷进库，不能丢。"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'flush.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
        engine, expire_on_commit=False
    )
    instance = EventStore(session_factory=factory)
    await instance.start()
    for idx in range(20):
        instance.record(task_id="task_flush", kind="run_log", message=f"m{idx}")
    await instance.stop()

    async with factory() as session:
        rows = (
            await session.scalars(
                select(ExecutionLog).where(ExecutionLog.task_id == "task_flush")
            )
        ).all()
    await engine.dispose()
    assert len(rows) == 20
