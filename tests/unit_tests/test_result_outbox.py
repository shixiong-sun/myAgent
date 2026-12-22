"""Agent 终态结果 Outbox（本地持久化 / ACK / 重连补传）测试。

覆盖：
    A. 本地持久化（completed/failed、重复入队同一 result_id、落库失败不得发送）
    B. 进程重启后未确认结果仍在
    C. 网络故障：发送失败保留、恢复后自动补传、ACK 后才删除
    D. ACK 语义：无 ACK 不删、错误 ID 不删、重复 ACK 安全、ACK 丢失重发同 ID
    E. 并发：多线程写入 / 查询 / ACK 不损坏数据
    F. 协议兼容：agent.completed / agent.failed 带稳定 result_id，agent.result_ack 严格校验
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from agent.agents.base import AgentResult
from agent.executor.client import ExecutorClient
from agent.executor.result_outbox import AgentTerminalResultOutbox
from agent.schemas.enums import AgentRunStatus, MessageType
from agent.schemas.messages import (
    AgentCompletedPayload,
    AgentFailedPayload,
    AgentResultAckPayload,
)


def _completed_payload(run_id: str, output: str = "done") -> dict[str, Any]:
    return AgentCompletedPayload(
        run_id=run_id,
        output=output,
        exit_code=0,
        artifacts=["a.txt"],
        meta={"stopped": True},
    ).model_dump(mode="json")


def _failed_payload(run_id: str, error: str = "boom") -> dict[str, Any]:
    return AgentFailedPayload(
        run_id=run_id,
        error=error,
        exit_code=1,
        output="partial",
        meta={"status": "failed"},
    ).model_dump(mode="json")


def _enqueue(
    outbox: AgentTerminalResultOutbox, run_id: str, status: str = "completed"
) -> dict[str, Any]:
    payload = (
        _completed_payload(run_id) if status == "completed" else _failed_payload(run_id)
    )
    return outbox.enqueue(
        run_id=run_id,
        task_id=f"task_{run_id}",
        agent_id="claude_code",
        subtask_id="sub_1",
        status=status,
        payload=payload,
        error=None if status == "completed" else "boom",
    )


class FakeWebSocket:
    """可控 WebSocket：可切换成发送即失败，模拟断线。"""

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.sent: list[dict[str, Any]] = []

    async def send(self, raw: str) -> None:
        if self.fail:
            raise ConnectionError("websocket closed")
        self.sent.append(json.loads(raw))


def _make_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ExecutorClient:
    path = tmp_path / "executor.sqlite3"
    settings = SimpleNamespace(
        idempotency_db_path=path,
        executor_ws_url="ws://127.0.0.1:8765/ws/executor",
        device_token=None,
    )
    monkeypatch.setattr("agent.executor.client.get_settings", lambda: settings)
    monkeypatch.setattr("agent.executor.host_runner.get_settings", lambda: settings)
    return ExecutorClient(
        url="ws://127.0.0.1:8765/ws/executor",
        token="test-token",
        device_id="device_outbox",
    )


# ---------------------------------------------------------------- A. 本地持久化


def test_completed_result_is_persisted_and_readable(tmp_path: Path) -> None:
    outbox = AgentTerminalResultOutbox(tmp_path / "outbox.sqlite3")
    record = _enqueue(outbox, "run_ok")

    result_id = record["result_id"]
    assert len(result_id) == 32
    assert record["deduplicated"] is False
    assert record["status"] == "completed"
    assert record["message_type"] == MessageType.AGENT_COMPLETED.value
    assert record["task_id"] == "task_run_ok"
    assert record["agent_id"] == "claude_code"
    assert record["subtask_id"] == "sub_1"
    assert record["error"] is None
    assert record["created_at"] > 0
    assert record["retry_count"] == 0
    assert record["last_attempt_at"] is None
    # result_id 写进 payload，云端按它去重
    assert record["payload"]["result_id"] == result_id
    assert record["payload"]["run_id"] == "run_ok"
    assert record["payload"]["output"] == "done"

    stored = outbox.get(result_id)
    assert stored is not None
    assert stored["payload"] == record["payload"]
    assert outbox.count() == 1
    assert [item["result_id"] for item in outbox.pending()] == [result_id]


def test_failed_result_is_persisted_with_error(tmp_path: Path) -> None:
    outbox = AgentTerminalResultOutbox(tmp_path / "outbox.sqlite3")
    record = _enqueue(outbox, "run_bad", status="failed")

    assert record["status"] == "failed"
    assert record["message_type"] == MessageType.AGENT_FAILED.value
    assert record["error"] == "boom"
    assert record["payload"]["error"] == "boom"
    assert record["payload"]["result_id"] == record["result_id"]
    pending = outbox.pending()
    assert len(pending) == 1
    assert pending[0]["result_id"] == record["result_id"]


def test_duplicate_enqueue_reuses_result_id_and_single_row(tmp_path: Path) -> None:
    """同一 run 重复入队不能生成新 result_id，也不能多一条记录。"""
    outbox = AgentTerminalResultOutbox(tmp_path / "outbox.sqlite3")
    first = _enqueue(outbox, "run_dup")
    second = _enqueue(outbox, "run_dup", status="failed")

    assert second["result_id"] == first["result_id"]
    assert second["deduplicated"] is True
    assert second["status"] == "completed"  # 原记录不被后来的冲突结果覆盖
    assert second["payload"] == first["payload"]
    assert outbox.count() == 1


def test_distinct_results_get_distinct_result_ids(tmp_path: Path) -> None:
    outbox = AgentTerminalResultOutbox(tmp_path / "outbox.sqlite3")
    ids = {_enqueue(outbox, f"run_{i}")["result_id"] for i in range(5)}
    assert len(ids) == 5
    assert outbox.count() == 5


def test_persist_failure_blocks_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """SQLite 写入失败时必须明确报错，且不能继续假装发送成功。"""
    client = _make_client(tmp_path, monkeypatch)
    runner = client._host_runner

    def broken_enqueue(**_kwargs: Any) -> dict[str, Any]:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(runner._result_outbox, "enqueue", broken_enqueue)
    sent: list[Any] = []

    async def send(*args: Any) -> None:
        sent.append(args)

    import asyncio

    with caplog.at_level("ERROR", logger="agent.executor.host_runner"):
        asyncio.run(
            runner._send_result(
                send,
                "task_fail",
                "run_persist_fail",
                AgentResult(status=AgentRunStatus.COMPLETED, output="done"),
                agent_id="claude_code",
                subtask_id="sub",
            )
        )

    assert sent == [], "本地持久化失败后不允许发送终态消息"
    assert runner.pending_result_count() == 0
    assert any("本地持久化失败" in record.getMessage() for record in caplog.records)


def test_terminal_persisted_before_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """发送回调被调用时，本地 outbox 里已经有这条记录。"""
    client = _make_client(tmp_path, monkeypatch)
    runner = client._host_runner
    observed: list[dict[str, Any]] = []

    async def send(
        message_type: MessageType, task_id: str | None, payload: dict[str, Any]
    ) -> None:
        pending = runner.pending_results()
        observed.append({"type": message_type, "pending": pending, "payload": payload})

    import asyncio

    asyncio.run(
        runner._send_result(
            send,
            "task_order",
            "run_order",
            AgentResult(status=AgentRunStatus.COMPLETED, output="ok"),
            agent_id="claude_code",
            subtask_id="sub_order",
        )
    )

    assert len(observed) == 1
    assert observed[0]["type"] is MessageType.AGENT_COMPLETED
    pending = observed[0]["pending"]
    assert len(pending) == 1
    assert pending[0]["payload"]["result_id"] == observed[0]["payload"]["result_id"]
    # 发送成功后只标记 sent_at，记录仍在（等待 ACK）
    record = runner.get_result(observed[0]["payload"]["result_id"])
    assert record is not None
    assert record["retry_count"] == 1
    assert record["last_attempt_at"] is not None
    assert record["sent_at"] is not None
    assert runner.pending_result_count() == 1


# ---------------------------------------------------------------- B. 进程重启


def test_outbox_survives_process_restart_until_ack(tmp_path: Path) -> None:
    path = tmp_path / "executor.sqlite3"
    first = AgentTerminalResultOutbox(path)
    record = _enqueue(first, "run_restart")
    assert first.mark_sent(record["result_id"]) is True
    # 模拟进程退出：对象丢弃，下一次用同一路径重新初始化
    del first

    restarted = AgentTerminalResultOutbox(path)
    restarted.reset_inflight()
    pending = restarted.pending()

    assert len(pending) == 1
    assert pending[0]["result_id"] == record["result_id"]
    assert pending[0]["payload"] == record["payload"]
    assert pending[0]["run_id"] == "run_restart"
    assert pending[0]["task_id"] == "task_run_restart"
    assert pending[0]["status"] == "completed"
    assert pending[0]["created_at"] == record["created_at"]

    assert restarted.acknowledge(record["result_id"]) is True
    assert restarted.count() == 0


# ---------------------------------------------------------------- C/D. 连接、ACK


@pytest.mark.anyio
async def test_network_failure_keeps_result_then_replays_and_deletes_after_ack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _make_client(tmp_path, monkeypatch)
    runner = client._host_runner
    failing_ws = FakeWebSocket(fail=True)

    async def send_via_client(
        message_type: MessageType, task_id: str | None, payload: dict[str, Any]
    ) -> None:
        await client._send(failing_ws, message_type, task_id, payload)

    # 1) Agent 产生 completed 并落库
    await runner._send_result(
        send_via_client,
        "task_net",
        "run_net",
        AgentResult(status=AgentRunStatus.COMPLETED, output="finished"),
        agent_id="claude_code",
        subtask_id="sub_net",
    )
    pending = runner.pending_results()
    assert len(pending) == 1
    result_id = pending[0]["result_id"]
    # 2) 发送失败：本地仍在，未标记已发送，尝试次数 1
    assert pending[0]["sent_at"] is None
    assert pending[0]["retry_count"] == 1

    # 3) 连接仍坏：补传失败也保留记录
    await client._flush_pending_results(failing_ws)
    assert runner.pending_result_count() == 1
    record = runner.get_result(result_id)
    assert record is not None
    assert record["sent_at"] is None
    assert record["retry_count"] == 2

    # 4) 恢复连接（新连接注册）：自动补传同一 result_id
    healthy_ws = FakeWebSocket()
    await client._on_message(
        healthy_ws,
        json.dumps(
            {
                "type": MessageType.DEVICE_REGISTERED.value,
                "payload": {"device_id": "device_outbox"},
            }
        ),
    )
    assert client._result_flush_task is not None
    await client._result_flush_task
    assert len(healthy_ws.sent) == 1
    message = healthy_ws.sent[0]
    assert message["type"] == MessageType.AGENT_COMPLETED.value
    assert message["payload"]["result_id"] == result_id
    assert message["payload"]["output"] == "finished"
    # 发送成功但仍未删除，等待云端 ACK
    assert runner.pending_result_count() == 1
    record = runner.get_result(result_id)
    assert record is not None
    assert record["sent_at"] is not None
    assert record["retry_count"] == 3

    # 5) 同连接内不重复发送
    assert runner.pending_results() == []

    # 6) 收到 ACK 才删除
    await client._on_message(
        healthy_ws,
        json.dumps(
            {
                "type": MessageType.AGENT_RESULT_ACK.value,
                "payload": {"result_id": result_id},
            }
        ),
    )
    assert runner.pending_result_count() == 0
    assert runner.get_result(result_id) is None


@pytest.mark.anyio
async def test_ack_for_wrong_id_does_not_delete_other_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _make_client(tmp_path, monkeypatch)
    runner = client._host_runner
    ws = FakeWebSocket()
    first = _enqueue(runner._result_outbox, "run_a")
    second = _enqueue(runner._result_outbox, "run_b")

    await client._on_message(
        ws,
        json.dumps(
            {
                "type": MessageType.AGENT_RESULT_ACK.value,
                "payload": {"result_id": "unknown-result-id"},
            }
        ),
    )
    assert runner.pending_result_count() == 2

    await client._on_message(
        ws,
        json.dumps(
            {
                "type": MessageType.AGENT_RESULT_ACK.value,
                "payload": {"result_id": first["result_id"]},
            }
        ),
    )
    assert runner.get_result(first["result_id"]) is None
    assert runner.get_result(second["result_id"]) is not None
    assert runner.pending_result_count() == 1

    # 重复 ACK 不报错，也不影响其他记录
    await client._on_message(
        ws,
        json.dumps(
            {
                "type": MessageType.AGENT_RESULT_ACK.value,
                "payload": {"result_id": first["result_id"]},
            }
        ),
    )
    assert runner.pending_result_count() == 1


@pytest.mark.anyio
async def test_malformed_ack_is_ignored_and_row_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _make_client(tmp_path, monkeypatch)
    runner = client._host_runner
    ws = FakeWebSocket()
    record = _enqueue(runner._result_outbox, "run_malformed")

    for payload in (
        {},
        {"result_id": ""},
        {"result_id": record["result_id"], "extra": 1},
    ):
        await client._on_message(
            ws,
            json.dumps(
                {"type": MessageType.AGENT_RESULT_ACK.value, "payload": payload}
            ),
        )
    assert runner.pending_result_count() == 1


@pytest.mark.anyio
async def test_ack_storage_failure_keeps_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ACK 处理过程中落库异常：不崩溃，也不删除记录。"""
    client = _make_client(tmp_path, monkeypatch)
    runner = client._host_runner
    ws = FakeWebSocket()
    record = _enqueue(runner._result_outbox, "run_ack_error")

    def broken_ack(_result_id: str) -> bool:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(runner._result_outbox, "acknowledge", broken_ack)
    await client._on_message(
        ws,
        json.dumps(
            {
                "type": MessageType.AGENT_RESULT_ACK.value,
                "payload": {"result_id": record["result_id"]},
            }
        ),
    )
    assert runner.pending_result_count() == 1
    assert runner.get_result(record["result_id"]) is not None


