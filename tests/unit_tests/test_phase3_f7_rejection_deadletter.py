"""F7 独立验收：云端永久拒绝响应 + 执行端死信隔离。

验收点（对应 Phase 3 第二批任务书 F7）：
    1. 云端永久拒绝结果后发送 `agent.result_rejected`；
    2/3. Mac 收到后转入 dead-letter，原 payload 与拒绝原因完整保留；
    4/5. dead-letter 不出现在 pending 查询、不再增加 retry_count；
    6. 重启执行器后 dead-letter 不会重新发送；
    7. 重复收到拒绝消息不破坏记录；
    8. 旧 SQLite Outbox 升级后原有待确认记录完整保留；
    9. 死信不会被普通 ACK 删除；
    10. 服务端临时数据库异常不能被误判为永久拒绝；
    11. 拒绝消息发送失败后再次补传仍能收到拒绝响应；
    12. 协议校验失败且存在有效 result_id 时也发永久拒绝。

云端用例用真实 `_handle_message`，执行端用例用真实 `ExecutorClient._on_message`。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agent.api.routes.ws import _handle_message
from agent.db.models import AgentResultReceipt, AgentRun, Base, Subtask, Task
from agent.executor.client import ExecutorClient
from agent.executor.result_outbox import AgentTerminalResultOutbox
from agent.schemas.enums import MessageType
from agent.schemas.messages import (
    AgentCompletedPayload,
    AgentResultRejectedPayload,
    WsEnvelope,
)
from agent.services.registry import DeviceConnection, registry
from agent.services.result_receipts import result_receipt_service

pytestmark = pytest.mark.anyio

GOOD_OUTPUT = "已完成子任务分析：检查通过，关键结论与改动说明如下，无阻塞问题。"


# ---------------------------------------------------------------- 公用夹具/工具


class SinkSocket:
    """假执行器连接：记录云端下行消息。"""

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.sent: list[dict[str, Any]] = []

    async def send_json(self, data: dict[str, Any]) -> None:
        if self.fail:
            raise ConnectionError("websocket closed")
        self.sent.append(data)


class FakeWebSocket:
    """执行端视角的假 WebSocket（只记录上行 JSON）。"""

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.sent: list[dict[str, Any]] = []

    async def send(self, raw: str) -> None:
        if self.fail:
            raise ConnectionError("websocket closed")
        self.sent.append(json.loads(raw))


def _completed_payload(run_id: str, **extra: Any) -> dict[str, Any]:
    payload = AgentCompletedPayload(
        run_id=run_id,
        output="done",
        exit_code=0,
        artifacts=["a.txt"],
        meta={"stopped": True},
    ).model_dump(mode="json")
    payload.update(extra)
    return payload


def _make_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: Path | None = None
) -> ExecutorClient:
    settings = SimpleNamespace(
        idempotency_db_path=path or tmp_path / "executor.sqlite3",
        executor_ws_url="ws://127.0.0.1:8765/ws/executor",
        device_token=None,
    )
    monkeypatch.setattr("agent.executor.client.get_settings", lambda: settings)
    monkeypatch.setattr("agent.executor.host_runner.get_settings", lambda: settings)
    return ExecutorClient(
        url="ws://127.0.0.1:8765/ws/executor",
        token="test-token",
        device_id="device_f7",
    )


@pytest.fixture
async def factory(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'f7.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield session_factory
    finally:
        await engine.dispose()


@pytest.fixture
def cloud_socket(
    factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> SinkSocket:
    monkeypatch.setattr(result_receipt_service, "_session_factory", factory)
    sock = SinkSocket()
    registry._devices["mac_1"] = DeviceConnection(
        device_id="mac_1",
        name="mac",
        hostname="mac",
        platform="macOS",
        websocket=sock,
        agent_ids=["claude_code"],
    )
    yield sock
    registry._devices.pop("mac_1", None)


async def _seed_open_run(
    factory: async_sessionmaker[AsyncSession], *, run_id: str
) -> str:
    task_id = f"task_{run_id}"
    async with factory() as session:
        session.add(
            Task(
                id=task_id,
                conversation_id="conv_1",
                user_id="owner",
                user_input="检查项目并给出结论",
                title="检查项目",
                orchestrator_mode="agents",
                status="running",
            )
        )
        session.add(
            Subtask(
                id=f"sub_{run_id}",
                task_id=task_id,
                seq=1,
                title="子任务一",
                capability="code_analysis",
                status="running",
                assigned_agent_id="claude_code",
            )
        )
        session.add(
            AgentRun(
                id=run_id,
                task_id=task_id,
                subtask_id=f"sub_{run_id}",
                agent_id="claude_code",
                device_id="mac_1",
                attempt=1,
                status="running",
                meta={},
                idempotency_key=f"sub_{run_id}:1",
            )
        )
        await session.commit()
    return task_id


def _completed_envelope(run_id: str, result_id: str, task_id: str) -> WsEnvelope:
    return WsEnvelope(
        type=MessageType.AGENT_COMPLETED.value,
        device_id="mac_1",
        task_id=task_id,
        payload={
            "run_id": run_id,
            "result_id": result_id,
            "output": GOOD_OUTPUT,
            "exit_code": 0,
            "meta": {"stopped": True},
        },
    )


def _rejections(sock: SinkSocket) -> list[dict[str, Any]]:
    return [
        m for m in sock.sent if m.get("type") == MessageType.AGENT_RESULT_REJECTED.value
    ]


def _acks(sock: SinkSocket) -> list[dict[str, Any]]:
    return [m for m in sock.sent if m.get("type") == MessageType.AGENT_RESULT_ACK.value]


async def _enqueue_completed(
    client: ExecutorClient, run_id: str
) -> dict[str, Any]:
    record = client._host_runner._result_outbox.enqueue(
        run_id=run_id,
        task_id=f"task_{run_id}",
        agent_id="claude_code",
        subtask_id="sub_1",
        status="completed",
        payload=_completed_payload(run_id),
        error=None,
    )
    return record


# ---------------------------------------------------------------- A. 本地死信区


def test_f7_reject_moves_result_to_dead_letter_preserving_payload_and_reason(
    tmp_path: Path,
) -> None:
    outbox = AgentTerminalResultOutbox(tmp_path / "outbox.sqlite3")
    record = outbox.enqueue(
        run_id="run_dl",
        task_id="task_dl",
        agent_id="claude_code",
        subtask_id="sub_1",
        status="completed",
        payload=_completed_payload("run_dl"),
    )
    result_id = record["result_id"]
    original_payload = record["payload"]
    outbox.record_attempt(result_id)
    outbox.mark_sent(result_id)

    assert outbox.reject(result_id, "该 run 已有不同的历史终态结果") is True

    dead = outbox.dead_letters()
    assert len(dead) == 1
    assert dead[0]["result_id"] == result_id
    assert dead[0]["run_id"] == "run_dl"
    assert dead[0]["payload"] == original_payload
    assert dead[0]["dead_letter_reason"] == "该 run 已有不同的历史终态结果"
    assert dead[0]["dead_letter_at"] is not None
    # 原 payload 里的 result_id 没有被改写
    assert dead[0]["payload"]["result_id"] == result_id

    # 4/5. 不再出现在 pending，计数归零，最老年龄不计死信
    assert outbox.pending() == []
    assert outbox.count() == 0
    assert outbox.oldest_pending_age_seconds() is None
    stats = outbox.stats()
    assert stats["pending_results"] == 0
    assert stats["dead_letter_results"] == 1
    assert stats["oldest_pending_age_seconds"] is None


def test_f7_dead_letter_does_not_increase_retry_count_and_blocks_send_markers(
    tmp_path: Path,
) -> None:
    outbox = AgentTerminalResultOutbox(tmp_path / "outbox.sqlite3")
    record = outbox.enqueue(
        run_id="run_dl2",
        task_id="task_dl2",
        agent_id="claude_code",
        subtask_id=None,
        status="completed",
        payload=_completed_payload("run_dl2"),
    )
    result_id = record["result_id"]
    outbox.record_attempt(result_id)
    outbox.reject(result_id, "永久拒绝")

    assert outbox.record_attempt(result_id) == 0
    assert outbox.mark_sent(result_id) is False
    dead = outbox.dead_letters()[0]
    assert dead["retry_count"] == 1  # 死信后不再增长
    assert dead["sent_at"] is None
    assert outbox.stats()["delivery_attempts"] == 0


def test_f7_dead_letter_not_deleted_by_normal_ack(tmp_path: Path) -> None:
    outbox = AgentTerminalResultOutbox(tmp_path / "outbox.sqlite3")
    record = outbox.enqueue(
        run_id="run_dl_ack",
        task_id="task_dl_ack",
        agent_id="claude_code",
        subtask_id=None,
        status="completed",
        payload=_completed_payload("run_dl_ack"),
    )
    result_id = record["result_id"]
    outbox.reject(result_id, "永久拒绝")
    assert outbox.acknowledge(result_id) is False
    dead = outbox.dead_letters()
    assert [item["result_id"] for item in dead] == [result_id]


def test_f7_duplicate_reject_is_idempotent_and_keeps_first_reason(tmp_path: Path) -> None:
    outbox = AgentTerminalResultOutbox(tmp_path / "outbox.sqlite3")
    record = outbox.enqueue(
        run_id="run_dl_dup",
        task_id="task_dl_dup",
        agent_id="claude_code",
        subtask_id=None,
        status="completed",
        payload=_completed_payload("run_dl_dup"),
    )
    result_id = record["result_id"]
    assert outbox.reject(result_id, "第一次的拒绝原因") is True
    first = outbox.dead_letters()[0]
    assert outbox.reject(result_id, "第二次的拒绝原因") is False
    again = outbox.dead_letters()[0]
    assert again["dead_letter_at"] == first["dead_letter_at"]
    assert again["dead_letter_reason"] == "第一次的拒绝原因"
    assert outbox.reject("unknown_result_id", "原因") is False


def test_f7_dead_letter_survives_restart_and_is_not_resent(tmp_path: Path) -> None:
    path = tmp_path / "outbox-restart.sqlite3"
    first = AgentTerminalResultOutbox(path)
    record = first.enqueue(
        run_id="run_dl_restart",
        task_id="task_dl_restart",
        agent_id="claude_code",
        subtask_id=None,
        status="completed",
        payload=_completed_payload("run_dl_restart"),
    )
    first.mark_sent(record["result_id"])
    first.reject(record["result_id"], "永久拒绝")

    restarted = AgentTerminalResultOutbox(path)
    restarted.reset_inflight()
    assert restarted.pending() == []
    assert restarted.count() == 0
    dead = restarted.dead_letters()
    assert len(dead) == 1
    assert dead[0]["result_id"] == record["result_id"]
    assert dead[0]["dead_letter_reason"] == "永久拒绝"


def test_f7_old_outbox_schema_is_upgraded_in_place_preserving_rows(tmp_path: Path) -> None:
    """旧版 SQLite Outbox（没有 dead-letter 列）升级后原有待确认记录完整保留。"""
    path = tmp_path / "legacy-outbox.sqlite3"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE agent_terminal_result_outbox (
            result_id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL UNIQUE,
            task_id TEXT NOT NULL DEFAULT '',
            subtask_id TEXT,
            agent_id TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL,
            message_type TEXT NOT NULL,
            payload TEXT NOT NULL,
            error TEXT,
            created_at REAL NOT NULL,
            retry_count INTEGER NOT NULL DEFAULT 0,
            last_attempt_at REAL,
            sent_at REAL
        );
        """
    )
    payload = _completed_payload("run_legacy")
    payload["result_id"] = "rid_legacy"
    conn.execute(
        "INSERT INTO agent_terminal_result_outbox (result_id, run_id, task_id, subtask_id,"
        " agent_id, status, message_type, payload, error, created_at, retry_count,"
        " last_attempt_at, sent_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "rid_legacy",
            "run_legacy",
            "task_legacy",
            "sub_legacy",
            "claude_code",
            "completed",
            MessageType.AGENT_COMPLETED.value,
            json.dumps(payload, ensure_ascii=False),
            None,
            1000.0,
            2,
            1001.0,
            1002.0,
        ),
    )
    conn.commit()
    conn.close()

    upgraded = AgentTerminalResultOutbox(path)
    columns = {row[1] for row in sqlite3.connect(path).execute(
        "PRAGMA table_info(agent_terminal_result_outbox)"
    )}
    assert {"dead_letter_at", "dead_letter_reason"} <= columns
    pending = upgraded.pending(retry_after_seconds=0)
    assert len(pending) == 1
    assert pending[0]["result_id"] == "rid_legacy"
    assert pending[0]["payload"]["output"] == "done"
    assert pending[0]["retry_count"] == 2
    assert pending[0]["dead_letter_at"] is None
    # 旧记录升级后不在死信区
    assert upgraded.dead_letters() == []
    assert upgraded.count() == 1


