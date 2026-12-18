"""任务监控测试：事件总线订阅/清理、看门狗超时收尾。

全部用进程内 TaskEventBus + 临时 SQLite，不需要真实 Agent 或网络。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from agent.db.models import Agent, AgentRun, Base
from agent.schemas.enums import AgentStatus, ApprovalDecision, SubtaskStatus
from agent.schemas.task import SubtaskPlan
from agent.services.monitor import TaskEventBus, task_event_bus, watchdog
from agent.services.task_service import TaskService

pytestmark = pytest.mark.anyio


async def test_event_bus_publish_subscribe_and_unsubscribe() -> None:
    """订阅后能收到结构化事件；退出订阅后不残留队列（不泄漏内存）。"""
    bus = TaskEventBus()
    # 没人订阅时发布不创建队列
    bus.publish("task_1", "run_log", "没有订阅者")
    assert bus.subscriber_count("task_1") == 0

    stream = bus.subscribe("task_1")
    assert bus.subscriber_count("task_1") == 1
    bus.publish(
        "task_1",
        "subtask_started",
        "子任务开始",
        subtask_id="sub_1",
        agent_id="agent_a",
    )
    event = await asyncio_wait(anext(stream))
    assert event["task_id"] == "task_1"
    assert event["subtask_id"] == "sub_1"
    assert event["agent_id"] == "agent_a"
    assert event["kind"] == "subtask_started"
    assert event["message"] == "子任务开始"
    assert event["at"]

    await stream.aclose()
    assert bus.subscriber_count("task_1") == 0


async def test_close_task_ends_stream_and_rejects_late_subscribers() -> None:
    """close_task 唤醒现有订阅者；之后再订阅立即结束（不会永远挂着）。"""
    bus = TaskEventBus()
    stream = bus.subscribe("task_2")
    bus.close_task("task_2")
    assert bus.is_closed("task_2")
    with pytest.raises(StopAsyncIteration):
        await anext(stream)
    assert bus.subscriber_count("task_2") == 0

    late = bus.subscribe("task_2")
    with pytest.raises(StopAsyncIteration):
        await anext(late)


async def asyncio_wait(awaitable: Any) -> Any:
    """给 anext 套一层超时，避免事件总线坏掉时测试永久挂起。"""
    import asyncio

    return await asyncio.wait_for(awaitable, timeout=1)


@pytest.fixture
async def watchdog_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[dict[str, Any]]:
    """独立 SQLite + 一个已经 running 的子任务/运行记录。"""
    monkeypatch.setenv("ORCHESTRATOR_MODE", "agents")

    from agent.config.settings import get_settings

    get_settings.cache_clear()

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'watchdog.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(
        "agent.services.monitor.get_session_factory", lambda: factory
    )
    task_event_bus.reset()

    async with factory() as session:
        session.add(
            Agent(
                id="agent_a",
                name="agent_a",
                adapter_type="cli",
                capabilities=["code_analysis"],
                config={},
                enabled=True,
                status=AgentStatus.ONLINE.value,
                max_concurrency=1,
                timeout_seconds=1,
            )
        )
        service = TaskService(session)
        conversation = await service.create_conversation("看门狗测试")
        task = await service.create_task("监控超时", conversation.id)
        await service.mark_planning(task)
        rows = await service.store_subtasks(
            task.id,
            [
                SubtaskPlan(
                    id="s1",
                    title="慢任务",
                    description="故意跑很久",
                    capability="code_analysis",
                )
            ],
        )
        subtask_id = rows[0].id
        await service.record_approval(
            task, ApprovalDecision.APPROVE, plan_hash=task.plan_hash
        )
        await service.claim_for_dispatch(task)
        await service.transition_subtask(subtask_id, SubtaskStatus.READY)
        await service.transition_subtask(subtask_id, SubtaskStatus.ASSIGNED)
        run = await service.start_run(subtask_id, "agent_a", 1)
        assert run is not None

    yield {
        "factory": factory,
        "task_id": task.id,
        "subtask_id": subtask_id,
        "run_id": run.id,
    }

    task_event_bus.reset()
    await engine.dispose()
    get_settings.cache_clear()


async def test_watchdog_marks_subtask_timeout(
    watchdog_env: dict[str, Any],
) -> None:
    """超过阈值：取消对应运行、run 落 timeout、子任务落 timeout 并广播事件。"""
    cancelled: list[str] = []

    async def _cancel(run_id: str) -> None:
        cancelled.append(run_id)

    stream = task_event_bus.subscribe(watchdog_env["task_id"])
    await asyncio_timeout(
        watchdog(
            watchdog_env["task_id"],
            0.05,
            subtask_id=watchdog_env["subtask_id"],
            cancel=_cancel,
        )
    )
    event = await asyncio_timeout(anext(stream))
    await stream.aclose()

    assert event["kind"] == "subtask_failed"
    assert "超时" in event["message"]
    assert cancelled == [watchdog_env["run_id"]]

    async with watchdog_env["factory"]() as session:
        service = TaskService(session)
        subtask = await service.get_subtask(watchdog_env["subtask_id"])
        run = await session.get(AgentRun, watchdog_env["run_id"])
    assert subtask is not None and subtask.status == SubtaskStatus.TIMEOUT.value
    assert run is not None and run.status == "timeout"


async def asyncio_timeout(awaitable: Any, seconds: float = 3) -> Any:
    """测试用超时包装。"""
    import asyncio

    return await asyncio.wait_for(awaitable, timeout=seconds)


async def test_watchdog_exits_when_subtask_already_finished(
    watchdog_env: dict[str, Any],
) -> None:
    """子任务已结束（完成/取消）时看门狗立即退出，不误改状态。"""
    async with watchdog_env["factory"]() as session:
        service = TaskService(session)
        await service.transition_subtask(
            watchdog_env["subtask_id"], SubtaskStatus.COMPLETED
        )

    await asyncio_timeout(
        watchdog(
            watchdog_env["task_id"],
            0.05,
            subtask_id=watchdog_env["subtask_id"],
        ),
        seconds=1,
    )

    async with watchdog_env["factory"]() as session:
        subtask = await TaskService(session).get_subtask(
            watchdog_env["subtask_id"]
        )
    assert subtask is not None and subtask.status == SubtaskStatus.COMPLETED.value


async def test_watchdog_task_wide_mode_returns_when_none_running(
    watchdog_env: dict[str, Any],
) -> None:
    """任务级模式：没有 running 子任务时正常退出（不空转）。"""
    async with watchdog_env["factory"]() as session:
        service = TaskService(session)
        await service.transition_subtask(
            watchdog_env["subtask_id"], SubtaskStatus.CANCELLED
        )

    await asyncio_timeout(watchdog(watchdog_env["task_id"], 0.05), seconds=1)
    async with watchdog_env["factory"]() as session:
        rows = (
            await session.scalars(select(AgentRun))
        ).all()
    assert [row.status for row in rows] == ["running"]
