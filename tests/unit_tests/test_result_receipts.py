"""云端终态结果 Inbox（持久化回执 / ACK / 幂等 / 恢复）测试。

对应设计文档（docs/architecture-reuse/AGENT_TERMINAL_RESULT_OUTBOX.md）的云端测试清单：
    - 首次结果只建一条持久化回执，回执提交后才 ACK、才结算 broker；
    - 同 result_id 同 payload 重复投递幂等并再次 ACK；
    - 同 result_id 冲突 payload / 同 run 冲突终态被拒绝且不 ACK；
    - 回执提交失败不 ACK、不结算 broker；
    - 来源设备与指派设备不符被拒绝；
    - 云端重启（broker 无等待者）时回执可由恢复对账应用到 AgentRun/Subtask；
    - 恢复时 run 已终态（超时/取消）不覆盖业务状态；
    - 重复投递不会重复写业务审计 / 状态迁移；
    - 执行器丢失 ACK 后重发同一 result_id，云端幂等去重并再次 ACK。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agent.agents.adapters.host import agent_run_broker
from agent.api.routes.ws import _handle_message
from agent.db.models import (
    AgentResultReceipt,
    AgentRun,
    Base,
    ExecutionLog,
    Subtask,
    Task,
)
from agent.schemas.enums import MessageType
from agent.schemas.messages import WsEnvelope
from agent.services.registry import DeviceConnection, registry
from agent.services.result_receipts import (
    ResultReceiptService,
    reconcile_pending_receipts,
    result_receipt_service,
)

pytestmark = pytest.mark.anyio

GOOD_OUTPUT = "已完成子任务分析：检查通过，关键结论与改动说明如下，无阻塞问题。"


class AckSocket:
    """假执行器连接：记录云端下发的 ACK 等消息。"""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_json(self, data: dict[str, Any]) -> None:
        self.sent.append(data)


@pytest.fixture
async def factory(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'cloud.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield session_factory
    finally:
        await engine.dispose()


@pytest.fixture
def connected_device(
    factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> AckSocket:
    """把全局回执服务指向临时库，并注册一台在线设备接收 ACK。"""
    monkeypatch.setattr(result_receipt_service, "_session_factory", factory)
    sock = AckSocket()
    registry._devices["mac_1"] = DeviceConnection(
        device_id="mac_1",
        name="mac",
        hostname="mac",
        platform="macOS",
        websocket=sock,
        agent_ids=["claude_code"],
    )
    return sock


@pytest.fixture(autouse=True)
def _cleanup_registry() -> AsyncIterator[None]:
    yield
    registry._devices.pop("mac_1", None)
    registry._devices.pop("mac_evil", None)


async def _seed_run(
    factory: async_sessionmaker[AsyncSession],
    *,
    run_id: str,
    device_id: str = "mac_1",
    run_status: str = "running",
    subtask_status: str = "running",
    task_status: str = "running",
    stale: bool = False,
) -> tuple[str, str]:
    task_id = f"task_{run_id}"
    subtask_id = f"sub_{run_id}"
    async with factory() as session:
        task = Task(
            id=task_id,
            conversation_id="conv_1",
            user_id="owner",
            user_input="检查项目并给出结论",
            title="检查项目",
            orchestrator_mode="agents",
            status=task_status,
        )
        if stale:
            old = datetime.now(timezone.utc) - timedelta(seconds=3600)
            task.heartbeat_at = old
            task.updated_at = old
            task.started_at = old
        session.add(task)
        session.add(
            Subtask(
                id=subtask_id,
                task_id=task_id,
                seq=1,
                title="子任务一",
                capability="code_analysis",
                status=subtask_status,
                assigned_agent_id="claude_code",
            )
        )
        session.add(
            AgentRun(
                id=run_id,
                task_id=task_id,
                subtask_id=subtask_id,
                agent_id="claude_code",
                device_id=device_id,
                attempt=1,
                status=run_status,
                meta={},
                idempotency_key=f"{subtask_id}:1",
            )
        )
        await session.commit()
    return task_id, subtask_id


def _completed_envelope(
    run_id: str,
    result_id: str,
    *,
    task_id: str = "",
    device_id: str = "mac_1",
    output: str = GOOD_OUTPUT,
    extra_payload: dict[str, Any] | None = None,
) -> WsEnvelope:
    payload: dict[str, Any] = {
        "run_id": run_id,
        "result_id": result_id,
        "output": output,
        "exit_code": 0,
        "meta": {"stopped": True},
    }
    if extra_payload:
        payload.update(extra_payload)
    return WsEnvelope(
        type=MessageType.AGENT_COMPLETED.value,
        device_id=device_id,
        task_id=task_id or None,
        payload=payload,
    )


def _failed_envelope(
    run_id: str,
    result_id: str,
    *,
    task_id: str = "",
    device_id: str = "mac_1",
    error: str = "Agent 执行失败",
) -> WsEnvelope:
    return WsEnvelope(
        type=MessageType.AGENT_FAILED.value,
        device_id=device_id,
        task_id=task_id or None,
        payload={
            "run_id": run_id,
            "result_id": result_id,
            "error": error,
            "exit_code": 1,
            "meta": {"stopped": True, "status": "failed"},
        },
    )


def _acks(sock: AckSocket) -> list[dict[str, Any]]:
    return [m for m in sock.sent if m.get("type") == MessageType.AGENT_RESULT_ACK.value]


def _rejections(sock: AckSocket) -> list[dict[str, Any]]:
    return [
        m for m in sock.sent if m.get("type") == MessageType.AGENT_RESULT_REJECTED.value
    ]


async def _receipt(
    factory: async_sessionmaker[AsyncSession], result_id: str
) -> AgentResultReceipt | None:
    async with factory() as session:
        return await session.get(AgentResultReceipt, result_id)


async def _count(factory: async_sessionmaker[AsyncSession], model: Any) -> int:
    async with factory() as session:
        return int(await session.scalar(select(func.count()).select_from(model)) or 0)


async def test_first_result_creates_receipt_acks_and_settles_broker(
    factory: async_sessionmaker[AsyncSession],
    connected_device: AckSocket,
) -> None:
    """首次结果：回执落库 → ACK → broker 结算。"""
    task_id, _ = await _seed_run(factory, run_id="run_cloud_ok")
    future = agent_run_broker.register("run_cloud_ok", "mac_1", 5)
    try:
        await _handle_message(
            _completed_envelope("run_cloud_ok", "rid_ok_1", task_id=task_id),
            device_id="mac_1",
        )
        payload = await asyncio.wait_for(future, timeout=2)
        assert payload["output"] == GOOD_OUTPUT
        assert payload["result_id"] == "rid_ok_1"
    finally:
        agent_run_broker.forget("run_cloud_ok")

    receipt = await _receipt(factory, "rid_ok_1")
    assert receipt is not None
    assert receipt.run_id == "run_cloud_ok"
    assert receipt.task_id == task_id
    assert receipt.subtask_id == "sub_run_cloud_ok"
    assert receipt.agent_id == "claude_code"
    assert receipt.device_id == "mac_1"
    assert receipt.status == "completed"
    assert receipt.message_type == MessageType.AGENT_COMPLETED.value
    assert receipt.payload["result_id"] == "rid_ok_1"
    assert receipt.duplicate_count == 0
    assert receipt.acked_at is not None

    acks = _acks(connected_device)
    assert len(acks) == 1
    assert acks[0]["payload"] == {"result_id": "rid_ok_1"}


async def test_failed_result_creates_receipt_and_fails_broker(
    factory: async_sessionmaker[AsyncSession],
    connected_device: AckSocket,
) -> None:
    from agent.agents.adapters.host import AgentRunFailedError

    task_id, _ = await _seed_run(factory, run_id="run_cloud_fail")
    future = agent_run_broker.register("run_cloud_fail", "mac_1", 5)
    try:
        await _handle_message(
            _failed_envelope("run_cloud_fail", "rid_fail_1", task_id=task_id),
            device_id="mac_1",
        )
        with pytest.raises(AgentRunFailedError) as exc_info:
            await asyncio.wait_for(future, timeout=2)
        assert exc_info.value.payload["result_id"] == "rid_fail_1"
    finally:
        agent_run_broker.forget("run_cloud_fail")

    receipt = await _receipt(factory, "rid_fail_1")
    assert receipt is not None
    assert receipt.status == "failed"
    assert receipt.message_type == MessageType.AGENT_FAILED.value
    assert len(_acks(connected_device)) == 1


async def test_duplicate_result_is_idempotent_and_acked_again(
    factory: async_sessionmaker[AsyncSession],
    connected_device: AckSocket,
) -> None:
    """ACK 丢失后执行器重发同一 result_id：只有一条回执，重复次数累加，再次 ACK。"""
    task_id, _ = await _seed_run(factory, run_id="run_dup")
    future = agent_run_broker.register("run_dup", "mac_1", 5)
    try:
        envelope = _completed_envelope("run_dup", "rid_dup", task_id=task_id)
        await _handle_message(envelope, device_id="mac_1")
        await asyncio.wait_for(future, timeout=2)
        # 第二次投递（模拟 ACK 丢了、执行器重连补传）
        await _handle_message(envelope, device_id="mac_1")
    finally:
        agent_run_broker.forget("run_dup")

    assert await _count(factory, AgentResultReceipt) == 1
    receipt = await _receipt(factory, "rid_dup")
    assert receipt is not None
    assert receipt.duplicate_count == 1  # 共 2 次投递：首次建档 + 1 次重复
    assert receipt.last_duplicate_at is not None
    assert len(_acks(connected_device)) == 2


async def test_same_result_id_conflicting_payload_rejected(
    factory: async_sessionmaker[AsyncSession],
    connected_device: AckSocket,
) -> None:
    task_id, _ = await _seed_run(factory, run_id="run_conflict_payload")
    future = agent_run_broker.register("run_conflict_payload", "mac_1", 5)
    try:
        await _handle_message(
            _completed_envelope(
                "run_conflict_payload",
                "rid_conflict",
                task_id=task_id,
                output="第一次的产出",
            ),
            device_id="mac_1",
        )
        await asyncio.wait_for(future, timeout=2)
        acks_after_first = len(_acks(connected_device))

        await _handle_message(
            _completed_envelope(
                "run_conflict_payload",
                "rid_conflict",
                task_id=task_id,
                output="被篡改的产出",
            ),
            device_id="mac_1",
        )
    finally:
        agent_run_broker.forget("run_conflict_payload")

    receipt = await _receipt(factory, "rid_conflict")
    assert receipt is not None
    assert receipt.payload["output"] == "第一次的产出"
    assert receipt.duplicate_count == 0
    # 冲突结果不 ACK
    assert len(_acks(connected_device)) == acks_after_first


async def test_same_run_conflicting_terminal_result_rejected(
    factory: async_sessionmaker[AsyncSession],
    connected_device: AckSocket,
) -> None:
    """同一 run 不允许第二个不同的终态结果。"""
    task_id, _ = await _seed_run(factory, run_id="run_conflict_run")
    future = agent_run_broker.register("run_conflict_run", "mac_1", 5)
    try:
        await _handle_message(
            _completed_envelope("run_conflict_run", "rid_first", task_id=task_id),
            device_id="mac_1",
        )
        await asyncio.wait_for(future, timeout=2)
        acks_after_first = len(_acks(connected_device))

        await _handle_message(
            _failed_envelope("run_conflict_run", "rid_second", task_id=task_id),
            device_id="mac_1",
        )
    finally:
        agent_run_broker.forget("run_conflict_run")

    assert await _count(factory, AgentResultReceipt) == 1
    assert await _receipt(factory, "rid_first") is not None
    assert await _receipt(factory, "rid_second") is None
    assert len(_acks(connected_device)) == acks_after_first


async def test_commit_failure_sends_no_ack_and_does_not_settle_broker(
    factory: async_sessionmaker[AsyncSession],
    connected_device: AckSocket,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回执事务失败：不 ACK、不结算 broker，执行器会重试。"""
    task_id, _ = await _seed_run(factory, run_id="run_commit_fail")

    async def broken_accept(**_kwargs: Any) -> Any:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(result_receipt_service, "accept_terminal_result", broken_accept)
    future = agent_run_broker.register("run_commit_fail", "mac_1", 5)
    try:
        await _handle_message(
            _completed_envelope("run_commit_fail", "rid_commit_fail", task_id=task_id),
            device_id="mac_1",
        )
        await asyncio.sleep(0.05)
        assert not future.done()
    finally:
        agent_run_broker.forget("run_commit_fail")
    assert _acks(connected_device) == []
    assert await _receipt(factory, "rid_commit_fail") is None