# ---------------------------------------------------------------- B. 执行端消息处理


async def test_f7_client_moves_rejected_result_to_dead_letter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _make_client(tmp_path, monkeypatch)
    record = await _enqueue_completed(client, "run_client_reject")
    result_id = record["result_id"]
    payload_before = record["payload"]
    ws = FakeWebSocket()

    await client._on_message(
        ws,
        json.dumps(
            {
                "type": MessageType.AGENT_RESULT_REJECTED.value,
                "payload": {"result_id": result_id, "reason": "该 run 已有不同的历史终态结果"},
            }
        ),
    )

    runner = client._host_runner
    assert runner.pending_result_count() == 0
    assert runner.pending_results() == []
    dead = runner.dead_letter_results()
    assert len(dead) == 1
    assert dead[0]["result_id"] == result_id
    assert dead[0]["payload"] == payload_before
    assert dead[0]["dead_letter_reason"] == "该 run 已有不同的历史终态结果"
    stats = runner.result_outbox_stats()
    assert stats["pending_results"] == 0
    assert stats["dead_letter_results"] == 1
    # 没有收到任何 ACK 就删记录：记录仍在死信区
    assert runner.get_result(result_id) is not None


async def test_f7_client_dead_letter_survives_new_client_reconnect_no_resend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "executor-restart.sqlite3"
    client = _make_client(tmp_path, monkeypatch, path=path)
    record = await _enqueue_completed(client, "run_client_restart")
    result_id = record["result_id"]
    await client._on_message(
        FakeWebSocket(),
        json.dumps(
            {
                "type": MessageType.AGENT_RESULT_REJECTED.value,
                "payload": {"result_id": result_id, "reason": "永久拒绝"},
            }
        ),
    )

    # 重启：全新客户端进程对象 + 同一 SQLite 文件
    restarted = _make_client(tmp_path, monkeypatch, path=path)
    ws = FakeWebSocket()
    await restarted._on_message(
        ws,
        json.dumps(
            {
                "type": MessageType.DEVICE_REGISTERED.value,
                "payload": {"device_id": "device_f7"},
            }
        ),
    )
    assert restarted._result_flush_task is not None
    await restarted._result_flush_task
    assert [m for m in ws.sent if m["type"].startswith("agent.")] == []
    assert restarted._host_runner.pending_results() == []
    assert len(restarted._host_runner.dead_letter_results()) == 1