def test_ack_lost_allows_resend_with_same_result_id(tmp_path: Path) -> None:
    outbox = AgentTerminalResultOutbox(tmp_path / "outbox.sqlite3")
    record = _enqueue(outbox, "run_ack_lost")
    assert outbox.mark_sent(record["result_id"]) is True
    # 同一连接内不重复发送
    assert outbox.pending() == []
    # ACK 丢失、超过重试间隔后（无需重连）可重发同一 result_id
    pending = outbox.pending(retry_after_seconds=0)
    assert [item["result_id"] for item in pending] == [record["result_id"]]
    assert pending[0]["payload"]["result_id"] == record["result_id"]
    # 重连后 reset_inflight 也恢复待发送
    outbox.mark_sent(record["result_id"])
    outbox.reset_inflight()
    assert [item["result_id"] for item in outbox.pending()] == [record["result_id"]]


# ---------------------------------------------------------------- E. 并发


def test_concurrent_enqueue_query_and_ack(tmp_path: Path) -> None:
    outbox = AgentTerminalResultOutbox(tmp_path / "outbox.sqlite3")
    errors: list[BaseException] = []
    result_ids: list[str] = []
    lock = threading.Lock()
    stop_reader = threading.Event()

    def writer(index: int) -> None:
        try:
            record = _enqueue(outbox, f"run_c{index}")
            with lock:
                result_ids.append(record["result_id"])
        except BaseException as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)

    def reader() -> None:
        try:
            while not stop_reader.is_set():
                outbox.pending()
                outbox.count()
        except BaseException as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)

    reader_thread = threading.Thread(target=reader)
    reader_thread.start()
    writers = [threading.Thread(target=writer, args=(i,)) for i in range(24)]
    for thread in writers:
        thread.start()
    for thread in writers:
        thread.join()
    stop_reader.set()
    reader_thread.join()

    assert errors == []
    assert len(result_ids) == 24
    assert len(set(result_ids)) == 24
    assert outbox.count() == 24
    pending = outbox.pending(limit=100)
    assert {item["result_id"] for item in pending} == set(result_ids)
    assert all(item["payload"]["result_id"] == item["result_id"] for item in pending)

    # 并发 ACK 一半（含重复 ACK），剩余记录完整
    ack_errors: list[BaseException] = []

    def ack_worker(result_id: str, times: int) -> None:
        try:
            for _ in range(times):
                outbox.acknowledge(result_id)
        except BaseException as exc:  # noqa: BLE001
            with lock:
                ack_errors.append(exc)

    acked = result_ids[:12]
    ack_threads = [
        threading.Thread(target=ack_worker, args=(rid, 2 if i % 3 == 0 else 1))
        for i, rid in enumerate(acked)
    ]
    for thread in ack_threads:
        thread.start()
    for thread in ack_threads:
        thread.join()

    assert ack_errors == []
    assert outbox.count() == 12
    remaining = {item["result_id"] for item in outbox.pending(limit=100)}
    assert remaining == set(result_ids[12:])
    for rid in acked:
        assert outbox.get(rid) is None


