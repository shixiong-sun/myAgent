"""批次 3：事件持久化 / 断线补投 / 清理。

必须钉死的点（每一条都对应过一次真实缺陷）：
    1. 没有 SSE 订阅者时事件也要落库（以前是直接 return，用户没开页面就全丢）；
    2. replay 的 after_id 语义（after>0 取其后，after=0 取最近 N 条）；
    3. 清理只删事件行，AgentRun 摘要与原始日志审计行留着；
    4. **分页**：离线期间攒满一页以上的事件必须能补齐，不能被单页上限截断；
    5. **写失败**：批量写库失败要重试，重试后仍失败要计入 write_failed 而不是静默消失；
    6. **关闭**：writer 正在写的那一批也必须刷进库（以前 cancel 直接丢）；
    7. **全局流白名单**：run_log / log 是排障日志，不许混进手机推送。

第 4~7 条对应外部审查指出的 P1/P2。这些边界以前测不出来，是因为
`batch_size / queue_max / replay_page_size` 写死成模块常量，测试够不着。现在全部可注入。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agent.core.utils import utcnow
from agent.db.models import Base, ExecutionLog
from agent.services.event_store import EventStore
from agent.services.monitor import task_event_bus

pytestmark = pytest.mark.anyio


@asynccontextmanager
async def _open_store(
    tmp_path: Path, name: str = "events.db", **options: Any
) -> AsyncIterator[EventStore]:
    """独立库 + 独立 EventStore（容量参数可传，把边界变小到测试够得着）。"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / name}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
        engine, expire_on_commit=False
    )
    instance = EventStore(session_factory=factory, **options)
    await instance.start()
    try:
        yield instance
    finally:
        await instance.stop()
        await engine.dispose()


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[EventStore]:
    """独立库 + 独立 EventStore（不碰全局单例）。"""
    async with _open_store(tmp_path) as instance:
        yield instance


async def _wait_until(predicate: Callable[[], bool], timeout: float = 5.0) -> bool:
    """轮询等某个条件成立（异步批量写入，不能假设立刻可见）。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return bool(predicate())


async def _wait_rows(
    store: EventStore, expected: int, timeout: float = 5.0
) -> list[dict[str, Any]]:
    """轮询等 writer 落库，再读回来。"""
    await _wait_until(
        lambda: store.stats()["written"] + store.stats()["write_failed"] >= expected,
        timeout,
    )
    return await store.replay(task_id=None, after_id=0, limit=100)


async def _count_rows(path: Path, task_id: str) -> int:
    """直接查库数行数（stop 之后不再有 writer，不能再走 replay 轮询）。"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
        engine, expire_on_commit=False
    )
    async with factory() as session:
        rows = (
            await session.scalars(
                select(ExecutionLog).where(ExecutionLog.task_id == task_id)
            )
        ).all()
    await engine.dispose()
    return len(rows)


def test_progress_overflow_never_evicts_existing_agent_audit_log() -> None:
    """进度事件队列溢出时，已有的 Agent 审计日志不能被丢掉。"""
    store = EventStore(queue_max=1)
    store._queue = asyncio.Queue(maxsize=1)
    store._queue.put_nowait(
        {
            "task_id": "task_audit",
            "kind": "agent_log",
            "message": "stderr: important evidence",
        }
    )

    store.record(task_id="task_audit", kind="task_status", message="new progress")

    queued = store._queue.get_nowait()
    assert queued["kind"] == "agent_log"
    assert queued["message"] == "stderr: important evidence"
    assert store.dropped == 1