async def test_f7_client_log_lookup_failure_still_quarantines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """f2f6eff：诊断（get_result）失败不能阻止死信写入。"""
    client = _make_client(tmp_path, monkeypatch)
    runner = client._host_runner
    record = await _enqueue_completed(client, "run_client_diag_fail")
    result_id = record["result_id"]

    def broken_get_result(_result_id: str) -> dict[str, Any] | None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(runner, "get_result", broken_get_result)
    await client._on_message(
        FakeWebSocket(),
        json.dumps(
            {
                "type": MessageType.AGENT_RESULT_REJECTED.value,
                "payload": {"result_id": result_id, "reason": "永久拒绝"},
            }
        ),
    )
    dead = runner.dead_letter_results()
    assert [item["result_id"] for item in dead] == [result_id]


async def test_f7_client_dead_letter_write_failure_keeps_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _make_client(tmp_path, monkeypatch)
    runner = client._host_runner
    record = await _enqueue_completed(client, "run_client_write_fail")
    result_id = record["result_id"]

    def broken_reject(_result_id: str, _reason: str) -> bool:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(runner, "reject_result", broken_reject)
    await client._on_message(
        FakeWebSocket(),
        json.dumps(
            {
                "type": MessageType.AGENT_RESULT_REJECTED.value,
                "payload": {"result_id": result_id, "reason": "永久拒绝"},
            }
        ),
    )
    # 写入失败必须保留原待发送记录继续重试
    assert runner.pending_result_count() == 1
    pending = runner.pending_results()
    assert [item["result_id"] for item in pending] == [result_id]
    assert runner.dead_letter_results() == []