async def test_result_from_wrong_device_rejected(
    factory: async_sessionmaker[AsyncSession],
    connected_device: AckSocket,
) -> None:
    """来源设备不是被指派设备：拒绝、不建回执、不 ACK、不结算。"""
    task_id, _ = await _seed_run(factory, run_id="run_wrong_device")
    future = agent_run_broker.register("run_wrong_device", "mac_1", 5)
    try:
        await _handle_message(
            _completed_envelope(
                "run_wrong_device", "rid_wrong", task_id=task_id, device_id="mac_evil"
            ),
            device_id="mac_evil",
        )
        await asyncio.sleep(0.05)
        assert not future.done()
    finally:
        agent_run_broker.forget("run_wrong_device")

    assert await _receipt(factory, "rid_wrong") is None
    assert _acks(connected_device) == []


async def test_wrong_device_rejected_without_broker_waiter_using_run_assignment(
    factory: async_sessionmaker[AsyncSession],
    connected_device: AckSocket,
) -> None:
    """云端重启后 broker 等待者不在：仍用 agent_runs.device_id 拒绝冒充设备。"""
    task_id, _ = await _seed_run(factory, run_id="run_wrong_after_restart")
    await _handle_message(
        _completed_envelope(
            "run_wrong_after_restart",
            "rid_wrong_restart",
            task_id=task_id,
            device_id="mac_evil",
        ),
        device_id="mac_evil",
    )
    assert await _receipt(factory, "rid_wrong_restart") is None
    assert _acks(connected_device) == []
    async with factory() as session:
        run = await session.get(AgentRun, "run_wrong_after_restart")
    assert run is not None and run.status == "running"  # 业务未被错误结算


