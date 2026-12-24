"""PR #11 专项探针：写库异常/背压/队列保留审计行/清理保留/旧数据兼容/API 边界/事件流隔离。"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

REPO = Path("/Users/sunchangpeng/myAgent-pr11")
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

from agent.db.models import Base, ExecutionLog  # noqa: E402

logging.getLogger().setLevel(logging.CRITICAL)

OUT = Path("/Users/sunchangpeng/.hermes/cache/scratch/pr11/round1/probes")
RESULTS: dict[str, Any] = {}


def rec(name: str, ok: bool, detail: object = None) -> None:
    RESULTS[name] = {"pass": bool(ok), "detail": detail}


async def make_store_factory(db_path: Path) -> tuple[async_sessionmaker[Any], Any]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return async_sessionmaker(engine, expire_on_commit=False), engine


async def event_store_probes() -> None:
    from agent.agents.adapters.host import agent_run_broker
    from agent.api.routes import ws as ws_module
    from agent.schemas.messages import WsEnvelope
    from agent.services import event_store as event_store_module
    from agent.services.event_store import EventStore

    tmp = Path(tempfile.mkdtemp(prefix="pr11-probe-"))

    # ---- 1) 日志写库异常（后台 writer 路径）+ WS 隔离 + 结果结算不受影响
    factory, engine = await make_store_factory(tmp / "writer_fail.db")
    store = EventStore(session_factory=factory, batch_size=4)

    async def boom(batch: list[dict[str, Any]]) -> None:
        raise RuntimeError("simulated db write failure")

    store._write_batch = boom  # type: ignore[method-assign]
    await store.start()
    original = event_store_module.event_store
    event_store_module.event_store = store
    try:
        delivered: list[tuple[str, str]] = []
        fut = agent_run_broker.register(
            "run_pr11_fail", "dev_pr11", 30, on_event=lambda k, m: delivered.append((k, m))
        )
        env = WsEnvelope(
            type="agent.log",
            device_id="dev_pr11",
            task_id="task_pr11_fail",
            payload={
                "run_id": "run_pr11_fail",
                "subtask_id": "sub_f",
                "agent_id": "pr11_agent",
                "message": "line-during-db-failure",
            },
        )
        raised = False
        try:
            await ws_module._handle_message(env, device_id="dev_pr11")
        except Exception:
            raised = True
        rec("db_failure_ws_handler_does_not_raise", not raised)
        rec("db_failure_broker_still_receives_event", delivered == [("log", "line-during-db-failure")], delivered)
        # 结果结算不受日志写库失败影响
        done_env = WsEnvelope(
            type="agent.completed",
            device_id="dev_pr11",
            task_id="task_pr11_fail",
            payload={"run_id": "run_pr11_fail", "output": "done", "exit_code": 0, "meta": {}},
        )
        await ws_module._handle_message(done_env, device_id="dev_pr11")
        rec(
            "db_failure_does_not_block_result_settlement",
            fut.done() and not fut.cancelled() and fut.result().get("output") == "done",
            fut.result() if fut.done() and not fut.cancelled() else None,
        )
        # 等 writer 重试耗尽（0.2+0.5+1.0 秒退避）
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline and store.write_failed == 0:
            await asyncio.sleep(0.1)
        rec(
            "db_failure_counted_in_write_failed",
            store.write_failed >= 1 and store.written == 0,
            {"write_failed": store.write_failed, "written": store.written, "dropped": store.dropped},
        )
        agent_run_broker.forget("run_pr11_fail")
    finally:
        event_store_module.event_store = original
        await store.stop()
        await engine.dispose()

    # ---- 2) writer 未启动（直接写库路径）失败：WS 捕获异常、broker 照常收到
    factory2, engine2 = await make_store_factory(tmp / "direct_fail.db")
    store2 = EventStore(session_factory=factory2)

    async def boom2(batch: list[dict[str, Any]]) -> None:
        raise RuntimeError("direct write failure")

    store2._write_batch = boom2  # type: ignore[method-assign]
    event_store_module.event_store = store2
    try:
        delivered2: list[tuple[str, str]] = []
        fut2 = agent_run_broker.register(
            "run_pr11_direct", "dev_pr11", 30, on_event=lambda k, m: delivered2.append((k, m))
        )
        env = WsEnvelope(
            type="agent.log",
            device_id="dev_pr11",
            task_id="task_pr11_direct",
            payload={
                "run_id": "run_pr11_direct",
                "subtask_id": "sub_d",
                "agent_id": "pr11_agent",
                "message": "direct-path-line",
            },
        )
        raised = False
        try:
            await ws_module._handle_message(env, device_id="dev_pr11")
        except Exception:
            raised = True
        rec(
            "direct_write_failure_isolated_from_broker",
            not raised and delivered2 == [("log", "direct-path-line")] and store2.write_failed >= 1,
            {"raised": raised, "delivered": delivered2, "write_failed": store2.write_failed},
        )
        agent_run_broker.forget("run_pr11_direct")
    finally:
        event_store_module.event_store = original
        await engine2.dispose()

    # ---- 3) 背压：队列满时 record_audit 等待（不丢审计日志）
    factory3, engine3 = await make_store_factory(tmp / "backpressure.db")
    store3 = EventStore(session_factory=factory3, queue_max=2, batch_size=1)

    async def slow_write(batch: list[dict[str, Any]]) -> None:
        await gate.wait()
        # 真实写入
        async with factory3() as session:
            for event in batch:
                session.add(
                    ExecutionLog(
                        task_id=str(event["task_id"]),
                        kind=str(event["kind"]),
                        level=str(event["level"]),
                        message=str(event["message"]),
                        subtask_id=event.get("subtask_id"),
                        agent_id=event.get("agent_id"),
                        run_id=event.get("run_id"),
                        created_at=event.get("at") or datetime.now(timezone.utc),
                    )
                )
            await session.commit()

    gate = asyncio.Event()
    store3._write_batch = slow_write  # type: ignore[method-assign]
    await store3.start()
    try:
        await store3.record_audit(task_id="t_bp", run_id="r", message="bp-1", kind="agent_log")
        await asyncio.sleep(0.1)  # writer 取走 bp-1 并卡在 gate
        await store3.record_audit(task_id="t_bp", run_id="r", message="bp-2", kind="agent_log")
        await store3.record_audit(task_id="t_bp", run_id="r", message="bp-3", kind="agent_log")
        fourth = asyncio.create_task(
            store3.record_audit(task_id="t_bp", run_id="r", message="bp-4", kind="agent_log")
        )
        await asyncio.sleep(0.3)
        blocked = not fourth.done()
        rec("backpressure_record_audit_waits_when_queue_full", blocked)
        gate.set()
        await asyncio.wait_for(fourth, timeout=5)
        await store3.stop()
        con = sqlite3.connect(tmp / "backpressure.db")
        try:
            messages = [r[0] for r in con.execute("SELECT message FROM execution_logs ORDER BY id").fetchall()]
        finally:
            con.close()
        rec(
            "backpressure_no_audit_log_dropped",
            messages == ["bp-1", "bp-2", "bp-3", "bp-4"] and store3.dropped == 0,
            {"messages": messages, "dropped": store3.dropped},
        )
    finally:
        await engine3.dispose()

    # ---- 4) 队列满时普通进度事件不能挤掉审计日志
    store4 = EventStore(queue_max=3)
    store4._queue = asyncio.Queue(maxsize=3)
    for idx in range(3):
        store4.record(task_id="t_q", kind="agent_log", message=f"audit-{idx}")
    store4.record(task_id="t_q", kind="subtask_started", message="progress-new")
    items = []
    while not store4._queue.empty():
        items.append(store4._queue.get_nowait())
    rec(
        "queue_full_all_audit_keeps_audits_drops_new_progress",
        [i["message"] for i in items] == ["audit-0", "audit-1", "audit-2"]
        and store4.dropped == 1,
        {"queue": [i["message"] for i in items], "dropped": store4.dropped},
    )

    store5 = EventStore(queue_max=3)
    store5._queue = asyncio.Queue(maxsize=3)
    store5.record(task_id="t_q", kind="agent_log", message="audit-a")
    store5.record(task_id="t_q", kind="subtask_started", message="progress-old")
    store5.record(task_id="t_q", kind="agent_progress", message="audit-b")
    store5.record(task_id="t_q", kind="subtask_completed", message="progress-new")
    items5 = []
    while not store5._queue.empty():
        items5.append(store5._queue.get_nowait())
    rec(
        "queue_full_evicts_oldest_progress_not_audit",
        [i["message"] for i in items5] == ["audit-a", "audit-b", "progress-new"]
        and store5.dropped == 1,
        {"queue": [i["message"] for i in items5], "dropped": store5.dropped},
    )

    # ---- 5) purge：agent_log / agent_progress / agent_run 不被清理
    factory6, engine6 = await make_store_factory(tmp / "purge.db")
    store6 = EventStore(session_factory=factory6)
    now = datetime.now(timezone.utc)
    old = now - timedelta(days=30)
    async with factory6() as session:
        for kind in ("agent_log", "agent_progress", "agent_run", "log", "run_log", "subtask_started", "task_status"):
            session.add(ExecutionLog(task_id="t_purge", kind=kind, level="info", message=f"old-{kind}", created_at=old))
            session.add(ExecutionLog(task_id="t_purge", kind=kind, level="info", message=f"new-{kind}", created_at=now))
        await session.commit()
    removed = await store6.purge(days=7)
    async with factory6() as session:
        rows = (
            await session.execute(
                ExecutionLog.__table__.select().where(ExecutionLog.task_id == "t_purge")
            )
        ).all()
    remaining = sorted((str(r.kind), str(r.message)) for r in rows)
    old_kept = {kind for kind, msg in remaining if msg.startswith("old-")}
    new_kept = {kind for kind, msg in remaining if msg.startswith("new-")}
    rec(
        "purge_keeps_audit_kinds_removes_old_progress",
        old_kept == {"agent_log", "agent_progress", "agent_run"}
        and removed == 4
        and new_kept == {"agent_log", "agent_progress", "agent_run", "log", "run_log", "subtask_started", "task_status"},
        {"removed": removed, "old_kept": sorted(old_kept), "new_kept": sorted(new_kept)},
    )
    await engine6.dispose()

    # ---- 6) 事件回放：agent_log / agent_progress 不进 SSE 回放流
    factory7, engine7 = await make_store_factory(tmp / "replay.db")
    store7 = EventStore(session_factory=factory7)
    async with factory7() as session:
        for kind in ("agent_log", "agent_progress", "agent_run", "log", "task_status"):
            session.add(
                ExecutionLog(task_id="t_rep", kind=kind, level="info", message=f"m-{kind}", created_at=now)
            )
        await session.commit()
    task_replay = await store7.replay(task_id="t_rep", after_id=0, limit=50, scope="task")
    global_replay = await store7.replay(task_id=None, after_id=0, limit=50, scope="global")
    task_kinds = sorted({row["kind"] for row in task_replay})
    global_kinds = sorted({row["kind"] for row in global_replay})
    rec(
        "replay_excludes_agent_audit_logs",
        "agent_log" not in task_kinds
        and "agent_progress" not in task_kinds
        and task_kinds == ["log", "task_status"]
        and "agent_log" not in global_kinds
        and global_kinds == ["task_status"],
        {"task_kinds": task_kinds, "global_kinds": global_kinds},
    )
    await engine7.dispose()


def api_edge_probes() -> None:
    """日志 API 边界：404 / 鉴权 / 任务隔离 / 旧数据空字段 / after_id 负数与超限。"""
    import harness_pr11 as h

    root = h.clean_dir(h.SCRATCH / "api_probe")
    stack = h.Stack(root)
    try:
        stack.start(with_executor=False)
        stack.seed_and_approve  # noqa: B018 - 只是确保属性存在
        # 用仓库真实 helper 建两个任务行，再写入日志（含旧式空关联字段）
        from tests.integration_tests.real_process_helpers import insert_approved_task

        for task_id in ("task_api_a", "task_api_b"):
            insert_approved_task(
                stack.db_path, task_id=task_id, subtasks=[], working_directory=str(root)
            )
        con = sqlite3.connect(stack.db_path, timeout=10)
        try:
            now = "2026-12-24 12:00:00.000000"
            for idx in range(1, 6):
                con.execute(
                    "INSERT INTO execution_logs (task_id, kind, level, message, run_id, subtask_id, agent_id, created_at) "
                    "VALUES ('task_api_a','agent_log','info',?, 'run_a','sub_a','pr11_agent',?)",
                    (f"A-log-{idx}", now),
                )
            con.execute(
                "INSERT INTO execution_logs (task_id, kind, level, message, run_id, subtask_id, agent_id, created_at) "
                "VALUES ('task_api_a','log','info','legacy-null-fields',NULL,NULL,NULL,?)",
                (now,),
            )
            con.execute(
                "INSERT INTO execution_logs (task_id, kind, level, message, created_at) "
                "VALUES ('task_api_b','agent_log','info','B-only-line',?)",
                (now,),
            )
            con.commit()
        finally:
            con.close()

        code_a, rows_a = stack.api_logs("task_api_a", limit=1000)
        code_b, rows_b = stack.api_logs("task_api_b", limit=1000)
        # 旧的 NULL 关联字段行可序列化
        legacy = [r for r in rows_a if r.get("message") == "legacy-null-fields"] if isinstance(rows_a, list) else []
        rec(
            "api_legacy_null_fields_serialized",
            code_a == 200 and legacy and legacy[0].get("run_id") is None and legacy[0].get("subtask_id") is None,
            legacy,
        )
        rec(
            "api_task_isolation",
            code_b == 200
            and isinstance(rows_a, list)
            and isinstance(rows_b, list)
            and all("B-only-line" not in str(r.get("message")) for r in rows_a)
            and [r.get("message") for r in rows_b] == ["B-only-line"],
            {"a_count": len(rows_a) if isinstance(rows_a, list) else rows_a, "b": rows_b},
        )
        # after_id 分页
        code_p1, page1 = stack.api_logs("task_api_a", limit=2, after_id=0)
        cursor = int(page1[-1]["id"]) if isinstance(page1, list) and page1 else 0
        code_p2, page2 = stack.api_logs("task_api_a", limit=10, after_id=cursor)
        rec(
            "api_after_id_pagination",
            code_p1 == 200 and len(page1) == 2 and code_p2 == 200 and all(int(r["id"]) > cursor for r in page2)
            and len(page2) == len(rows_a) - 2,
            {"page1_len": len(page1), "page2_len": len(page2), "total": len(rows_a)},
        )
        # 鉴权
        code_no_token, _ = stack.api_logs("task_api_a", token="wrong")
        with h.httpx.Client(base_url=stack.base_url, timeout=10.0, trust_env=False) as anon:
            r_anon = anon.get("/api/tasks/task_api_a/logs")
        rec(
            "api_logs_requires_token",
            code_no_token == 401 and r_anon.status_code == 401,
            {"wrong_token_status": code_no_token, "no_token_status": r_anon.status_code},
        )
        # 404 / 参数校验
        code_404, _ = stack.api_logs("no_such_task")
        code_neg, _ = stack.api_logs("task_api_a", after_id=-1)
        code_big, _ = stack.api_logs("task_api_a", limit=1001)
        rec(
            "api_logs_404_and_param_validation",
            code_404 == 404 and code_neg == 422 and code_big == 422,
            {"unknown_task": code_404, "after_id=-1": code_neg, "limit=1001": code_big},
        )
    finally:
        stack.write_logs_to(OUT / "api_probe")
        stack.stop()


def main() -> None:
    asyncio.run(event_store_probes())
    api_edge_probes()
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "pr11_probes.json").write_text(json.dumps(RESULTS, ensure_ascii=False, indent=2), encoding="utf-8")
    checks = {k: v for k, v in RESULTS.items() if isinstance(v, dict) and "pass" in v}
    for k, v in checks.items():
        print("PASS" if v["pass"] else "FAIL", k, "" if v["pass"] else json.dumps(v["detail"], ensure_ascii=False)[:400])
    print("TOTAL=", len(checks), "FAILED=", [k for k, v in checks.items() if not v["pass"]])


if __name__ == "__main__":
    main()