async def test_f7_client_malformed_rejection_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _make_client(tmp_path, monkeypatch)
    record = await _enqueue_completed(client, "run_client_bad_msg")
    result_id = record["result_id"]
    await client._on_message(
        FakeWebSocket(),
        json.dumps(
            {
                "type": MessageType.AGENT_RESULT_REJECTED.value,
                "payload": {"result_id": result_id},  # 缺 reason，严格协议拒绝
            }
        ),
    )
    assert client._host_runner.pending_result_count() == 1
    assert client._host_runner.dead_letter_results() == []


def test_f7_rejected_payload_schema_is_strict() -> None:
    payload = AgentResultRejectedPayload(
        result_id="rid", reason="拒绝"
    ).model_dump(mode="json")
    assert payload == {"result_id": "rid", "reason": "拒绝"}
    with pytest.raises(ValidationError):
        AgentResultRejectedPayload.model_validate({"result_id": "rid", "reason": "x", "extra": 1})
    with pytest.raises(ValidationError):
        AgentResultRejectedPayload.model_validate({"result_id": "rid", "reason": ""})


# ---------------------------------------------------------------- C. 云端拒绝协议


async def test_f7_cloud_permanent_rejection_sends_result_rejected(
    factory: async_sessionmaker[AsyncSession], cloud_socket: SinkSocket
) -> None:
    """同 run 第二个冲突终态 → 拒绝 + 明确拒绝消息，不 ACK。"""
    task_id = await _seed_open_run(factory, run_id="run_cloud_conflict")
    await _handle_message(
        _completed_envelope("run_cloud_conflict", "rid_first", task_id),
        device_id="mac_1",
    )
    assert len(_acks(cloud_socket)) == 1

    await _handle_message(
        WsEnvelope(
            type=MessageType.AGENT_FAILED.value,
            device_id="mac_1",
            task_id=task_id,
            payload={
                "run_id": "run_cloud_conflict",
                "result_id": "rid_second",
                "error": "Agent 执行失败",
                "exit_code": 1,
                "meta": {"stopped": True},
            },
        ),
        device_id="mac_1",
    )
    assert len(_acks(cloud_socket)) == 1  # 冲突不 ACK
    rejections = _rejections(cloud_socket)
    assert len(rejections) == 1
    assert rejections[0]["payload"]["result_id"] == "rid_second"
    assert rejections[0]["payload"]["reason"]
    async with factory() as session:
        assert await session.get(AgentResultReceipt, "rid_second") is None