async def test_receipt_recoverable_when_broker_waiter_absent(
    factory: async_sessionmaker[AsyncSession],
    connected_device: AckSocket,
) -> None:
    """云端重启（无 broker 等待者）：回执落库、ACK，并通过既有收尾路径更新 run/subtask。"""
    task_id, subtask_id = await _seed_run(factory, run_id="run_recover", stale=True)

    await _handle_message(
        _completed_envelope("run_recover", "rid_recover", task_id=task_id),
        device_id="mac_1",
    )

    async with factory() as session:
        run = await session.get(AgentRun, "run_recover")
        subtask = await session.get(Subtask, subtask_id)
        task = await session.get(Task, task_id)
        audit_count = int(
            await session.scalar(
                select(func.count())
                .select_from(ExecutionLog)
                .where(
                    ExecutionLog.kind == "agent_run", ExecutionLog.task_id == task_id
                )
            )
            or 0
        )
    assert run is not None and run.status == "completed"
    assert run.finished_at is not None
    assert run.output and "已完成" in run.output
    assert subtask is not None and subtask.status == "completed"
    assert (
        task is not None and task.status == "running"
    )  # 任务收口交给恢复轮询，不直接判成功
    assert audit_count == 1

    receipt = await _receipt(factory, "rid_recover")
    assert receipt is not None
    assert receipt.reconciled_at is not None
    assert len(_acks(connected_device)) == 1

    # 重复投递：不新增回执、不重复写审计/状态迁移
    await _handle_message(
        _completed_envelope("run_recover", "rid_recover", task_id=task_id),
        device_id="mac_1",
    )
    async with factory() as session:
        audit_count_after = int(
            await session.scalar(
                select(func.count())
                .select_from(ExecutionLog)
                .where(
                    ExecutionLog.kind == "agent_run", ExecutionLog.task_id == task_id
                )
            )
            or 0
        )
    assert audit_count_after == 1
    receipt_after = await _receipt(factory, "rid_recover")
    assert receipt_after is not None and receipt_after.duplicate_count == 1
    assert len(_acks(connected_device)) == 2