async def test_agent_audit_logs_backpressure_instead_of_dropping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """队列满时 Agent 原始日志等待写入，不走进度事件的丢旧策略。"""
    async with _open_store(
        tmp_path, "audit-backpressure.db", queue_max=1, batch_size=1
    ) as store:
        original_write = store._write_batch
        first_write_started = asyncio.Event()
        release_first_write = asyncio.Event()
        calls = 0

        async def blocked_write(events: list[dict[str, Any]]) -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                first_write_started.set()
                await release_first_write.wait()
            await original_write(events)

        monkeypatch.setattr(store, "_write_batch", blocked_write)
        store.record(task_id="task_audit", kind="task_status", message="进度 1")
        await asyncio.wait_for(first_write_started.wait(), timeout=2)
        store.record(task_id="task_audit", kind="task_status", message="进度 2")

        audit_task = asyncio.create_task(
            store.record_audit(
                task_id="task_audit",
                run_id="run_audit_1",
                subtask_id="sub_audit_1",
                agent_id="claude_code",
                source_event_id="spooled-log-1",
                message="stderr: permission denied",
            )
        )
        await asyncio.sleep(0.05)
        assert not audit_task.done(), "队列满时原始日志应等待，不能被丢弃"
        release_first_write.set()
        await asyncio.wait_for(audit_task, timeout=2)
        assert await _wait_until(lambda: store.stats()["written"] >= 3)

        async with store._factory()() as session:
            row = await session.scalar(
                select(ExecutionLog).where(
                    ExecutionLog.run_id == "run_audit_1"
                )
            )
        assert row is not None
        assert row.kind == "agent_log"
        assert row.task_id == "task_audit"
        assert row.subtask_id == "sub_audit_1"
        assert row.agent_id == "claude_code"
        assert row.source_event_id == "spooled-log-1"
        assert row.message == "stderr: permission denied"
        assert store.stats()["dropped"] == 0


