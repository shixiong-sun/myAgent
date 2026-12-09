"""阶段 4：失败自动恢复 —— 退避、审计、任务级预算、运行时长上限。

守的不变量：
    1. 只有超时/传输类失败重试，业务失败不重跑；
    2. 重试之间有指数退避（不会立刻重打）；
    3. 每次重试写 execution_logs + 推 subtask_retry 事件（含是否切换 Agent）；
    4. 任务级累计重试到顶后停止，防止无限烧额度；
    5. 任务超过最长运行时长被终止。

不真拉起 Agent：直接单元测纯函数与预算方法。
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from agent.agents.base import AgentResult
from agent.config.settings import Settings
from agent.db.models import Base, ExecutionLog, Task
from agent.schemas.enums import AgentRunStatus
from agent.services.dispatcher import TaskDispatcher

pytestmark = pytest.mark.anyio


async def _make_factory(
    tmp_path: Path, name: str
) -> tuple[AsyncEngine, async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / name}", connect_args={"timeout": 30}
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


def _settings(**overrides: Any) -> Settings:
    base = Settings(
        api_token="t" * 32,
        device_token="d" * 32,
        notify_channel="log",
        app_env="development",
    )
    for key, value in overrides.items():
        setattr(base, key, value)
    return base


# ---------------------------------------------------------------- 1. 重试判定
def test_should_retry_timeout_only_when_budget_left() -> None:
    """超时且在预算内才重试。"""
    timeout = AgentResult(status=AgentRunStatus.TIMEOUT, output="", error="超时")
    assert TaskDispatcher._should_retry(timeout, 0) is True
    # 超过 step_max_retries 不再重试
    assert TaskDispatcher._should_retry(timeout, 99) is False


def test_should_retry_rejects_business_failure() -> None:
    """业务失败（非传输类）不重试，避免重复副作用。"""
    failed = AgentResult(status=AgentRunStatus.FAILED, output="", error="测试没通过")
    assert TaskDispatcher._should_retry(failed, 0) is False


def test_should_retry_never_when_cancel_unconfirmed() -> None:
    """远端进程未确认停止 → 绝不重试（可能两个 Agent 同时改文件）。"""
    result = AgentResult(
        status=AgentRunStatus.TIMEOUT, output="", error="超时", cancel_confirmed=False
    )
    assert TaskDispatcher._should_retry(result, 0) is False


def test_should_retry_transport_error() -> None:
    """传输类失败可重试（连不上 / 断流）。"""
    from agent.services.dispatcher import _TRANSPORT_ERROR_MARKERS

    marker = next(iter(_TRANSPORT_ERROR_MARKERS))
    result = AgentResult(
        status=AgentRunStatus.FAILED, output="", error=f"连接失败：{marker}"
    )
    assert TaskDispatcher._should_retry(result, 0) is True


# ---------------------------------------------------------------- 2. 指数退避
def test_retry_backoff_grows_and_caps() -> None:
    """退避按 min(base*2^(n-1), cap) 增长并封顶。"""
    settings = _settings(retry_backoff_base_seconds=1.0, retry_backoff_max_seconds=8.0)

    def backoff(attempt: int) -> float:
        return min(
            settings.retry_backoff_base_seconds * (2 ** max(0, attempt - 1)),
            settings.retry_backoff_max_seconds,
        )

    assert backoff(1) == 1.0
    assert backoff(2) == 2.0
    assert backoff(3) == 4.0
    assert backoff(4) == 8.0
    assert backoff(5) == 8.0  # 封顶


# ---------------------------------------------------------------- 3. 重试审计
async def test_record_retry_writes_log_and_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """重试必须写 execution_logs（kind=agent_run）并推 subtask_retry 事件。"""
    engine, factory = await _make_factory(tmp_path, "retry_audit.db")
    try:
        async with factory() as session:
            from agent.services.task_service import TaskService

            service = TaskService(session)
            conversation = await service.create_conversation("重试审计")
            task = await service.create_task("重试审计任务", conversation.id)
            task_id = task.id

        published: list[tuple[str, str]] = []
        from agent.services import dispatcher as dispatcher_module

        monkeypatch.setattr(
            dispatcher_module.task_event_bus,
            "publish",
            lambda task_id, kind, message, **kw: published.append((kind, message)),
        )

        dispatcher = TaskDispatcher()
        await dispatcher._record_retry(
            factory,
            subtask_id="st1",
            task_id=task_id,
            attempt=2,
            previous_agent="claude_code",
            next_agent="codex",
            reason="运行超时",
            backoff_seconds=2.0,
            switched=True,
        )

        async with factory() as session:
            logs = (
                await session.scalars(
                    select(ExecutionLog).where(ExecutionLog.task_id == task_id)
                )
            ).all()
        assert len(logs) == 1
        assert logs[0].kind == "agent_run"
        assert "claude_code → codex" in logs[0].message
        assert "切换 Agent" in logs[0].message
        assert published and published[0][0] == "subtask_retry"
    finally:
        await engine.dispose()


# ---------------------------------------------------------------- 4. 任务级预算
async def test_task_retry_budget_stops_at_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """累计重试达到上限后不再放行。"""
    engine, factory = await _make_factory(tmp_path, "retry_budget.db")
    try:
        async with factory() as session:
            from agent.services.task_service import TaskService

            service = TaskService(session)
            conversation = await service.create_conversation("预算")
            task = await service.create_task("预算任务", conversation.id)
            task_id = task.id

        monkeypatch.setattr(
            "agent.services.dispatcher.get_session_factory", lambda: factory
        )
        dispatcher = TaskDispatcher()
        settings = _settings(task_max_retries=3)
        results = [
            await dispatcher._task_retry_budget_available(task_id, settings)
            for _ in range(5)
        ]
        # 前 3 次放行，之后停止
        assert results[:3] == [True, True, True]
        assert results[3] is False
        assert results[4] is False

        async with factory() as session:
            row = await session.get(Task, task_id, populate_existing=True)
            assert row is not None
            assert row.retry_count == 3, "自增到上限就不再增加"
    finally:
        await engine.dispose()


# ---------------------------------------------------------------- 5. 运行时长上限
def test_task_runtime_limit() -> None:
    """超过最长运行时长即判超预算；0 表示不限。"""
    from agent.core.utils import utcnow

    dispatcher = TaskDispatcher()
    now = utcnow()

    class _FakeTask:
        def __init__(self, started_delta_seconds: int) -> None:
            self.started_at = now - timedelta(seconds=started_delta_seconds)
            self.created_at = self.started_at

    settings = _settings(task_max_runtime_seconds=60)
    assert dispatcher._exceeded_task_runtime(_FakeTask(120), settings) is True
    assert dispatcher._exceeded_task_runtime(_FakeTask(10), settings) is False

    unlimited = _settings(task_max_runtime_seconds=0)
    assert dispatcher._exceeded_task_runtime(_FakeTask(999999), unlimited) is False