async def test_recovery_does_not_override_terminal_run_state(
    factory: async_sessionmaker[AsyncSession],
    connected_device: AckSocket,
) -> None:
    """run 已因超时/取消收尾：与历史终态冲突的迟到结果必须拒绝。

    F6 语义：历史终态（无 Receipt）由超时路径写入，迟到的不同内容结果一律
    永久拒绝——不建 Receipt、不 ACK、不覆盖历史终态，只回 agent.result_rejected。
    """
    task_id, subtask_id = await _seed_run(
        factory,
        run_id="run_timeout",
        run_status="timeout",
        subtask_status="timeout",
        task_status="partial",
    )
    envelope = _completed_envelope("run_timeout", "rid_late", task_id=task_id)
    await _handle_message(envelope, device_id="mac_1")
    async with factory() as session:
        run = await session.get(AgentRun, "run_timeout")
        subtask = await session.get(Subtask, subtask_id)
    assert run is not None and run.status == "timeout"
    assert run.output in (None, "")
    assert run.error is None
    assert run.exit_code is None
    assert subtask is not None and subtask.status == "timeout"
    # 不创建 Receipt、不 ACK
    assert await _receipt(factory, "rid_late") is None
    assert await _count(factory, AgentResultReceipt) == 0
    assert _acks(connected_device) == []
    # 明确拒绝并给出原因（执行端据此转入死信区）
    rejections = _rejections(connected_device)
    assert len(rejections) == 1
    assert rejections[0]["payload"]["result_id"] == "rid_late"
    assert "历史终态" in rejections[0]["payload"]["reason"]

    # 重复投递同一冲突结果：仍然拒绝，依然不建 Receipt、不覆盖终态
    await _handle_message(envelope, device_id="mac_1")
    assert await _receipt(factory, "rid_late") is None
    assert await _count(factory, AgentResultReceipt) == 0
    assert _acks(connected_device) == []
    assert len(_rejections(connected_device)) == 2
    async with factory() as session:
        run_after = await session.get(AgentRun, "run_timeout")
        subtask_after = await session.get(Subtask, subtask_id)
    assert run_after is not None and run_after.status == "timeout"
    assert run_after.output in (None, "")
    assert run_after.error is None
    assert subtask_after is not None and subtask_after.status == "timeout"


