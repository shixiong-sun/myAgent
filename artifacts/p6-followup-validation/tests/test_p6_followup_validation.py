# ruff: noqa: D
"""P6 后续修复独立验证测试（仅验证，不修改生产代码）。

覆盖：
- 测试 A：并发收口数据一致性（并发屏障保证两个调用都读到 RUNNING 后再 CAS）；
- 测试 B：交付失败路径敏感输出/错误不进入 subtask.error / execution_logs / SSE / 应用日志；
- 测试 C：setup_logging("DEBUG") 后数据库驱动日志不输出 SQL 绑定参数，应用 DEBUG 仍可用。

本文件位于 artifacts/p6-followup-validation/tests/，不属于生产测试套件；
运行方式：PYTHONPATH=src .venv/bin/python -m pytest artifacts/p6-followup-validation/tests/test_p6_followup_validation.py -q
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agent.agents.base import AgentResult
from agent.db.models import Agent, AgentRun, Base, ExecutionLog, Subtask, Task
from agent.schemas.enums import (
    AgentRunStatus,
    AgentStatus,
    ApprovalDecision,
    SubtaskStatus,
)
from agent.schemas.task import SubtaskPlan
from agent.services.dispatcher import _active_runs, dispatcher
from agent.services.monitor import task_event_bus
from agent.services.task_service import TaskService

pytestmark = pytest.mark.anyio

DISK_OK = (
    "Filesystem      Size   Used  Avail Capacity  Mounted on\n"
    "/dev/disk3s1s1  234Gi  120Gi  54Gi    69%   /\n"
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[dict[str, Any]]:
    """独立 SQLite + 已播种 Agent，直接驱动 dispatcher._finalize_subtask。"""
    monkeypatch.setenv("ORCHESTRATOR_MODE", "agents")
    from agent.config.settings import get_settings

    get_settings.cache_clear()
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'p6v.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(
        "agent.services.dispatcher.get_session_factory", lambda: factory
    )
    monkeypatch.setattr(
        "agent.services.result_service.get_session_factory", lambda: factory
    )
    monkeypatch.setattr(
        "agent.services.monitor.get_session_factory", lambda: factory
    )
    async with factory() as session:
        session.add(
            Agent(
                id="agent_a",
                name="agent_a",
                adapter_type="cli",
                capabilities=[
                    "disk_usage",
                    "system_info",
                    "git_status",
                    "code_analysis",
                ],
                config={},
                enabled=True,
                status=AgentStatus.ONLINE.value,
                max_concurrency=100,
                timeout_seconds=60,
            )
        )
        await session.commit()
    task_event_bus.reset()
    _active_runs.clear()
    yield {"factory": factory, "tmp_path": tmp_path}
    task_event_bus.reset()
    _active_runs.clear()
    await engine.dispose()
    get_settings.cache_clear()


async def _make_running(
    factory: async_sessionmaker[AsyncSession], capability: str = "disk_usage"
) -> tuple[str, str, str]:
    """建一个 running 任务 + running 子任务 + 已开跑的 AgentRun。"""
    async with factory() as session:
        service = TaskService(session)
        conversation = await service.create_conversation("p6 验证")
        task = await service.create_task("查看磁盘使用率", conversation.id)
        await service.mark_planning(task)
        rows = await service.store_subtasks(
            task.id,
            [
                SubtaskPlan(
                    id="s1",
                    title="查看磁盘使用率",
                    description="查看磁盘使用率与剩余空间",
                    capability=capability,
                )
            ],
        )
        await service.record_approval(task, ApprovalDecision.APPROVE)
        await service.claim_for_dispatch(task)
        sid = rows[0].id
        await service.transition_subtask(sid, "ready")
        await service.transition_subtask(sid, "assigned")
        run = await service.start_run(sid, "agent_a", 1)
        assert run is not None
        return task.id, sid, run.id


async def _read_subtask(
    factory: async_sessionmaker[AsyncSession], sid: str
) -> Subtask:
    async with factory() as session:
        sub = await session.get(Subtask, sid, populate_existing=True)
        assert sub is not None
        return sub


async def _read_run(factory: async_sessionmaker[AsyncSession], run_id: str) -> AgentRun:
    async with factory() as session:
        run = await session.get(AgentRun, run_id, populate_existing=True)
        assert run is not None
        return run


async def _read_logs(
    factory: async_sessionmaker[AsyncSession], task_id: str
) -> list[ExecutionLog]:
    async with factory() as session:
        rows = await session.scalars(
            select(ExecutionLog).where(ExecutionLog.task_id == task_id)
        )
        return list(rows.all())


def _spy_events(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    original = task_event_bus.publish

    def _spy(
        task_id: str, kind: str, message: str = "", **kwargs: Any
    ) -> None:
        events.append(
            {"task_id": task_id, "kind": kind, "message": message, **kwargs}
        )
        original(task_id, kind, message, **kwargs)

    monkeypatch.setattr(task_event_bus, "publish", _spy)
    return events


# ---------------------------------------------------------------- 测试 A
async def test_a_concurrent_finalize_cas_consistency_with_barrier(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """并发屏障：两个调用都读到 RUNNING 后竞争 CAS，最终状态与结果来自同一赢家。"""
    factory = env["factory"]
    events = _spy_events(monkeypatch)
    original_get = TaskService.get_subtask
    original_transition = TaskService.transition_subtask

    valid = AgentResult(
        status=AgentRunStatus.COMPLETED,
        output=DISK_OK,
        exit_code=0,
        meta={"source": "valid"},
    )
    invalid = AgentResult(
        status=AgentRunStatus.COMPLETED,
        output="执行完成，但没有磁盘百分比",
        exit_code=0,
        meta={"source": "invalid"},
    )

    observed_winners: list[str] = []
    iterations = 12
    for i in range(iterations):
        task_id, sid, _ = await _make_running(factory)
        initial_gate = asyncio.Event()
        cas_gate = asyncio.Event()
        initial_waiting = 0
        cas_waiting = 0
        initial_statuses: list[str | None] = []
        wins: list[dict[str, Any]] = []
        first_read = contextvars.ContextVar(f"p6_first_read_{i}", default=False)

        # 用工厂函数绑定每轮的 gate/计数器，避免闭包晚绑定。
        def make_get(
            gate: asyncio.Event,
            statuses: list[str | None],
            flag: contextvars.ContextVar[bool],
        ) -> Any:
            async def _get(self: TaskService, subtask_id: str) -> Any:
                nonlocal initial_waiting
                sub = await original_get(self, subtask_id)
                if not flag.get():
                    flag.set(True)
                    statuses.append(sub.status if sub is not None else None)
                    initial_waiting += 1
                    if initial_waiting >= 2:
                        gate.set()
                    else:
                        await asyncio.wait_for(gate.wait(), 5)
                return sub

            return _get

        def make_transition(
            cas: asyncio.Event, gate: asyncio.Event
        ) -> Any:
            async def _transition(
                self: TaskService,
                subtask_id: str,
                target: Any,
                *,
                error: str | None = None,
                expected_status: Any = None,
                result_text: str | None = None,
            ) -> Any:
                nonlocal cas_waiting
                cas_waiting += 1
                if cas_waiting >= 2:
                    cas.set()
                else:
                    await asyncio.wait_for(cas.wait(), 5)
                result = await original_transition(
                    self,
                    subtask_id,
                    target,
                    error=error,
                    expected_status=expected_status,
                    result_text=result_text,
                )
                if result is not None:
                    wins.append(
                        {
                            "target": str(getattr(target, "value", target)),
                            "error": error,
                            "result_text": result_text,
                        }
                    )
                return result

            return _transition

        monkeypatch.setattr(
            TaskService, "get_subtask", make_get(initial_gate, initial_statuses, first_read)
        )
        monkeypatch.setattr(
            TaskService, "transition_subtask", make_transition(cas_gate, initial_gate)
        )

        if i % 2 == 0:
            coros = (
                dispatcher._finalize_subtask(factory, sid, valid),
                dispatcher._finalize_subtask(factory, sid, invalid),
            )
        else:
            coros = (
                dispatcher._finalize_subtask(factory, sid, invalid),
                dispatcher._finalize_subtask(factory, sid, valid),
            )
        await asyncio.gather(*coros)

        # 两个调用都在 CAS 前读到了 RUNNING
        assert initial_statuses == ["running", "running"]
        # 只有一个赢家拿下了条件迁移
        assert len(wins) == 1, wins
        sub = await _read_subtask(factory, sid)
        winner = wins[0]
        # 最终状态、结果、错误必须全部来自同一个赢家
        assert sub.status == winner["target"]
        assert sub.result == winner["result_text"]
        assert sub.error == winner["error"]

        task_events = [e for e in events if e["task_id"] == task_id]
        kinds = [e["kind"] for e in task_events]
        if sub.status == "completed":
            assert sub.result == DISK_OK
            assert not sub.error
            assert kinds.count("subtask_completed") == 1
            assert kinds.count("subtask_failed") == 0
            assert kinds.count("verification_failed") == 0
            observed_winners.append("completed")
        else:
            assert sub.status == "failed"
            assert sub.result == invalid.output
            assert sub.error is not None
            assert "结果验证失败（检查项 capability.disk.usage）" in sub.error
            assert kinds.count("subtask_completed") == 0
            assert kinds.count("subtask_failed") == 1
            assert kinds.count("verification_failed") == 1
            observed_winners.append("failed")

    # 两种结果都有机会成为赢家（如果调度总偏向同一顺序也允许一致，但记录观察）
    assert set(observed_winners) <= {"completed", "failed"}
    print("P6_CONCURRENT_WINNERS", {k: observed_winners.count(k) for k in set(observed_winners)})


async def test_a_late_success_cannot_overwrite_failed_finalization(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """失败结果已收口后，迟到的成功结果不能覆盖状态/结果。"""
    factory = env["factory"]
    events = _spy_events(monkeypatch)
    task_id, sid, _ = await _make_running(factory)
    invalid = AgentResult(
        status=AgentRunStatus.COMPLETED,
        output="执行完成，但没有磁盘百分比",
        exit_code=0,
    )
    valid = AgentResult(
        status=AgentRunStatus.COMPLETED, output=DISK_OK, exit_code=0
    )

    await dispatcher._finalize_subtask(factory, sid, invalid)
    await dispatcher._finalize_subtask(factory, sid, valid)

    sub = await _read_subtask(factory, sid)
    assert sub.status == "failed"
    assert sub.result == invalid.output
    assert sub.error is not None and "结果验证失败" in sub.error
    kinds = [e["kind"] for e in events if e["task_id"] == task_id]
    assert kinds.count("verification_failed") == 1
    assert kinds.count("subtask_failed") == 1
    assert kinds.count("subtask_completed") == 0


async def test_a_late_failure_cannot_overwrite_success_finalization(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """成功结果已收口后，迟到的失败结果不能覆盖状态/结果。"""
    factory = env["factory"]
    events = _spy_events(monkeypatch)
    task_id, sid, _ = await _make_running(factory)
    valid = AgentResult(
        status=AgentRunStatus.COMPLETED, output=DISK_OK, exit_code=0
    )
    invalid = AgentResult(
        status=AgentRunStatus.COMPLETED,
        output="执行完成，但没有磁盘百分比",
        exit_code=0,
    )

    await dispatcher._finalize_subtask(factory, sid, valid)
    await dispatcher._finalize_subtask(factory, sid, invalid)

    sub = await _read_subtask(factory, sid)
    assert sub.status == "completed"
    assert sub.result == DISK_OK
    assert not sub.error
    kinds = [e["kind"] for e in events if e["task_id"] == task_id]
    assert kinds.count("subtask_completed") == 1
    assert kinds.count("verification_failed") == 0
    assert kinds.count("subtask_failed") == 0


# ---------------------------------------------------------------- 测试 B
@pytest.fixture
def capture_debug_logs() -> Any:
    """调用 setup_logging("DEBUG") 并用独立 handler 捕获记录，退出时还原全局日志状态。"""
    import agent.core.logging as core_logging

    root = logging.getLogger()
    old_handlers = list(root.handlers)
    old_level = root.level
    old_configured = core_logging._CONFIGURED
    managed = [
        "aiosqlite",
        "sqlalchemy.engine",
        "sqlalchemy.engine.Engine",
        "httpx",
        "httpcore",
        "websockets",
    ]
    old_levels = {name: logging.getLogger(name).level for name in managed}
    records: list[str] = []

    class _ListHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record.getMessage())

    handler = _ListHandler()
    try:
        core_logging.setup_logging("DEBUG")
        root.addHandler(handler)
        yield records
    finally:
        root.removeHandler(handler)
        root.handlers[:] = old_handlers
        root.setLevel(old_level)
        for name, level in old_levels.items():
            logging.getLogger(name).setLevel(level)
        core_logging._CONFIGURED = old_configured


async def test_b_blocking_failure_never_leaks_secrets_into_error_logs_sse_or_app_logs(
    env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capture_debug_logs: list[str],
) -> None:
    """exit_code 非 0 触发 blocking：敏感 output/error 只进受控存储，不进 error/日志/SSE。"""
    factory = env["factory"]
    events = _spy_events(monkeypatch)
    output_secret = "P6_OUTPUT_SECRET_B1_a7f3"
    error_secret = "P6_ERROR_SECRET_B1_c9d4"
    task_id, sid, run_id = await _make_running(factory)

    result = AgentResult(
        status=AgentRunStatus.COMPLETED,
        output=f"磁盘输出里带有敏感标记 {output_secret}",
        error=f"Agent 错误里带有敏感标记 {error_secret}",
        exit_code=2,
        meta={"token": output_secret},
    )
    async with factory() as session:
        service = TaskService(session)
        await service.finish_run(run_id, result)

    await dispatcher._finalize_subtask(factory, sid, result)

    sub = await _read_subtask(factory, sid)
    run = await _read_run(factory, run_id)
    logs = await _read_logs(factory, task_id)
    task_events = [e for e in events if e["task_id"] == task_id]

    # 状态与错误：固定文案，不含两个敏感标记
    assert sub.status == "failed"
    assert sub.error is not None
    assert "交付验收失败：进程退出码 2（非 0）" in sub.error
    assert output_secret not in sub.error
    assert error_secret not in sub.error

    # 原始结果仍按设计保存在受控字段
    assert sub.result is not None and output_secret in sub.result
    assert run.output is not None and output_secret in run.output
    assert run.error is not None and error_secret in run.error
    assert run.status == AgentRunStatus.COMPLETED.value
    assert run.exit_code == 2

    # execution_logs 不含敏感标记
    assert logs
    assert any("交付验收失败" in (row.message or "") for row in logs)
    for row in logs:
        message = row.message or ""
        assert output_secret not in message
        assert error_secret not in message

    # SSE 事件消息不含敏感标记
    failed_events = [e for e in task_events if e["kind"] == "subtask_failed"]
    assert len(failed_events) == 1
    assert "交付验收失败" in failed_events[0]["message"]
    assert "进程退出码 2（非 0）" in failed_events[0]["message"]
    for event in task_events:
        assert output_secret not in event["message"]
        assert error_secret not in event["message"]

    # 应用日志（DEBUG 级别捕获）不含敏感标记
    assert any("交付验收失败" in msg for msg in capture_debug_logs)
    assert all(output_secret not in msg for msg in capture_debug_logs)
    assert all(error_secret not in msg for msg in capture_debug_logs)


async def test_b_verification_failure_never_leaks_secrets(
    env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    capture_debug_logs: list[str],
) -> None:
    """exit 0 但验证失败：同样不泄露 output/error 敏感标记。"""
    factory = env["factory"]
    events = _spy_events(monkeypatch)
    output_secret = "P6_OUTPUT_SECRET_B2_e2a5"
    error_secret = "P6_ERROR_SECRET_B2_f4b6"
    task_id, sid, run_id = await _make_running(factory)

    result = AgentResult(
        status=AgentRunStatus.COMPLETED,
        output=f"执行完成但无百分比 {output_secret}",
        error=f"Agent 警告 {error_secret}",
        exit_code=0,
        meta={"api_key": error_secret},
    )
    async with factory() as session:
        await TaskService(session).finish_run(run_id, result)

    await dispatcher._finalize_subtask(factory, sid, result)

    sub = await _read_subtask(factory, sid)
    run = await _read_run(factory, run_id)
    logs = await _read_logs(factory, task_id)
    task_events = [e for e in events if e["task_id"] == task_id]

    assert sub.status == "failed"
    assert sub.error is not None
    assert "结果验证失败（检查项 capability.disk.usage）" in sub.error
    assert output_secret not in sub.error and error_secret not in sub.error
    assert sub.result is not None and output_secret in sub.result
    assert run.output is not None and output_secret in run.output
    assert run.error is not None and error_secret in run.error
    assert run.exit_code == 0
    assert run.status == AgentRunStatus.COMPLETED.value
    for row in logs:
        message = row.message or ""
        assert output_secret not in message and error_secret not in message
    kinds = [e["kind"] for e in task_events]
    assert kinds.count("verification_failed") == 1
    for event in task_events:
        assert output_secret not in event["message"]
        assert error_secret not in event["message"]
    assert any("结果验证失败" in msg for msg in capture_debug_logs)
    assert all(output_secret not in msg for msg in capture_debug_logs)
    assert all(error_secret not in msg for msg in capture_debug_logs)


# ---------------------------------------------------------------- 测试 C
async def test_c_debug_logging_suppresses_db_parameters_but_keeps_app_debug(
    env: dict[str, Any], capture_debug_logs: list[str]
) -> None:
    """setup_logging("DEBUG") 后数据库驱动日志受限；真实查询不泄露参数；应用 DEBUG 正常。"""
    secret = "P6_SQL_PARAM_SECRET_C3_8f7d"
    assert logging.getLogger("aiosqlite").getEffectiveLevel() >= logging.WARNING
    assert logging.getLogger("sqlalchemy.engine").getEffectiveLevel() >= logging.WARNING
    assert (
        logging.getLogger("sqlalchemy.engine.Engine").getEffectiveLevel()
        >= logging.WARNING
    )
    assert logging.getLogger().level == logging.DEBUG

    db_path = env["tmp_path"] / "p6_log_probe.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    try:
        async with engine.begin() as conn:
            await conn.exec_driver_sql("CREATE TABLE p6_log_probe (val TEXT)")
            await conn.exec_driver_sql(
                "INSERT INTO p6_log_probe (val) VALUES (?)", (secret,)
            )
            row = (
                await conn.exec_driver_sql(
                    "SELECT val FROM p6_log_probe WHERE val = ?", (secret,)
                )
            ).first()
        assert row is not None and row[0] == secret
        # 直接通过 aiosqlite 驱动执行一次真实参数化查询，确保驱动层也被覆盖
        import aiosqlite

        async with aiosqlite.connect(str(db_path)) as connection:
            cursor = await connection.execute(
                "SELECT val FROM p6_log_probe WHERE val = ?", (secret,)
            )
            fetched = await cursor.fetchone()
            await cursor.close()
        assert fetched is not None and fetched[0] == secret
    finally:
        await engine.dispose()

    # 普通应用 DEBUG 日志仍然输出
    app_logger = logging.getLogger("p6.validation.app")
    app_logger.debug("APP_DEBUG_VISIBLE_SENTINEL %s", "business-debug-ok")

    joined = "\n".join(capture_debug_logs)
    assert "APP_DEBUG_VISIBLE_SENTINEL" in joined
    assert "business-debug-ok" in joined
    # 无 SQL 绑定参数 / 敏感标记 / 查询文本泄露
    assert secret not in joined
    assert "p6_log_probe" not in joined
    assert "SELECT val" not in joined
    assert "INSERT INTO p6_log_probe" not in joined
