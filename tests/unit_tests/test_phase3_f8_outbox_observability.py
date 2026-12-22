"""F8 独立验收（单元侧）：Outbox 可观测性与异常日志。

验收点（对应任务书 F8 的第 1–3、8–10 项）：
    1. Mac 注册时上报 Outbox 指标；
    2. Mac 心跳持续更新 Outbox 指标；
    3. 云端 DeviceConnection 正确更新指标；
    8. 旧执行端未上报指标时必须显示 unavailable，不能伪装成零积压；
    9. 本地读取 Outbox 指标失败不能终止心跳任务；
    10. 日志、取消、恢复、Receipt 标记失败必须保留异常栈和关联 ID。

`/health` 的汇总/逐设备字段在 `tests/integration_tests/test_phase3_f8_health_outbox.py`。
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.websockets import WebSocketDisconnect

from agent.api.routes import ws as ws_module
from agent.executor.client import ExecutorClient
from agent.schemas.enums import MessageType
from agent.schemas.messages import DeviceRegisterPayload
from agent.services.registry import DeviceConnection, registry

pytestmark = pytest.mark.anyio


class FakeUpstream:
    """假云端 WebSocket：记录执行端上行消息。"""

    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.sent: list[dict[str, Any]] = []

    async def send(self, raw: str) -> None:
        if self.fail:
            raise ConnectionError("websocket closed")
        self.sent.append(json.loads(raw))

    def __aiter__(self) -> "FakeUpstream":
        return self

    async def __anext__(self) -> Any:
        raise StopAsyncIteration


class FakeUpstreamContext:
    """ws_connect 的异步上下文管理器替身（连接后没有任何下行消息）。"""

    def __init__(self, ws: FakeUpstream) -> None:
        self.ws = ws

    async def __aenter__(self) -> FakeUpstream:
        return self.ws

    async def __aexit__(self, *exc: Any) -> bool:
        return False


def _make_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ExecutorClient:
    settings = SimpleNamespace(
        idempotency_db_path=tmp_path / "executor.sqlite3",
        executor_ws_url="ws://127.0.0.1:8765/ws/executor",
        device_token=None,
    )
    monkeypatch.setattr("agent.executor.client.get_settings", lambda: settings)
    monkeypatch.setattr("agent.executor.host_runner.get_settings", lambda: settings)
    return ExecutorClient(
        url="ws://127.0.0.1:8765/ws/executor",
        token="test-token",
        device_id="device_f8",
    )


def _enqueue(client: ExecutorClient, run_id: str, status: str = "completed") -> dict[str, Any]:
    return client._host_runner._result_outbox.enqueue(
        run_id=run_id,
        task_id=f"task_{run_id}",
        agent_id="claude_code",
        subtask_id=None,
        status=status,
        payload={
            "run_id": run_id,
            "output": "done",
            "exit_code": 0,
            "meta": {"stopped": True},
        },
        error=None if status == "completed" else "boom",
    )


async def _cancel(task: asyncio.Task[Any]) -> None:
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


# ---------------------------------------------------------------- 1. 注册上报


async def test_f8_register_payload_reports_outbox_metrics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _make_client(tmp_path, monkeypatch)
    pending = _enqueue(client, "run_f8_pending")
    dead = _enqueue(client, "run_f8_dead")
    client._host_runner.reject_result(dead["result_id"], "永久拒绝")
    upstream = FakeUpstream()
    monkeypatch.setattr(
        "agent.executor.client.ws_connect",
        lambda *args, **kwargs: FakeUpstreamContext(upstream),
    )

    await client._connect_once()

    assert upstream.sent, "注册消息必须发出"
    register = upstream.sent[0]
    assert register["type"] == MessageType.DEVICE_REGISTER.value
    stats = register["payload"]["result_outbox_stats"]
    assert stats["available"] is True
    assert stats["pending_results"] == 1
    assert stats["dead_letter_results"] == 1
    assert stats["delivery_attempts"] == 0
    assert stats["oldest_pending_age_seconds"] is not None
    assert pending["result_id"] != dead["result_id"]


async def test_f8_register_reports_unavailable_when_metrics_read_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _make_client(tmp_path, monkeypatch)

    def broken_stats() -> dict[str, Any]:
        raise RuntimeError("sqlite outbox corrupted")

    monkeypatch.setattr(client._host_runner, "result_outbox_stats", broken_stats)
    upstream = FakeUpstream()
    monkeypatch.setattr(
        "agent.executor.client.ws_connect",
        lambda *args, **kwargs: FakeUpstreamContext(upstream),
    )

    await client._connect_once()
    register = upstream.sent[0]
    assert register["payload"]["result_outbox_stats"] == {"available": False}


# ---------------------------------------------------------------- 2. 心跳上报


async def test_f8_heartbeat_continuously_reports_and_updates_metrics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _make_client(tmp_path, monkeypatch)
    monkeypatch.setattr("agent.executor.client.HEARTBEAT_SECONDS", 0.01)
    ws = FakeUpstream()
    first = _enqueue(client, "run_f8_hb_1")
    task = asyncio.create_task(client._heartbeat_loop(ws))
    try:
        await asyncio.sleep(0.06)
        assert len(ws.sent) >= 2
        # 心跳持续更新：新增记录后下一次心跳应反映最新指标
        _enqueue(client, "run_f8_hb_2")
        client._host_runner.reject_result(first["result_id"], "永久拒绝")
        await asyncio.sleep(0.06)
    finally:
        await _cancel(task)

    heartbeats = [m for m in ws.sent if m["type"] == MessageType.DEVICE_HEARTBEAT.value]
    assert len(heartbeats) >= 3
    last_stats = heartbeats[-1]["payload"]["result_outbox_stats"]
    assert last_stats["pending_results"] == 1
    assert last_stats["dead_letter_results"] == 1
    assert last_stats["oldest_pending_age_seconds"] is not None
    assert heartbeats[0]["payload"]["result_outbox_stats"]["pending_results"] == 1
    assert heartbeats[0]["payload"]["result_outbox_stats"]["dead_letter_results"] == 0


async def test_f8_heartbeat_survives_metrics_read_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """任务书第 9 条：本地读取 Outbox 指标失败不能终止心跳任务。"""
    client = _make_client(tmp_path, monkeypatch)
    monkeypatch.setattr("agent.executor.client.HEARTBEAT_SECONDS", 0.01)
    calls = {"n": 0}

    def flaky_stats() -> dict[str, Any]:
        calls["n"] += 1
        if calls["n"] <= 2:
            raise RuntimeError("outbox metrics temporarily unavailable")
        return {"pending_results": 0, "dead_letter_results": 0, "delivery_attempts": 0}

    monkeypatch.setattr(client._host_runner, "result_outbox_stats", flaky_stats)
    ws = FakeUpstream()
    task = asyncio.create_task(client._heartbeat_loop(ws))
    try:
        await asyncio.sleep(0.12)
        still_running = not task.done()
        sent = list(ws.sent)
    finally:
        await _cancel(task)

    assert still_running, "指标读取失败后心跳任务被终止"
    assert sent, "心跳任务应继续发送后续心跳"
    assert sent[-1]["payload"]["result_outbox_stats"]["pending_results"] == 0


# ---------------------------------------------------------------- 3. 云端连接状态


class GatewaySocket:
    """驱动真实 `executor_gateway` 的假 WebSocket：按脚本喂入上行消息。"""

    def __init__(self, messages: list[dict[str, Any]]) -> None:
        self.messages = list(messages)
        self.sent: list[dict[str, Any]] = []
        self.accepted = False

    async def accept(self) -> None:
        self.accepted = True

    async def receive_json(self) -> dict[str, Any]:
        if not self.messages:
            raise WebSocketDisconnect(code=1000)
        return self.messages.pop(0)

    async def send_json(self, data: Any) -> None:
        self.sent.append(json.loads(data) if isinstance(data, str) else data)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = (code, reason)


def _register_envelope(
    *, token: str, payload_extra: dict[str, Any] | None = None
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "device_id": "device_gw",
        "name": "gateway-test",
        "hostname": "gw-host",
        "platform": "macOS",
        "token": token,
        "capabilities": [],
        "agent_ids": ["claude_code"],
    }
    if payload_extra:
        payload.update(payload_extra)
    return {
        "type": MessageType.DEVICE_REGISTER.value,
        "device_id": "device_gw",
        "payload": payload,
    }


@pytest.fixture
def gateway_env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """屏蔽 gateway 的落库/健康探测副作用，只验证注册表与指标状态。"""
    captured: list[DeviceConnection] = []
    original_register = registry.register

    async def capturing_register(connection: DeviceConnection) -> None:
        captured.append(connection)
        await original_register(connection)

    async def noop(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(registry, "register", capturing_register)
    monkeypatch.setattr(ws_module, "_persist_device", noop)
    monkeypatch.setattr(ws_module, "_cancel_orphan_runs", noop)
    monkeypatch.setattr(ws_module, "_refresh_host_agents", noop)
    monkeypatch.setattr(
        ws_module, "get_session_factory", lambda: _broken_factory
    )
    yield {"captured": captured}
    registry._devices.pop("device_gw", None)


def _broken_factory() -> Any:
    raise RuntimeError("测试未初始化数据库")


async def test_f8_gateway_stores_register_and_heartbeat_metrics(
    gateway_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent.config.settings import get_settings

    token = get_settings().device_token.get_secret_value()
    register = _register_envelope(
        token=token,
        payload_extra={
            "result_outbox_stats": {
                "available": True,
                "pending_results": 2,
                "dead_letter_results": 1,
                "delivery_attempts": 5,
                "oldest_pending_age_seconds": 42.5,
            }
        },
    )
    heartbeat = {
        "type": MessageType.DEVICE_HEARTBEAT.value,
        "device_id": "device_gw",
        "payload": {
            "result_outbox_stats": {
                "available": True,
                "pending_results": 3,
                "dead_letter_results": 0,
                "delivery_attempts": 9,
                "oldest_pending_age_seconds": 12.0,
            }
        },
    }
    socket = GatewaySocket([register, heartbeat])
    await ws_module.executor_gateway(socket)

    assert socket.accepted
    assert len(gateway_env["captured"]) == 1
    connection = gateway_env["captured"][0]
    assert connection.result_outbox_stats == {
        "available": True,
        "pending_results": 3,
        "dead_letter_results": 0,
        "delivery_attempts": 9,
        "oldest_pending_age_seconds": 12.0,
    }
    # 注册回执已发出
    registered = [m for m in socket.sent if m["type"] == MessageType.DEVICE_REGISTERED.value]
    assert len(registered) == 1


async def test_f8_gateway_legacy_executor_marks_metrics_unavailable(
    gateway_env: dict[str, Any],
) -> None:
    """旧执行器注册消息不带 result_outbox_stats → 必须落成 unavailable。"""
    from agent.config.settings import get_settings

    token = get_settings().device_token.get_secret_value()
    socket = GatewaySocket([_register_envelope(token=token)])
    await ws_module.executor_gateway(socket)
    connection = gateway_env["captured"][0]
    assert connection.result_outbox_stats == {"available": False}


async def test_f8_gateway_heartbeat_without_stats_keeps_previous_metrics(
    gateway_env: dict[str, Any],
) -> None:
    from agent.config.settings import get_settings

    token = get_settings().device_token.get_secret_value()
    register = _register_envelope(
        token=token,
        payload_extra={
            "result_outbox_stats": {
                "available": True,
                "pending_results": 1,
                "dead_letter_results": 0,
                "delivery_attempts": 1,
                "oldest_pending_age_seconds": 5.0,
            }
        },
    )
    socket = GatewaySocket(
        [register, {"type": MessageType.DEVICE_HEARTBEAT.value, "device_id": "device_gw", "payload": {}}]
    )
    await ws_module.executor_gateway(socket)
    connection = gateway_env["captured"][0]
    assert connection.result_outbox_stats["pending_results"] == 1


# ---------------------------------------------------------------- 指标清洗


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({}, {"available": False}),
        ({"available": False}, {"available": False, "pending_results": 0, "dead_letter_results": 0, "delivery_attempts": 0, "oldest_pending_age_seconds": None}),
        (
            {
                "available": True,
                "pending_results": -5,
                "dead_letter_results": "x",
                "delivery_attempts": True,
                "oldest_pending_age_seconds": -1,
            },
            {
                "available": True,
                "pending_results": 0,
                "dead_letter_results": 0,
                "delivery_attempts": 0,
                "oldest_pending_age_seconds": None,
            },
        ),
        (
            {
                "available": True,
                "pending_results": 10**12,
                "dead_letter_results": 2,
                "delivery_attempts": 7,
                "oldest_pending_age_seconds": 99.5,
            },
            {
                "available": True,
                "pending_results": 2_147_483_647,
                "dead_letter_results": 2,
                "delivery_attempts": 7,
                "oldest_pending_age_seconds": 99.5,
            },
        ),
    ],
)
def test_f8_sanitize_outbox_stats(raw: dict[str, Any], expected: dict[str, Any]) -> None:
    assert ws_module._sanitize_result_outbox_stats(raw) == expected


# ---------------------------------------------------------------- 10. 异常日志


async def test_f8_retry_receipt_mark_failure_logs_trace_and_result_id(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from agent.services import retry_intents as retry_module

    class BrokenReceipts:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        async def mark_reconciled(self, *_args: Any, **_kwargs: Any) -> bool:
            raise RuntimeError("receipt table locked")

    monkeypatch.setattr(
        "agent.services.result_receipts.ResultReceiptService", BrokenReceipts
    )
    with caplog.at_level(logging.WARNING, logger="agent.services.retry_intents"):
        await retry_module._mark_receipt(None, "rid_log_trace", "作废原因")

    records = [r for r in caplog.records if "标记重试意图对应回执失败" in r.getMessage()]
    assert records, "必须记录警告日志"
    record = records[0]
    assert record.levelno == logging.WARNING
    assert "rid_log_trace" in record.getMessage()
    assert record.exc_info is not None, "必须保留异常栈"
    assert "receipt table locked" in record.getMessage()


async def test_f8_reconciler_loop_failure_keeps_traceback(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent.services import result_receipts as receipts_module
    from agent.services.task_reconciler import TaskReconciler

    async def broken_reconcile(*_args: Any, **_kwargs: Any) -> int:
        raise RuntimeError("reconciler boom")

    monkeypatch.setattr(receipts_module, "reconcile_pending_receipts", broken_reconcile)

    class BrokenIntents:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        async def reap_terminal(self) -> int:
            return 0

    monkeypatch.setattr(
        "agent.services.retry_intents.RetryIntentService", BrokenIntents
    )
    reconciler = TaskReconciler(session_factory=_raising_factory)
    with caplog.at_level(logging.ERROR, logger="agent.services.task_reconciler"):
        # run_once 在失败后仍会尝试扫任务；没有库时后续查询会抛异常 → 只关心这条日志
        try:
            await reconciler.run_once()
        except Exception:
            pass
    records = [r for r in caplog.records if "终态结果回执恢复对账失败" in r.getMessage()]
    assert records, "回执对账失败必须记录异常日志"
    assert records[0].exc_info is not None
    assert "reconciler boom" in records[0].getMessage()


def _raising_factory() -> Any:
    raise RuntimeError("测试未初始化数据库")


async def test_f8_watchdog_cancel_failure_logs_trace_with_run_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """看门狗取消失败：日志保留异常栈与 task/run 关联 ID，且仍继续超时收尾。"""
    from datetime import timedelta

    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from agent.core.utils import utcnow
    from agent.db.models import AgentRun, Base, Subtask, Task
    from agent.services import monitor as monitor_module
    from agent.services.task_service import TaskService

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'watchdog.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            session.add(
                Task(
                    id="task_wd",
                    conversation_id="conv_wd",
                    user_id="owner",
                    user_input="x",
                    title="watchdog",
                    orchestrator_mode="agents",
                    status="running",
                )
            )
            session.add(
                Subtask(
                    id="sub_wd",
                    task_id="task_wd",
                    seq=1,
                    title="s",
                    capability="code_analysis",
                    status="running",
                    assigned_agent_id="agent_wd",
                    started_at=utcnow() - timedelta(seconds=120),
                )
            )
            session.add(
                AgentRun(
                    id="run_wd",
                    task_id="task_wd",
                    subtask_id="sub_wd",
                    agent_id="agent_wd",
                    attempt=1,
                    status="running",
                    meta={},
                    idempotency_key="sub_wd:1",
                )
            )
            await session.commit()

        monkeypatch.setattr(monitor_module, "get_session_factory", lambda: factory)

        async def broken_cancel(run_id: str) -> None:
            raise RuntimeError("adapter cancel exploded")

        with caplog.at_level(logging.ERROR, logger="agent.services.monitor"):
            watcher = asyncio.create_task(
                monitor_module.watchdog(
                    "task_wd", 0.05, subtask_id="sub_wd", cancel=broken_cancel
                )
            )
            try:
                for _ in range(100):
                    async with factory() as session:
                        run = (
                            await session.scalars(
                                select(AgentRun).where(AgentRun.id == "run_wd")
                            )
                        ).one()
                    if run.status != "running":
                        break
                    await asyncio.sleep(0.02)
            finally:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)

        records = [r for r in caplog.records if "超时看门狗取消 Agent 进程失败" in r.getMessage()]
        assert records, "取消失败必须记录异常日志"
        record = records[0]
        assert record.exc_info is not None
        assert "task=task_wd" in record.getMessage()
        assert "run=run_wd" in record.getMessage()
        assert "adapter cancel exploded" in caplog.text
        async with factory() as session:
            run = await session.get(AgentRun, "run_wd")
            subtask = await session.get(Subtask, "sub_wd")
        assert run is not None and run.status == "timeout"
        assert subtask is not None and subtask.status == "timeout"
        # 名额同步归零（TaskService.finish_run 只改库，这里只断言库值）
        async with factory() as session:
            service = TaskService(session)
            assert await service.get_task("task_wd") is not None
    finally:
        await engine.dispose()


def test_f8_device_register_payload_accepts_optional_stats() -> None:
    """旧执行器不带 result_outbox_stats 仍然合法（可选字段）。"""
    legacy = DeviceRegisterPayload.model_validate(
        {
            "device_id": "d1",
            "name": "n",
            "hostname": "h",
            "platform": "p",
        }
    )
    assert legacy.result_outbox_stats == {}
    with_stats = DeviceRegisterPayload.model_validate(
        {
            "device_id": "d1",
            "name": "n",
            "hostname": "h",
            "platform": "p",
            "result_outbox_stats": {"available": True, "pending_results": 1},
        }
    )
    assert with_stats.result_outbox_stats["pending_results"] == 1