async def test_pending_receipt_reconciler_applies_after_restart(
    factory: async_sessionmaker[AsyncSession],
    connected_device: AckSocket,
) -> None:
    """回执已提交但业务未收尾（模拟进程在 commit 后崩溃）：对账轮恢复业务。"""
    task_id, subtask_id = await _seed_run(factory, run_id="run_pending_rec")
    service = ResultReceiptService(factory)
    decision = await service.accept_terminal_result(
        result_id="rid_pending",
        run_id="run_pending_rec",
        task_id=task_id,
        subtask_id=None,
        agent_id=None,
        device_id="mac_1",
        status="completed",
        message_type=MessageType.AGENT_COMPLETED.value,
        payload={
            "run_id": "run_pending_rec",
            "result_id": "rid_pending",
            "output": GOOD_OUTPUT,
            "exit_code": 0,
            "meta": {"stopped": True},
        },
    )
    assert decision.accepted
    receipt = await _receipt(factory, "rid_pending")
    assert receipt is not None and receipt.reconciled_at is None

    done = await reconcile_pending_receipts(factory)
    assert done == 1
    async with factory() as session:
        run = await session.get(AgentRun, "run_pending_rec")
        subtask = await session.get(Subtask, subtask_id)
    assert run is not None and run.status == "completed"
    assert subtask is not None and subtask.status == "completed"
    receipt = await _receipt(factory, "rid_pending")
    assert receipt is not None and receipt.reconciled_at is not None

    # 再跑一轮：不会重复处理
    assert await reconcile_pending_receipts(factory) == 0
    stats = await ResultReceiptService(factory).stats()
    assert stats["total"] == 1
    assert stats["awaiting_reconciliation"] == 0
    assert stats["duplicates"] == 0


