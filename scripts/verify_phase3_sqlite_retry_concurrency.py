"""复验 Phase 3 的 SQLite 并发 decide 所有权（D3 修复）。

用法::

    .venv/bin/python scripts/verify_phase3_sqlite_retry_concurrency.py --runs 20

默认启动 20 个**独立 Python 进程**，每个进程在临时 SQLite（WAL）库上跑 A–E 五个场景，
断言全部通过才退出 0；汇总结果打印成 JSON 并写入 `--work-dir` 下的 `runs.jsonl`。

场景：
    A 两个独立 Session 并发 decide 不同 result_id（同子任务）→ 至多 1 条活动意图、预算只扣 1；
    B 三个并发 decide 同一 result_id → 幂等，1 条意图、扣 1 次预算；
    C 已有 launched 意图：不相关 source_run_id 被拒并保持原状；new_run_id 匹配才顺接；
    D 不同子任务并发 decide → 都应创建，无应用级全局锁（计时上限 3s）；
    E 另一连接持有 SQLite 写锁 0.4s 时 decide 的等待边界（SQLite 单写者固有语义）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import time
import uuid
from collections import defaultdict
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agent.core.utils import utcnow
from agent.db.models import AgentRetryIntent, AgentRun, Base, Subtask, Task
from agent.schemas.enums import SubtaskStatus, TaskStatus
from agent.services.retry_intents import RetryIntentService

MAX_RETRIES = 3
ACTIVE_STATUSES = ("pending", "launched")


async def _make_factory(db_path: Path) -> tuple[Any, async_sessionmaker[AsyncSession]]:
    """建立临时 SQLite（WAL）库并建表。"""
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path}", connect_args={"timeout": 30}
    )
    async with engine.begin() as conn:
        await conn.exec_driver_sql("PRAGMA journal_mode=WAL")
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def _seed(
    factory: async_sessionmaker[AsyncSession],
    *,
    tag: str,
    subtask_ids: list[str],
    retry_count: int = 0,
) -> dict[str, Any]:
    """种下一条 running 任务 + 多个 running 子任务 + 每个子任务两个 run。"""
    task_id = f"task_{tag}"
    async with factory() as session:
        session.add(
            Task(
                id=task_id,
                conversation_id=f"conv_{tag}",
                user_id="owner",
                user_input="并发 decide 压力验证",
                title="d3",
                orchestrator_mode="agents",
                status=TaskStatus.RUNNING.value,
                retry_count=retry_count,
            )
        )
        for idx, subtask_id in enumerate(subtask_ids, start=1):
            session.add(
                Subtask(
                    id=subtask_id,
                    task_id=task_id,
                    seq=idx,
                    title=f"子任务 {subtask_id}",
                    capability="code_analysis",
                    status=SubtaskStatus.RUNNING.value,
                    assigned_agent_id="agent_a",
                    started_at=utcnow(),
                )
            )
            for attempt in (1, 2):
                session.add(
                    AgentRun(
                        id=f"run_{subtask_id}_{attempt}",
                        task_id=task_id,
                        subtask_id=subtask_id,
                        agent_id="agent_a",
                        attempt=attempt,
                        status="running" if attempt == 2 else "timeout",
                        meta={},
                        idempotency_key=f"{subtask_id}:{attempt}",
                    )
                )
        await session.commit()
    return {"task_id": task_id}


def _kwargs(task_id: str, subtask_id: str, source_run_id: str) -> dict[str, Any]:
    """构造 RetryIntentService.decide 的关键字参数。"""
    return {
        "task_id": task_id,
        "subtask_id": subtask_id,
        "source_run_id": source_run_id,
        "previous_agent_id": "agent_a",
        "attempt": 3,
        "reason": "超时",
        "switchable": True,
        "backoff_seconds": 0.0,
        "max_retries": MAX_RETRIES,
    }


async def _read_task(factory: async_sessionmaker[AsyncSession], task_id: str) -> Task:
    """读任务行，断言存在。"""
    async with factory() as session:
        task = await session.get(Task, task_id)
    assert task is not None
    return task


async def _read_intents(
    factory: async_sessionmaker[AsyncSession], subtask_id: str | None = None
) -> list[AgentRetryIntent]:
    """读重试意图行（可按子任务过滤）。"""
    async with factory() as session:
        stmt = select(AgentRetryIntent).order_by(
            AgentRetryIntent.created_at, AgentRetryIntent.id
        )
        if subtask_id is not None:
            stmt = stmt.where(AgentRetryIntent.subtask_id == subtask_id)
        return list((await session.scalars(stmt)).all())


async def scenario_a(db: Path) -> dict[str, Any]:
    """场景 A：并发 decide 不同 result_id 时最多 1 条活动意图、预算只扣 1。"""
    engine, factory = await _make_factory(db)
    try:
        info = await _seed(factory, tag="race", subtask_ids=["sub_race"])
        task_id = info["task_id"]
        kwargs = _kwargs(task_id, "sub_race", "run_sub_race_2")
        started = time.perf_counter()
        results = await asyncio.gather(
            RetryIntentService(factory).decide(result_id="rid_race_x", **kwargs),
            RetryIntentService(factory).decide(result_id="rid_race_y", **kwargs),
        )
        elapsed_ms = (time.perf_counter() - started) * 1000
        intents = await _read_intents(factory)
        active = [i for i in intents if i.status in ACTIVE_STATUSES]
        created = [i for i, note in results if note == "created" and i]
        retry_count = int((await _read_task(factory, task_id)).retry_count or 0)
        assertions = {
            "single_intent_row": len(intents) == 1,
            "active_le_one": len(active) <= 1,
            "one_winner": len(created) == 1,
            "one_loser_reported": sum(1 for _, note in results if note != "created") == 1,
            "budget_decremented_once": retry_count == 1,
            "no_duplicate_result_rows": len({i.result_id for i in intents}) == len(intents),
        }
        return {
            "scenario": "A_race_diff_result_ids",
            "ok": all(assertions.values()),
            "assertions": assertions,
            "results": [[i, note] for i, note in results],
            "intents": [
                {"id": i.id, "result_id": i.result_id, "status": i.status} for i in intents
            ],
            "retry_count": retry_count,
            "elapsed_ms": round(elapsed_ms, 2),
        }
    finally:
        await engine.dispose()


async def scenario_b(db: Path) -> dict[str, Any]:
    """场景 B：同 result_id 并发 decide 幂等，只 1 条意图、扣 1 次预算。"""
    engine, factory = await _make_factory(db)
    try:
        info = await _seed(factory, tag="idem", subtask_ids=["sub_idem"])
        task_id = info["task_id"]
        kwargs = _kwargs(task_id, "sub_idem", "run_sub_idem_2")
        results = await asyncio.gather(
            RetryIntentService(factory).decide(result_id="rid_same", **kwargs),
            RetryIntentService(factory).decide(result_id="rid_same", **kwargs),
            RetryIntentService(factory).decide(result_id="rid_same", **kwargs),
        )
        intents = await _read_intents(factory, "sub_idem")
        retry_count = int((await _read_task(factory, task_id)).retry_count or 0)
        assertions = {
            "single_intent_row": len(intents) == 1,
            "all_same_intent_id": len({i for i, _ in results if i}) == 1,
            "budget_decremented_once": retry_count == 1,
        }
        return {
            "scenario": "B_same_result_id_idempotent",
            "ok": all(assertions.values()),
            "assertions": assertions,
            "results": [[i, note] for i, note in results],
            "retry_count": retry_count,
        }
    finally:
        await engine.dispose()


async def scenario_c(db: Path) -> dict[str, Any]:
    """场景 C：已有 launched 意图只允许 new_run_id == source_run_id 顺接。"""
    engine, factory = await _make_factory(db)
    try:
        info = await _seed(factory, tag="launch", subtask_ids=["sub_launch"])
        task_id = info["task_id"]
        now = utcnow()
        async with factory() as session:
            session.add(
                AgentRetryIntent(
                    id="rtry_parent",
                    task_id=task_id,
                    subtask_id="sub_launch",
                    result_id="rid_parent",
                    source_run_id="run_sub_launch_1",
                    previous_agent_id="agent_a",
                    attempt=2,
                    reason="超时",
                    switchable=True,
                    backoff_seconds=0.0,
                    not_before=now,
                    budget_remaining=MAX_RETRIES - 1,
                    status="launched",
                    new_run_id="run_sub_launch_2",
                    agent_id="agent_a",
                    served_capability="code_analysis",
                    launched_at=now,
                    created_at=now,
                    updated_at=now,
                )
            )
            await session.execute(update(Task).where(Task.id == task_id).values(retry_count=1))
            await session.commit()

        service = RetryIntentService(factory)
        rejected_id, rejected_note = await service.decide(
            result_id="rid_intruder", **_kwargs(task_id, "sub_launch", "run_unrelated")
        )
        intents_after_reject = await _read_intents(factory, "sub_launch")
        parent = next(i for i in intents_after_reject if i.id == "rtry_parent")
        retry_after_reject = int((await _read_task(factory, task_id)).retry_count or 0)

        next_kwargs = _kwargs(task_id, "sub_launch", "run_sub_launch_2")
        advanced_id, advanced_note = await service.decide(result_id="rid_next", **next_kwargs)
        intents_after_advance = await _read_intents(factory, "sub_launch")
        parent_after = next(i for i in intents_after_advance if i.id == "rtry_parent")
        active_after = [
            i for i in intents_after_advance if i.status in ACTIVE_STATUSES
        ]
        retry_after_advance = int((await _read_task(factory, task_id)).retry_count or 0)

        repeat_id, repeat_note = await service.decide(result_id="rid_next", **next_kwargs)
        retry_after_repeat = int((await _read_task(factory, task_id)).retry_count or 0)

        assertions = {
            "unrelated_rejected": rejected_id is None and "其他活动重试意图" in rejected_note,
            "parent_untouched_on_reject": parent.status == "launched"
            and parent.new_run_id == "run_sub_launch_2",
            "reject_did_not_spend_budget": retry_after_reject == 1,
            "advanced_created": advanced_id is not None and advanced_note == "created",
            "parent_closed_done": parent_after.status == "done",
            "single_active_after_advance": len(active_after) == 1
            and active_after[0].id == advanced_id,
            "advance_spent_budget_once": retry_after_advance == 2,
            "repeat_is_idempotent": repeat_id == advanced_id and retry_after_repeat == 2,
        }
        return {
            "scenario": "C_launched_continuation",
            "ok": all(assertions.values()),
            "assertions": assertions,
            "rejected": [rejected_id, rejected_note],
            "advanced": [advanced_id, advanced_note],
            "repeat": [repeat_id, repeat_note],
            "retry_count": retry_after_advance,
        }
    finally:
        await engine.dispose()


async def scenario_d(db: Path) -> dict[str, Any]:
    """场景 D：不同子任务并发 decide 都成功，且不存在应用级全局锁。"""
    engine, factory = await _make_factory(db)
    try:
        info = await _seed(factory, tag="multi", subtask_ids=["sub_a", "sub_b"])
        task_id = info["task_id"]
        started = time.perf_counter()
        results = await asyncio.gather(
            RetryIntentService(factory).decide(
                result_id="rid_a", **_kwargs(task_id, "sub_a", "run_sub_a_2")
            ),
            RetryIntentService(factory).decide(
                result_id="rid_b", **_kwargs(task_id, "sub_b", "run_sub_b_2")
            ),
        )
        elapsed_ms = (time.perf_counter() - started) * 1000
        intents_a = await _read_intents(factory, "sub_a")
        intents_b = await _read_intents(factory, "sub_b")
        retry_count = int((await _read_task(factory, task_id)).retry_count or 0)
        assertions = {
            "both_created": all(note == "created" for _, note in results),
            "one_intent_each": len(intents_a) == 1 and len(intents_b) == 1,
            "budget_decremented_twice": retry_count == 2,
            "no_long_serialization": elapsed_ms < 3000.0,
        }
        return {
            "scenario": "D_different_subtasks",
            "ok": all(assertions.values()),
            "assertions": assertions,
            "results": [[i, note] for i, note in results],
            "retry_count": retry_count,
            "elapsed_ms": round(elapsed_ms, 2),
        }
    finally:
        await engine.dispose()


async def scenario_e(db: Path) -> dict[str, Any]:
    """场景 E：另一连接持有写锁 0.4s 时 decide 的等待边界（SQLite 单写者语义）。"""
    engine, factory = await _make_factory(db)
    holder: sqlite3.Connection | None = None
    try:
        info = await _seed(factory, tag="lock", subtask_ids=["sub_lock"])
        task_id = info["task_id"]
        hold_seconds = 0.4
        holder = sqlite3.connect(str(db), timeout=30, isolation_level=None)
        holder.execute("BEGIN IMMEDIATE")
        kwargs = _kwargs(task_id, "sub_lock", "run_sub_lock_2")

        async def _decide_and_time() -> tuple[list[Any], float]:
            started = time.perf_counter()
            result = await RetryIntentService(factory).decide(
                result_id="rid_lock", **kwargs
            )
            return list(result), (time.perf_counter() - started) * 1000

        async def _release_later() -> None:
            await asyncio.sleep(hold_seconds)
            assert holder is not None
            holder.execute("ROLLBACK")

        (result, waited_ms), _ = await asyncio.gather(_decide_and_time(), _release_later())
        intents = await _read_intents(factory, "sub_lock")
        assertions = {
            "decide_succeeded_after_wait": result[1] == "created",
            "waited_for_holder": waited_ms >= hold_seconds * 1000 * 0.6,
            "single_intent": len(intents) == 1,
        }
        return {
            "scenario": "E_write_lock_boundary",
            "ok": all(assertions.values()),
            "assertions": assertions,
            "held_ms": hold_seconds * 1000,
            "decide_wait_ms": round(waited_ms, 2),
        }
    finally:
        if holder is not None:
            try:
                holder.close()
            except Exception:
                pass
        await engine.dispose()


SCENARIOS: dict[str, Callable[[Path], Awaitable[dict[str, Any]]]] = {
    "A": scenario_a,
    "B": scenario_b,
    "C": scenario_c,
    "D": scenario_d,
    "E": scenario_e,
}


async def _run_child(work_dir: Path, keys: str) -> int:
    """在当前进程内跑指定场景，输出一行 JSON。"""
    results: list[dict[str, Any]] = []
    for key in keys:
        fn = SCENARIOS[key]
        db = work_dir / f"d3_{key}_{uuid.uuid4().hex}.sqlite3"
        try:
            results.append(await fn(db))
        except Exception as exc:  # noqa: BLE001 - 单场景异常也要落进汇总
            results.append({"scenario": key, "ok": False, "error": f"{type(exc).__name__}: {exc}"})
        else:
            Path(db).unlink(missing_ok=True)
    ok = all(item.get("ok") for item in results)
    print(json.dumps({"pid": os.getpid(), "ok": ok, "results": results}, ensure_ascii=False))
    return 0 if ok else 1


def _spawn_runs(runs: int, keys: str, work_dir: Path, script: Path) -> list[dict[str, Any]]:
    """启动 N 个独立进程并收集各自的 JSON 结果。"""
    db_dir = work_dir / "d3db"
    db_dir.mkdir(parents=True, exist_ok=True)
    collected: list[dict[str, Any]] = []
    for index in range(1, runs + 1):
        env = {**os.environ, "PYTHONHASHSEED": str(index)}
        started = time.perf_counter()
        proc = subprocess.run(
            [
                sys.executable,
                str(script),
                "--child",
                "--scenarios",
                keys,
                "--work-dir",
                str(db_dir),
            ],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        seconds = round(time.perf_counter() - started, 2)
        lines = [line for line in proc.stdout.splitlines() if line.strip().startswith("{")]
        payload = json.loads(lines[-1]) if lines else {"ok": False, "results": []}
        row = {
            "run": index,
            "exit": proc.returncode,
            "seconds": seconds,
            "ok": bool(payload.get("ok")) and proc.returncode == 0,
            "result": payload,
            "stderr_tail": proc.stderr[-2000:] if proc.returncode != 0 else "",
        }
        collected.append(row)
        print(f"run {index:02d}/{runs} exit={proc.returncode} {seconds}s ok={row['ok']}")
        with (work_dir / "runs.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    return collected


def _summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """汇总每个场景每条断言的通过次数。"""
    counts: dict[str, int] = defaultdict(int)
    passed: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for row in rows:
        for item in row["result"].get("results", []):
            name = str(item.get("scenario", "?"))
            counts[name] += 1
            for key, value in item.get("assertions", {}).items():
                passed[name][key] += 1 if value else 0
    return {
        name: {"runs": counts[name], "assertions": dict(passed[name])}
        for name in sorted(counts)
    }


def main() -> int:
    """入口：编排 20 个独立进程的子进程压力测试。"""
    parser = argparse.ArgumentParser(description="Phase 3 SQLite 并发 decide 压力验证")
    parser.add_argument("--runs", type=int, default=20)
    parser.add_argument("--scenarios", default="ABCDE")
    parser.add_argument("--work-dir", default="")
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    work_dir = Path(args.work_dir or f"/tmp/p3-d3-stress-{int(time.time())}")
    work_dir.mkdir(parents=True, exist_ok=True)
    keys = "".join(k for k in args.scenarios.upper() if k in SCENARIOS)

    if args.child:
        return asyncio.run(_run_child(work_dir, keys))

    summary_file = work_dir / "runs.jsonl"
    summary_file.unlink(missing_ok=True)
    rows = _spawn_runs(args.runs, keys, work_dir, Path(__file__).resolve())
    failed = [row for row in rows if not row["ok"]]
    summary = _summarize(rows)
    print(
        json.dumps(
            {
                "runs": len(rows),
                "failed_runs": len(failed),
                "scenarios": summary,
                "work_dir": str(work_dir),
            },
            ensure_ascii=False,
            indent=1,
        )
    )
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