async def test_f7_cloud_transient_db_failure_is_not_treated_as_permanent_rejection(
    factory: async_sessionmaker[AsyncSession],
    cloud_socket: SinkSocket,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task_id = await _seed_open_run(factory, run_id="run_cloud_db_fail")

    async def broken_accept(**_kwargs: Any) -> Any:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(
        result_receipt_service, "accept_terminal_result", broken_accept
    )
    await _handle_message(
        _completed_envelope("run_cloud_db_fail", "rid_db_fail", task_id),
        device_id="mac_1",
    )
    assert _acks(cloud_socket) == []
    assert _rejections(cloud_socket) == []
    assert cloud_socket.sent == []


async def test_f7_cloud_protocol_failure_with_result_id_sends_rejection(
    factory: async_sessionmaker[AsyncSession], cloud_socket: SinkSocket
) -> None:
    await _seed_open_run(factory, run_id="run_cloud_bad_payload")
    await _handle_message(
        WsEnvelope(
            type=MessageType.AGENT_COMPLETED.value,
            device_id="mac_1",
            task_id="task_run_cloud_bad_payload",
            payload={
                "run_id": "run_cloud_bad_payload",
                "result_id": "rid_proto_bad",
                "output": 12345,  # 严格协议下非法类型
                "exit_code": "not-an-int",
            },
        ),
        device_id="mac_1",
    )
    rejections = _rejections(cloud_socket)
    assert len(rejections) == 1
    assert rejections[0]["payload"]["result_id"] == "rid_proto_bad"
    assert "协议校验失败" in rejections[0]["payload"]["reason"]
    async with factory() as session:
        assert await session.get(AgentResultReceipt, "rid_proto_bad") is None


async def test_f7_cloud_protocol_failure_without_result_id_sends_nothing(
    factory: async_sessionmaker[AsyncSession], cloud_socket: SinkSocket
) -> None:
    """老执行器没有 result_id：无法关联拒绝响应，只记日志。"""
    await _seed_open_run(factory, run_id="run_cloud_legacy_bad")
    await _handle_message(
        WsEnvelope(
            type=MessageType.AGENT_COMPLETED.value,
            device_id="mac_1",
            task_id="task_run_cloud_legacy_bad",
            payload={"run_id": "run_cloud_legacy_bad", "output": 12345},
        ),
        device_id="mac_1",
    )
    assert cloud_socket.sent == []


async def test_f7_rejection_send_failure_allows_repeat_rejection_on_resend(
    factory: async_sessionmaker[AsyncSession], cloud_socket: SinkSocket
) -> None:
    """拒绝消息发送失败后，执行端补传同一 result_id 仍会再次收到拒绝响应。"""
    task_id = await _seed_open_run(factory, run_id="run_cloud_resend_reject")
    await _handle_message(
        _completed_envelope("run_cloud_resend_reject", "rid_first", task_id),
        device_id="mac_1",
    )
    conflict = WsEnvelope(
        type=MessageType.AGENT_FAILED.value,
        device_id="mac_1",
        task_id=task_id,
        payload={
            "run_id": "run_cloud_resend_reject",
            "result_id": "rid_resend",
            "error": "Agent 执行失败",
            "exit_code": 1,
            "meta": {"stopped": True},
        },
    )
    cloud_socket.fail = True
    await _handle_message(conflict, device_id="mac_1")
    assert _rejections(cloud_socket) == []

    cloud_socket.fail = False
    await _handle_message(conflict, device_id="mac_1")
    rejections = _rejections(cloud_socket)
    assert len(rejections) == 1
    assert rejections[0]["payload"]["result_id"] == "rid_resend"
    async with factory() as session:
        rows = (await session.scalars(select(AgentResultReceipt))).all()
    assert [row.result_id for row in rows] == ["rid_first"]