async def test_task_reconciler_applies_receipt_before_requeue(
    factory: async_sessionmaker[AsyncSession],
    connected_device: AckSocket,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """恢复轮询先消费回执，再重排中断任务：已完成子任务不被判失败后重跑。"""
    from agent.services.task_reconciler import TaskReconciler

    task_id, subtask_id = await _seed_run(factory, run_id="run_reconciler", stale=True)
    service = ResultReceiptService(factory)
    await service.accept_terminal_result(
        result_id="rid_reconciler",
        run_id="run_reconciler",
        task_id=task_id,
        subtask_id=None,
        agent_id=None,
        device_id="mac_1",
        status="completed",
        message_type=MessageType.AGENT_COMPLETED.value,
        payload={
            "run_id": "run_reconciler",
            "result_id": "rid_reconciler",
            "output": GOOD_OUTPUT,
            "exit_code": 0,
            "meta": {"stopped": True},
        },
    )
    spawned: list[str] = []
    monkeypatch.setattr(
        "agent.services.dispatcher.dispatcher.spawn_orchestrated",
        lambda tid: spawned.append(tid),
    )
    reconciler = TaskReconciler(session_factory=factory)
    recovered = await reconciler.run_once()

    async with factory() as session:
        run = await session.get(AgentRun, "run_reconciler")
        subtask = await session.get(Subtask, subtask_id)
        task = await session.get(Task, task_id)
    assert run is not None and run.status == "completed"
    assert subtask is not None and subtask.status == "completed"
    assert task is not None and task.status == "approved"
    assert task_id in recovered
    assert task_id in spawned


async def test_executor_lost_ack_replay_is_deduped_by_cloud(
    factory: async_sessionmaker[AsyncSession],
    connected_device: AckSocket,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """端到端：执行器发送成功但 ACK 丢失 → 补传同一 result_id → 云端幂等并再次 ACK。"""
    from types import SimpleNamespace

    from agent.executor.client import ExecutorClient
    from agent.executor.result_outbox import AgentTerminalResultOutbox

    task_id, _ = await _seed_run(factory, run_id="run_e2e")
    future = agent_run_broker.register("run_e2e", "mac_1", 5)

    spool_path = tmp_path / "executor.sqlite3"
    settings = SimpleNamespace(
        idempotency_db_path=spool_path,
        executor_ws_url="ws://127.0.0.1:8765/ws/executor",
        device_token=None,
    )
    monkeypatch.setattr("agent.executor.client.get_settings", lambda: settings)
    monkeypatch.setattr("agent.executor.host_runner.get_settings", lambda: settings)
    client = ExecutorClient(
        url="ws://127.0.0.1:8765/ws/executor", token="t", device_id="mac_1"
    )
    outbox = AgentTerminalResultOutbox(spool_path)
    record = outbox.enqueue(
        run_id="run_e2e",
        task_id=task_id,
        agent_id="claude_code",
        subtask_id="sub_run_e2e",
        status="completed",
        payload={
            "run_id": "run_e2e",
            "output": GOOD_OUTPUT,
            "exit_code": 0,
            "meta": {"stopped": True},
            "artifacts": [],
        },
    )

    class CaptureWS:
        def __init__(self) -> None:
            self.sent: list[dict[str, Any]] = []

        async def send(self, raw: str) -> None:
            self.sent.append(json.loads(raw))

    ws = CaptureWS()
    try:
        # 第一次发送（云端收到、回执落库、ACK 已发出但执行器「丢」了 ACK）
        await client._flush_pending_results(ws)
        assert len(ws.sent) == 1
        first = ws.sent[0]
        assert first["payload"]["result_id"] == record["result_id"]
        await _handle_message(WsEnvelope.parse(first), device_id="mac_1")
        await asyncio.wait_for(future, timeout=2)
        # 执行器没收到 ACK：本地记录仍在
        assert outbox.count() == 1
        assert len(_acks(connected_device)) == 1

        # 重连后补传同一 result_id
        outbox.reset_inflight()
        await client._flush_pending_results(ws)
        assert len(ws.sent) == 2
        assert ws.sent[1]["payload"]["result_id"] == record["result_id"]
        await _handle_message(WsEnvelope.parse(ws.sent[1]), device_id="mac_1")
    finally:
        agent_run_broker.forget("run_e2e")

    assert await _count(factory, AgentResultReceipt) == 1
    receipt = await _receipt(factory, record["result_id"])
    assert receipt is not None and receipt.duplicate_count == 1
    assert len(_acks(connected_device)) == 2

    # 执行器收到最后一次 ACK 后删除本地 outbox 记录
    ack_message = _acks(connected_device)[-1]
    await client._on_message(ws, json.dumps(ack_message))
    assert outbox.count() == 0