def test_concurrent_enqueue_same_run_produces_single_result_id(tmp_path: Path) -> None:
    outbox = AgentTerminalResultOutbox(tmp_path / "outbox.sqlite3")
    result_ids: list[str] = []
    errors: list[BaseException] = []
    lock = threading.Lock()
    barrier = threading.Barrier(8)

    def worker() -> None:
        try:
            barrier.wait(timeout=5)
            record = _enqueue(outbox, "run_same")
            with lock:
                result_ids.append(record["result_id"])
        except BaseException as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert len(result_ids) == 8
    assert len(set(result_ids)) == 1
    assert outbox.count() == 1


# ---------------------------------------------------------------- F. 协议兼容


def test_terminal_payloads_accept_optional_result_id() -> None:
    # 老客户端不传 result_id 仍然合法
    legacy = AgentCompletedPayload.model_validate({"run_id": "run_old", "output": "ok"})
    assert legacy.result_id is None
    legacy_failed = AgentFailedPayload.model_validate(
        {"run_id": "run_old", "error": "x"}
    )
    assert legacy_failed.result_id is None

    # 新客户端带 result_id 可以往返序列化
    with_id = AgentCompletedPayload.model_validate(
        {"run_id": "run_new", "output": "ok", "result_id": "abc123"}
    )
    dumped = with_id.model_dump(mode="json")
    assert dumped["result_id"] == "abc123"
    assert AgentCompletedPayload.model_validate(dumped).result_id == "abc123"


