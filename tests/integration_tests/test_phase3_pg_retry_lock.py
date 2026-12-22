"""F9 真实 PostgreSQL 并发证据：两个独立 Session 的行锁与决策所有权。

运行方式（需要本机/可连的 PostgreSQL）：

    XIAOXIAO_PG_URL=postgresql+asyncpg://user@127.0.0.1:55432/myagent_p3 \\
      UV_FROZEN=1 .venv/bin/python -m pytest tests/integration_tests/test_phase3_pg_retry_lock.py -q

未设置 `XIAOXIAO_PG_URL` 时整文件 skip，并在验收报告中记为 NOT RUN（SQLite 结果不替代本文件）。
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agent.core.utils import utcnow
from agent.db.models import (
    Agent,
    AgentRetryIntent,
    AgentRun,
    Base,
    Conversation,
    Subtask,
    Task,
    User,
)
from agent.schemas.enums import AgentStatus, SubtaskStatus, TaskStatus
from agent.services.retry_intents import RetryIntentService

pytestmark = pytest.mark.anyio

PG_URL = os.environ.get("XIAOXIAO_PG_URL", "").strip()

if not PG_URL:
    pytest.skip(
        "未配置 XIAOXIAO_PG_URL：PostgreSQL 行锁/并发验证 NOT RUN（SQLite 不替代）",
        allow_module_level=True,
    )


@pytest.fixture
async def pg_factory() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """每次用例一份干净 schema（drop_all + create_all）。"""
    engine = create_async_engine(PG_URL, pool_size=5, max_overflow=5)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield session_factory
    finally:
        await engine.dispose()


@pytest.fixture
async def pg_server_ready(pg_factory: async_sessionmaker[AsyncSession]) -> None:
    """确认连接的是真的 PostgreSQL（拒绝把 SQLite URL 混进来）。"""
    async with pg_factory() as session:
        version = await session.scalar(text("SELECT version()"))
    assert isinstance(version, str) and "PostgreSQL" in version, version


async def _seed(
    factory: async_sessionmaker[AsyncSession],
    *,
    attempts: int = 1,
) -> dict[str, Any]:
    task_id = "task_pg"
    subtask_id = "sub_pg"
    async with factory() as session:
        # PostgreSQL 强制外键：users → conversations → tasks → subtasks → agent_runs
        session.add(User(id="owner", name="owner"))
        await session.flush()
        session.add(Conversation(id="conv_pg", user_id="owner", title="pg"))
        session.add(
            Agent(
                id="agent_a",
                name="agent_a",
                adapter_type="cli",
                capabilities=["code_analysis"],
                config={},
                enabled=True,
                status=AgentStatus.ONLINE.value,
                max_concurrency=2,
                timeout_seconds=60,
            )
        )
        await session.flush()
        session.add(
            Task(
                id=task_id,
                conversation_id="conv_pg",
                user_id="owner",
                user_input="检查项目并给出结论",
                title="pg",
                orchestrator_mode="agents",
                status=TaskStatus.RUNNING.value,
            )
        )
        # PostgreSQL 强制外键：先落父行再落子行（SQLite 测试默认不开 FK，掩盖了顺序）
        await session.flush()
        session.add(
            Subtask(
                id=subtask_id,
                task_id=task_id,
                seq=1,
                title="子任务",
                capability="code_analysis",
                status=SubtaskStatus.RUNNING.value,
                assigned_agent_id="agent_a",
                started_at=utcnow(),
            )
        )
        await session.flush()
        run_ids: list[str] = []
        for attempt in range(1, attempts + 1):
            run_id = f"run_pg_{attempt}"
            run_ids.append(run_id)
            session.add(
                AgentRun(
                    id=run_id,
                    task_id=task_id,
                    subtask_id=subtask_id,
                    agent_id="agent_a",
                    attempt=attempt,
                    status="running",
                    meta={},
                    idempotency_key=f"{subtask_id}:{attempt}",
                )
            )
        await session.commit()
    return {
        "task_id": task_id,
        "subtask_id": subtask_id,
        "run_ids": run_ids,
        "source_run_id": run_ids[-1],
    }


def _kwargs(info: dict[str, Any], *, max_retries: int = 2) -> dict[str, Any]:
    return {
        "task_id": info["task_id"],
        "subtask_id": info["subtask_id"],
        "source_run_id": info["source_run_id"],
        "previous_agent_id": "agent_a",
        "attempt": 2,
        "reason": "超时",
        "switchable": True,
        "backoff_seconds": 0.0,
        "max_retries": max_retries,
    }


async def test_pg_subtask_row_lock_really_blocks_second_session(
    pg_factory: async_sessionmaker[AsyncSession], pg_server_ready: None
) -> None:
    """Session A 持 SELECT ... FOR UPDATE 时，Session B 的 decide 必须真的被阻塞。"""
    info = await _seed(pg_factory)

    lock_session = pg_factory()
    async with lock_session as session_a:
        await session_a.execute(
            text("SET statement_timeout = '5s'"),
        )
        row = await session_a.scalar(
            select(Subtask).where(Subtask.id == info["subtask_id"]).with_for_update()
        )
        assert row is not None

        decide_task = asyncio.create_task(
            RetryIntentService(pg_factory).decide(result_id="rid_pg_blocked", **_kwargs(info))
        )
        await asyncio.sleep(0.5)
        blocked = not decide_task.done()
        await session_a.rollback()

    assert blocked, "PG 行锁没有生效：decide 未被阻塞"
    intent_id, note = await asyncio.wait_for(decide_task, timeout=10)
    assert intent_id is not None and note == "created"


async def test_pg_two_sessions_concurrent_decide_single_active_intent(
    pg_factory: async_sessionmaker[AsyncSession], pg_server_ready: None
) -> None:
    """两个独立 Session 并发 decide（不同 result_id）：只能有一条活动意图、只扣一次预算。"""
    info = await _seed(pg_factory, attempts=2)

    first = RetryIntentService(pg_factory).decide(result_id="rid_pg_x", **_kwargs(info))
    second = RetryIntentService(pg_factory).decide(result_id="rid_pg_y", **_kwargs(info))
    first_result, second_result = await asyncio.gather(first, second)

    created = [item for item in (first_result, second_result) if item[1] == "created"]
    refused = [item for item in (first_result, second_result) if item[0] is None]
    assert len(created) == 1, (first_result, second_result)
    assert len(refused) == 1, (first_result, second_result)
    assert "子任务已有其他活动重试意图" in refused[0][1]

    async with pg_factory() as session:
        intents = list(
            (
                await session.scalars(
                    select(AgentRetryIntent).order_by(AgentRetryIntent.created_at)
                )
            ).all()
        )
        task = await session.get(Task, info["task_id"])
    active = [intent for intent in intents if intent.status in ("pending", "launched")]
    assert len(active) == 1
    assert task is not None and int(task.retry_count or 0) == 1


async def test_pg_three_concurrent_same_result_id_single_intent(
    pg_factory: async_sessionmaker[AsyncSession], pg_server_ready: None
) -> None:
    info = await _seed(pg_factory)
    results = await asyncio.gather(
        *[
            RetryIntentService(pg_factory).decide(result_id="rid_pg_same", **_kwargs(info))
            for _ in range(3)
        ]
    )
    ids = {intent_id for intent_id, _ in results if intent_id is not None}
    assert len(ids) == 1, results
    async with pg_factory() as session:
        intents = list((await session.scalars(select(AgentRetryIntent))).all())
        task = await session.get(Task, info["task_id"])
    assert len(intents) == 1
    assert task is not None and int(task.retry_count or 0) == 1
