"""PR #12 探针 G：本地磁盘异常 + ACK 语义（无 log_id / 缺 task_id / 写库失败不 ACK）。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO = Path("/Users/sunchangpeng/myAgent-pr12")
OUT = Path("/Users/sunchangpeng/.hermes/cache/scratch/pr12/round1/probes")
sys.path.insert(0, str(REPO / "src"))

from agent.executor.log_spool import AgentLogSpool  # noqa: E402

results: dict[str, Any] = {}


def check(name: str, ok: bool, detail: object = None) -> None:
    results[name] = {"pass": bool(ok), "detail": detail}


class CaptureLogs(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(f"{record.levelname}: {record.getMessage()}")


def disk_checks() -> None:
    base = Path(tempfile.mkdtemp(prefix="pr12-disk-"))

    # G1: spool 文件目录不可写 → 构造即失败，不伪装可用
    ro_dir = base / "readonly"
    ro_dir.mkdir()
    os.chmod(ro_dir, 0o555)
    try:
        AgentLogSpool(ro_dir / "spool.sqlite3")
        check("readonly_dir_constructor_fails", False, "构造成功（不应发生）")
    except Exception as exc:  # noqa: BLE001
        check("readonly_dir_constructor_fails", True, f"{type(exc).__name__}: {exc}")

    # G2: 已有 spool 文件变为只读 → append 失败，不谎称已持久化
    writable = base / "spool.sqlite3"
    spool = AgentLogSpool(writable)
    ok_id = spool.append(
        task_id="task_g", run_id="run_g", subtask_id=None, agent_id="hermes",
        kind="agent_log", message="before-readonly",
    )
    os.chmod(writable, 0o444)
    try:
        spool.append(
            task_id="task_g", run_id="run_g", subtask_id=None, agent_id="hermes",
            kind="agent_log", message="after-readonly",
        )
        check("readonly_db_append_fails", False, "append 成功（不应发生）")
    except Exception as exc:  # noqa: BLE001
        check("readonly_db_append_fails", True, f"{type(exc).__name__}: {exc}")
    # 只读期间已有记录仍可读
    os.chmod(writable, 0o644)
    remaining = spool.pending(retry_after_seconds=99999)
    check(
        "readonly_period_keeps_existing_rows",
        [r["log_id"] for r in remaining] == [ok_id],
        len(remaining),
    )

    # G3: 父目录被移除/路径变成目录 → 明确异常
    weird = base / "as_dir"
    weird.mkdir()
    try:
        AgentLogSpool(weird)
        check("directory_as_db_path_fails", False, "构造成功（不应发生）")
    except Exception as exc:  # noqa: BLE001
        check("directory_as_db_path_fails", True, f"{type(exc).__name__}: {exc}")

    # G4: 磁盘空间不足（ENOSPC）无法在不影响宿主机的条件下安全模拟
    results["enospc"] = {
        "pass": None,
        "status": "NOT RUN",
        "reason": "复制真机磁盘写满有风险；以只读/不可写路径与目录异常作为磁盘异常覆盖",
    }


async def host_runner_append_failure() -> None:
    """G5: 本地 spool 写入失败时：记录错误日志、日志仍在线发送但不带 log_id、Agent 正常完成。"""
    from agent.agents.base import AgentResult  # noqa: F401
    from agent.executor import host_runner as hr
    from agent.schemas.enums import AgentRunStatus, MessageType

    base = Path(tempfile.mkdtemp(prefix="pr12-g5-"))
    spool_file = base / "spool.sqlite3"
    runner = hr.AgentHostRunner(spool_path=spool_file)
    os.chmod(spool_file, 0o444)

    class FakeAdapter:
        async def run(self, request: Any, on_event: Any = None) -> Any:
            on_event("log", "line-1")
            on_event("progress", "progress-1")
            await asyncio.sleep(0.01)
            return AgentResult(status=AgentRunStatus.COMPLETED, output="done", meta={})

        async def stopped(self, run_id: str) -> bool:
            return True

    orig_build = hr.build_adapter
    hr.build_adapter = lambda _record: FakeAdapter()  # type: ignore[assignment]
    config = base / "agents.yaml"
    config.write_text(
        "agents:\n  - id: fake_g5\n    name: f\n    adapter_type: cli\n"
        "    capabilities: [general_task]\n    config: {command: [/bin/echo]}\n",
        encoding="utf-8",
    )
    sent: list[tuple[str, dict[str, Any]]] = []

    async def send(message_type: MessageType, task_id: str | None, body: dict[str, Any]) -> None:
        sent.append((message_type.value, body))

    handler = CaptureLogs()
    hr_logger = logging.getLogger("agent.executor.host_runner")
    prev_level = hr_logger.level
    prev_propagate = hr_logger.propagate
    hr_logger.addHandler(handler)
    hr_logger.setLevel(logging.INFO)
    hr_logger.propagate = False
    try:
        await runner.handle_run(
            send,
            {
                "run_id": "run_g5",
                "agent_id": "fake_g5",
                "task_id": "task_g5",
                "subtask_id": "sub_g5",
                "prompt": "x",
                "capability": "general_task",
                "timeout_seconds": 10,
                "context": {},
            },
            config_path=config,
        )
    finally:
        hr_logger.removeHandler(handler)
        hr_logger.setLevel(prev_level)
        hr_logger.propagate = prev_propagate
        hr.build_adapter = orig_build  # type: ignore[assignment]
        os.chmod(spool_file, 0o644)

    event_msgs = [(t, b) for (t, b) in sent if t in ("agent.log", "agent.progress")]
    append_errors = [r for r in handler.records if "Agent 日志本地暂存失败" in r]
    check(
        "append_failure_logged_not_silent",
        len(append_errors) >= 2,
        append_errors[:3],
    )
    check(
        "append_failure_messages_sent_without_log_id",
        len(event_msgs) == 2 and all("log_id" not in b for _, b in event_msgs),
        [{t: t, "has_log_id": "log_id" in b} for t, b in event_msgs],
    )
    check(
        "append_failure_agent_still_completed",
        sent and sent[-1][0] == MessageType.AGENT_COMPLETED.value,
        [t for t, _ in sent],
    )


async def cloud_ack_semantics() -> None:
    """G6: 云端 ACK 语义：无 log_id 不 ACK；log_id 写库失败不 ACK；成功才 ACK；缺 task_id 不落库不 ACK。"""
    from sqlalchemy import select as sa_select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import agent.services.event_store as es_module
    from agent.db.models import Base, ExecutionLog
    from agent.schemas.enums import MessageType
    from agent.schemas.messages import WsEnvelope
    from agent.api.routes import ws as ws_module
    from agent.services.event_store import EventStore

    base = Path(tempfile.mkdtemp(prefix="pr12-g6-"))
    engine = create_async_engine(f"sqlite+aiosqlite:///{base / 'cloud.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    sent_ack: list[dict[str, Any]] = []

    class FakeRegistry:
        def get(self, device_id: str) -> Any:
            return None

        async def send(self, device_id: str, envelope: Any) -> None:
            sent_ack.append({"device_id": device_id, "type": envelope.type, "payload": envelope.payload})

    # 1) log_id 正常 → 落库 + ACK
    store = EventStore(session_factory=factory)
    await store.start()
    orig_registry = ws_module.registry
    orig_store = es_module.event_store
    ws_module.registry = FakeRegistry()  # type: ignore[assignment]
    es_module.event_store = store
    try:
        await ws_module._handle_message(
            WsEnvelope(
                type=MessageType.AGENT_LOG.value,
                device_id="dev_g6",
                task_id="task_g6",
                payload={"run_id": "run_g6", "message": "hello", "log_id": "src-g6-1"},
            ),
            device_id="dev_g6",
        )
        async with factory() as session:
            ids = [
                r.source_event_id
                for r in (await session.scalars(sa_select(ExecutionLog))).all()
            ]
        check("cloud_ack_after_commit", sent_ack and sent_ack[-1]["type"] == "agent.log_ack" and sent_ack[-1]["payload"]["log_id"] == "src-g6-1", sent_ack[-1] if sent_ack else None)
        check("cloud_row_persisted_with_source_event_id", ids == ["src-g6-1"], ids)

        # 2) 重复 log_id（ACK 丢失后重发）→ 不新增行，但仍重新 ACK
        before_ack = len(sent_ack)
        await ws_module._handle_message(
            WsEnvelope(
                type=MessageType.AGENT_LOG.value,
                device_id="dev_g6",
                task_id="task_g6",
                payload={"run_id": "run_g6", "message": "hello", "log_id": "src-g6-1"},
            ),
            device_id="dev_g6",
        )
        async with factory() as session:
            rows = (await session.scalars(sa_select(ExecutionLog))).all()
        check("cloud_dedup_same_source_event_id", len(rows) == 1, len(rows))
        check("cloud_reack_on_duplicate", len(sent_ack) > before_ack and sent_ack[-1]["type"] == "agent.log_ack", len(sent_ack) - before_ack)

        # 3) 无 log_id（旧 Host / append 失败路径）→ 落库但 source_event_id NULL，且不 ACK
        before_ack = len(sent_ack)
        await ws_module._handle_message(
            WsEnvelope(
                type=MessageType.AGENT_LOG.value,
                device_id="dev_g6",
                task_id="task_g6",
                payload={"run_id": "run_g6", "message": "no-log-id"},
            ),
            device_id="dev_g6",
        )
        await asyncio.sleep(0.4)  # 无 source_event_id 的旧路径是异步入队，稍等 writer 落库
        async with factory() as session:
            rows = (await session.scalars(sa_select(ExecutionLog))).all()
        null_rows = [r for r in rows if r.source_event_id is None]
        check("cloud_persists_log_without_source_event_id", len(null_rows) == 1, len(rows))
        check("cloud_no_ack_without_log_id", len(sent_ack) == before_ack, len(sent_ack) - before_ack)

        # 4) 缺 task_id → 不落库、不 ACK（Host 侧 spool.append 也会拒绝）
        before_ack = len(sent_ack)
        await ws_module._handle_message(
            WsEnvelope(
                type=MessageType.AGENT_LOG.value,
                device_id="dev_g6",
                task_id="",
                payload={"run_id": "run_g6", "message": "no-task", "log_id": "src-g6-notask"},
            ),
            device_id="dev_g6",
        )
        async with factory() as session:
            rows = (await session.scalars(sa_select(ExecutionLog))).all()
        check(
            "cloud_drops_log_without_task_id",
            all(r.source_event_id != "src-g6-notask" for r in rows),
            len(rows),
        )
        check("cloud_no_ack_without_task_id", len(sent_ack) == before_ack, len(sent_ack) - before_ack)
    finally:
        ws_module.registry = orig_registry  # type: ignore[assignment]
        es_module.event_store = orig_store
        await store.stop()

    # 5) 云端写库失败（DB 工厂抛错）→ 不 ACK；失败计数增加
    def failing_factory() -> Any:
        raise RuntimeError("simulated database down")

    failing_store = EventStore(session_factory=failing_factory)  # type: ignore[arg-type]
    await failing_store.start()
    sent_ack.clear()
    ws_module.registry = FakeRegistry()  # type: ignore[assignment]
    es_module.event_store = failing_store
    try:
        await ws_module._handle_message(
            WsEnvelope(
                type=MessageType.AGENT_LOG.value,
                device_id="dev_g6",
                task_id="task_g6",
                payload={"run_id": "run_g6", "message": "db-down", "log_id": "src-g6-dbdown"},
            ),
            device_id="dev_g6",
        )
        check("cloud_db_failure_no_ack", sent_ack == [], sent_ack)
        check("cloud_db_failure_counts_write_failed", failing_store.write_failed >= 1, failing_store.write_failed)
    finally:
        ws_module.registry = orig_registry  # type: ignore[assignment]
        es_module.event_store = orig_store
        await failing_store.stop()
    await engine.dispose()


async def main() -> None:
    logging.getLogger().setLevel(logging.CRITICAL)
    disk_checks()
    await host_runner_append_failure()
    await cloud_ack_semantics()


if __name__ == "__main__":
    asyncio.run(main())
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "disk_ack.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    for k, v in results.items():
        print(k, "=>", v)