def test_result_ack_payload_is_strict() -> None:
    ack = AgentResultAckPayload.model_validate({"result_id": "abc123"})
    assert ack.result_id == "abc123"
    for bad in (
        {},
        {"result_id": ""},
        {"result_id": "abc", "extra": "x"},
        {"log_id": "abc"},
    ):
        with pytest.raises(ValidationError):
            AgentResultAckPayload.model_validate(bad)


def test_outbox_shares_database_without_touching_log_spool(tmp_path: Path) -> None:
    """终态结果与日志 spool 共用数据库文件，但互不干扰。"""
    from agent.executor.log_spool import AgentLogSpool

    path = tmp_path / "shared.sqlite3"
    logs = AgentLogSpool(path)
    outbox = AgentTerminalResultOutbox(path)
    log_id = logs.append(
        task_id="task_shared",
        run_id="run_shared",
        subtask_id=None,
        agent_id="claude_code",
        kind="agent_log",
        message="hello",
    )
    record = _enqueue(outbox, "run_shared")

    assert logs.count() == 1
    assert outbox.count() == 1
    assert logs.acknowledge(log_id) is True
    assert logs.count() == 0
    # 删除日志不影响终态结果（反之亦然）
    assert outbox.get(record["result_id"]) is not None
    assert outbox.acknowledge(record["result_id"]) is True
    assert outbox.count() == 0