async def test_publish_persists_without_subscribers(
    store: EventStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """没有订阅者也要落库：这是「用户没打开进度页」的场景。"""
    # publish 内部是局部 import，patch 模块属性即可生效
    monkeypatch.setattr("agent.services.event_store.event_store", store)

    assert task_event_bus.subscriber_count("task_evt") == 0
    task_event_bus.publish(
        "task_evt",
        "subtask_started",
        "子任务开始",
        subtask_id="sub_1",
        agent_id="claude_code",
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
        store.record(task_id="task_tail", kind="run_log", message=f"第 {idx} 行")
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


async def test_global_replay_excludes_run_log(store: EventStore) -> None:
    """全局流只回放进度事件：run_log 属于排障日志，不该推给手机。

    这条以前是反着断言的（「全局回放看得到两条 run_log」），等于把缺陷写成了规格。
    """
    store.record(task_id="task_g", kind="run_log", message="Agent 第 3 行输出")
    store.record(task_id="task_g", kind="log", message="普通执行日志")
    store.record(task_id="task_g", kind="subtask_completed", message="子任务完成")
    store.record(
        task_id="task_g", kind="task_status", message="任务状态：running → succeeded"
    )
    await _wait_rows(store, 4)

    global_rows = await store.replay(task_id=None, scope="global", limit=50)
    assert [row["kind"] for row in global_rows] == ["subtask_completed", "task_status"]

    # 任务级流（用户正看着某个任务详情）仍然要看到 Agent 输出
    task_rows = await store.replay(task_id="task_g", scope="task", limit=50)
    assert [row["kind"] for row in task_rows] == [
        "run_log",
        "log",
        "subtask_completed",
        "task_status",
    ]


async def test_iter_replay_pages_until_caught_up(tmp_path: Path) -> None:
    """离线期间攒的事件要跨页补齐：单页 2 条时 4 条事件必须一条不漏。"""
    async with _open_store(
        tmp_path, "paged.db", replay_page_size=2, batch_size=1
    ) as store:
        for idx in range(5):
            store.record(task_id="task_page", kind="subtask_started", message=f"e{idx}")
        rows = await _wait_rows(store, 5)
        assert len(rows) == 5
        cursor = int(rows[0]["id"])

        streamed = [
            item
            async for item in store.iter_replay(task_id="task_page", after_id=cursor)
        ]
        assert [item["message"] for item in streamed] == ["e1", "e2", "e3", "e4"]


async def test_iter_replay_truncates_with_notice(tmp_path: Path) -> None:
    """超过补投上限时补一条 replay_truncated，而不是静默截断。"""
    async with _open_store(
        tmp_path, "trunc.db", replay_page_size=2, max_replay_events=4, batch_size=1
    ) as store:
        for idx in range(10):
            store.record(task_id="task_tr", kind="subtask_started", message=f"e{idx}")
        rows = await _wait_rows(store, 10)
        cursor = int(rows[0]["id"])

        streamed = [
            item async for item in store.iter_replay(task_id="task_tr", after_id=cursor)
        ]
        assert streamed[-1]["kind"] == "replay_truncated"
        real = [item for item in streamed if item["kind"] != "replay_truncated"]
        assert len(real) == 4


async def test_no_false_truncation_at_exact_limit(tmp_path: Path) -> None:
    """补投条数正好等于上限、库里已没有下一条时，不能误报 replay_truncated。

    旧实现在「页正好满 + emitted 达到上限」时无条件发截断提示：
    4 条事件 / page=2 / max=4 / after_id>0 会回放完 4 条后再冒出一条
    replay_truncated，客户端会误以为还有没补完的历史。
    """
    async with _open_store(
        tmp_path, "exact.db", replay_page_size=2, max_replay_events=4, batch_size=1
    ) as store:
        # 第一条当锚点，把 after_id 抬到 >0；其后的待补事件恰好 4 条 = 上限
        store.record(task_id="task_exact", kind="subtask_started", message="anchor")
        for idx in range(4):
            store.record(
                task_id="task_exact", kind="subtask_started", message=f"e{idx}"
            )
        rows = await _wait_rows(store, 5)
        after = int(rows[0]["id"])
        assert after > 0

        streamed = [
            item
            async for item in store.iter_replay(task_id="task_exact", after_id=after)
        ]

        assert [item["message"] for item in streamed] == ["e0", "e1", "e2", "e3"]
        assert all(item["kind"] != "replay_truncated" for item in streamed)


async def test_flush_retries_then_succeeds(
    store: EventStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """批量写失败要重试：前两次抛异常、第三次成功，事件不能丢。"""
    original = store._write_batch  # noqa: SLF001 - 测试里包一层真实实现
    attempts = {"n": 0}

    async def flaky(events: list[dict[str, Any]]) -> None:
        attempts["n"] += 1
        if attempts["n"] <= 2:
            raise RuntimeError("database is locked")
        await original(events)

    monkeypatch.setattr(store, "_write_batch", flaky)
    store.record(task_id="task_retry", kind="subtask_started", message="重试后落库")

    assert await _wait_until(lambda: store.stats()["written"] == 1, timeout=8)
    assert attempts["n"] == 3
    assert store.stats()["write_failed"] == 0
    assert len(await store.replay(task_id="task_retry")) == 1


async def test_flush_gives_up_and_counts(
    store: EventStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """三次都失败：计入 write_failed，不抛异常、不带走调度器。"""
    attempts = {"n": 0}

    async def always_fail(events: list[dict[str, Any]]) -> None:
        attempts["n"] += 1
        raise RuntimeError("disk full")

    monkeypatch.setattr(store, "_write_batch", always_fail)
    store.record(task_id="task_fail", kind="subtask_started", message="永远写不进去")

    assert await _wait_until(lambda: store.stats()["write_failed"] == 1, timeout=8)
    assert attempts["n"] == 3
    assert store.stats()["written"] == 0


async def test_queue_full_counts_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """队列满时丢最旧并计数：调度不能被拖垮，但丢了多少必须看得见。"""
    async with _open_store(tmp_path, "full.db", queue_max=2, batch_size=10) as store:
        gate = asyncio.Event()

        async def blocked(events: list[dict[str, Any]]) -> None:
            await gate.wait()

        monkeypatch.setattr(store, "_write_batch", blocked)
        try:
            for idx in range(12):
                store.record(
                    task_id="task_full", kind="subtask_started", message=f"e{idx}"
                )
            await asyncio.sleep(0.05)
            assert store.dropped >= 9
        finally:
            gate.set()


async def test_stop_flushes_batch_in_flight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """关闭时 writer 手上那一批也要刷进库（以前 cancel 会把整批丢掉）。"""
    path = tmp_path / "inflight.db"
    async with _open_store(tmp_path, "inflight.db", batch_size=5) as store:
        original = store._write_batch  # noqa: SLF001

        async def slow(events: list[dict[str, Any]]) -> None:
            await asyncio.sleep(0.3)
            await original(events)

        monkeypatch.setattr(store, "_write_batch", slow)
        for idx in range(20):
            store.record(
                task_id="task_inflight", kind="subtask_started", message=f"e{idx}"
            )
        # 让 writer 取走第一批并卡在写库中间，然后关闭
        await asyncio.sleep(0.1)
        assert store.stats()["queue_depth"] <= 15  # 确实有一批已经被取走了

    # 出了 with 已经 stop 过；只要不是超时强杀，20 条必须全在库里
    assert await _count_rows(path, "task_inflight") == 20


async def test_stop_with_full_queue_flushes_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """队列满时 stop() 也不能丢关闭信号：已接收的事件必须刷完，不能靠超时强杀。

    旧实现往满队列里塞 None 哨兵会抛 QueueFull，writer 永远收不到关闭信号，
    只能等满 stop_timeout 被强杀；强杀时正在写的那批已经出队，直接丢失。
    实测 queue_max=2、每批慢写 0.3s 时 stop() 耗时 5.0s、forced_stops=1。
    现在停止信号与队列容量解耦，正常关闭应当很快返回且不触发强制取消。
    """
    path = tmp_path / "stop_full.db"
    async with _open_store(
        tmp_path, "stop_full.db", queue_max=2, batch_size=1
    ) as store:
        original = store._write_batch  # noqa: SLF001 - 包一层真实实现制造慢写

        async def slow(events: list[dict[str, Any]]) -> None:
            await asyncio.sleep(0.05)
            await original(events)

        monkeypatch.setattr(store, "_write_batch", slow)
        # 同步灌 12 条（中间不 await，writer 一次都还没被调度），队列必然是满的
        for idx in range(12):
            store.record(
                task_id="task_stop_full",
                kind="subtask_started",
                message=f"e{idx}",
            )
        started = asyncio.get_running_loop().time()
        await store.stop()
        elapsed = asyncio.get_running_loop().time() - started

    # 退出 with 时 finally 会再 stop 一次（幂等），不影响下面的断言
    assert store.forced_stops == 0
    assert elapsed < 2.0, f"stop() 耗时 {elapsed:.2f}s，说明又退化成等超时了"
    # 队列满时按设计丢最旧，丢多少算多少；其余已接收的事件一条都不能少
    assert await _count_rows(path, "task_stop_full") == 12 - store.dropped


async def test_purge_keeps_audit_rows(store: EventStore) -> None:
    """清理只删过期事件；agent_run 审计行保留。"""
    old = utcnow() - timedelta(days=30)
    store.record(task_id="task_old", kind="run_log", message="很久以前", at=old)
    store.record(task_id="task_old", kind="agent_run", message="审计", at=old)
    await store.record_audit(
        task_id="task_old",
        run_id="run_old",
        kind="agent_log",
        message="stderr 审计",
        at=old,
    )
    store.record(task_id="task_new", kind="run_log", message="刚刚")
    await _wait_rows(store, 4)

    removed = await store.purge(days=7)

    assert removed == 1
    # replay 只回放进度事件（agent_run 是审计，走 /logs 查）
    remaining = await store.replay(task_id=None, limit=10)
    assert [row["message"] for row in remaining] == ["刚刚"]

    # 审计行必须还在库里
    async with store._factory()() as session:  # noqa: SLF001 - 测试里直接看库
        audit = (
            await session.scalars(
                select(ExecutionLog).where(
                    ExecutionLog.kind.in_(("agent_run", "agent_log"))
                )
            )
        ).all()
    assert {row.kind for row in audit} == {"agent_run", "agent_log"}
    assert {row.message for row in audit} == {"审计", "stderr 审计"}


async def test_stop_flushes_pending_events(tmp_path: Path) -> None:
    """进程退出前把队列里的尾巴刷进库，不能丢。"""
    path = tmp_path / "flush.db"
    async with _open_store(tmp_path, "flush.db") as instance:
        for idx in range(20):
            instance.record(task_id="task_flush", kind="run_log", message=f"m{idx}")

    assert await _count_rows(path, "task_flush") == 20