@pytest.mark.anyio
async def test_retry_after_interval_prevents_immediate_resend_on_same_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一连接内发送成功后，重试间隔内不会被补传任务再次发送。"""
    client = _make_client(tmp_path, monkeypatch)
    runner = client._host_runner
    ws = FakeWebSocket()
    _enqueue(runner._result_outbox, "run_backoff")
    started = time.time()
    await client._flush_pending_results(ws)
    assert len(ws.sent) == 1
    # 立刻再次补传：sent_at 未超时，不应重发
    await client._flush_pending_results(ws)
    assert len(ws.sent) == 1
    assert time.time() - started < 5


def test_outbox_stats_exposes_pending_metrics(tmp_path: Path) -> None:
    """观测指标：待确认数、死信数、最老年龄、累计发送尝试次数。"""
    outbox = AgentTerminalResultOutbox(tmp_path / "outbox.sqlite3")
    empty = outbox.stats()
    assert empty == {
        "pending_results": 0,
        "dead_letter_results": 0,
        "oldest_pending_age_seconds": None,
        "delivery_attempts": 0,
    }
    record = _enqueue(outbox, "run_stats")
    outbox.record_attempt(record["result_id"])
    outbox.record_attempt(record["result_id"])
    stats = outbox.stats()
    assert stats["pending_results"] == 1
    assert stats["dead_letter_results"] == 0
    assert stats["delivery_attempts"] == 2
    assert stats["oldest_pending_age_seconds"] is not None
    assert stats["oldest_pending_age_seconds"] >= 0
    # 进入死信区：不再计入待确认，单独计入 dead_letter_results
    assert outbox.reject(record["result_id"], "历史终态冲突") is True
    after_reject = outbox.stats()
    assert after_reject["pending_results"] == 0
    assert after_reject["dead_letter_results"] == 1
    assert after_reject["oldest_pending_age_seconds"] is None
    # delivery_attempts 只统计未死信记录（死信不再参与投递统计）
    assert after_reject["delivery_attempts"] == 0
