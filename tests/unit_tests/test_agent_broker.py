"""AgentRunBroker / HostAdapter / Host 侧运行器测试。

Broker 的注册、结算、超时、来源设备校验；HostAdapter 用假 WebSocket 走完整下发链路；
Host 侧 AgentHostRunner 用真实 fake_agent 子进程验证 agent.* 事件回传；云端 ws 路由直连 broker。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from agent.agents.adapters.host import (
    AgentRunBroker,
    AgentRunFailedError,
    HostAdapter,
    agent_run_broker,
)
from agent.agents.base import AgentRequest, AgentResult
from agent.agents.registry import AgentRecord
from agent.api.routes.ws import _agent_result_from_payload, _handle_message
from agent.config.settings import get_settings
from agent.executor.host_runner import AgentHostRunner
from agent.schemas.enums import AgentRunStatus, MessageType
from agent.schemas.messages import WsEnvelope
from agent.services.registry import DeviceConnection, registry

pytestmark = pytest.mark.anyio

FAKE_AGENT = Path(__file__).resolve().parents[1] / "fakes" / "fake_agent.py"


@pytest.fixture(autouse=True)
def _disable_db_route_persistence_for_adapter_unit_tests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HostAdapter 协议单测不测试 DB 持久化；生产路径另由集成测试覆盖。"""
    async def _noop_persist_run_device(
        self: HostAdapter, run_id: str, device_id: str
    ) -> None:
        return None

    monkeypatch.setattr(HostAdapter, "_persist_run_device", _noop_persist_run_device)


class FakeWebSocket:
    """只记录 sent 的假 WebSocket（满足 DeviceConnection 的 SupportsSend）。"""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_json(self, data: dict[str, Any]) -> None:
        self.sent.append(data)


async def _wait_until(predicate: Any, timeout: float = 3.0) -> None:
    """轮询等待条件成立。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            raise AssertionError("等待条件超时")
        await asyncio.sleep(0.01)


def _host_record(device_id: str) -> AgentRecord:
    """构造一个绑定到指定设备的 Host AgentRecord。"""
    return AgentRecord(
        id="mac_host",
        name="Mac Host",
        adapter_type="host",
        capabilities=["system_info"],
        config={"device_id": device_id},
        enabled=True,
        status="online",
        max_concurrency=1,
        timeout_seconds=10,
        last_health_at=None,
        last_error=None,
    )


def _request(run_id: str) -> AgentRequest:
    """构造一次 Host 运行请求。"""
    return AgentRequest(
        run_id=run_id,
        agent_id="mac_host",
        task_id="task_1",
        subtask_id="sub_1",
        prompt="检查本机",
        capability="system_info",
        working_directory=None,
        timeout_seconds=10,
        context={},
    )


# ---------------------------------------------------------------- broker 本体
async def test_broker_register_and_resolve() -> None:
    """注册后用正确设备结算，Future 拿到 payload。"""
    broker = AgentRunBroker()
    future = broker.register("run_ok", "mac_a", 5)

    assert broker.resolve(
        "run_ok", {"output": "完成", "meta": {"stopped": True}}, device_id="mac_a"
    ) is True
    assert await future == {"output": "完成", "meta": {"stopped": True}}
    assert broker.pending_count() == 0
    # 已结算，重复结算返回 False
    assert broker.resolve("run_ok", {"output": "重复"}, device_id="mac_a") is False


async def test_broker_device_mismatch_dropped() -> None:
    """来源设备不符：丢弃且保持等待，正确设备仍能结算。"""
    broker = AgentRunBroker()
    future = broker.register("run_mismatch", "mac_a", 5)

    assert broker.resolve("run_mismatch", {"output": "伪造"}, device_id="mac_b") is False
    assert not future.done()

    assert broker.resolve(
        "run_mismatch",
        {"output": "真的", "meta": {"stopped": True}},
        device_id="mac_a",
    ) is True
    assert await future == {"output": "真的", "meta": {"stopped": True}}


async def test_broker_timeout_keeps_device_for_cancel() -> None:
    """超时：等待者抛 TimeoutError，但 device_id 必须留着，否则取消指令发不出去。

    这条记录一直在等待表里，直到调用方拿到取消回执（或回执超时）后调 forget()。
    """
    broker = AgentRunBroker()
    future = broker.register("run_timeout", "mac_a", 0.05)

    with pytest.raises(asyncio.TimeoutError):
        await future

    # 关键：超时后仍能查到设备
    assert broker.device_for("run_timeout") == "mac_a"
    assert broker.pending_count() == 1

    # 迟到的完成结果不算数
    assert broker.resolve("run_timeout", {"output": "迟到"}, device_id="mac_a") is False
    broker.forget("run_timeout")
    assert broker.pending_count() == 0


async def test_broker_cancel_ack_requires_matching_device() -> None:
    """取消回执只认接活的那台设备；来源不符不结算。"""
    broker = AgentRunBroker()
    future = broker.register("run_ack", "mac_a", 5)
    ack = broker.begin_cancel("run_ack")
    assert ack is not None

    assert broker.resolve_cancel("run_ack", "mac_b", True) is False
    assert not ack.done()

    assert broker.resolve_cancel("run_ack", "mac_a", True) is True
    assert await ack is True
    # 回执到达后等待记录清理，run() 的 future 也被结算成 cancelled
    assert broker.pending_count() == 0
    assert (await future)["status"] == AgentRunStatus.CANCELLED.value


async def test_broker_fail_settles_with_payload() -> None:
    """agent.failed：等待者收到 AgentRunFailedError，payload 原样保留。"""
    broker = AgentRunBroker()
    future = broker.register("run_fail", "mac_a", 5)

    assert broker.fail(
        "run_fail",
        {"error": "炸了", "exit_code": 2, "meta": {"stopped": True}},
        device_id="mac_a"
    ) is True
    with pytest.raises(AgentRunFailedError) as excinfo:
        await future
    assert "炸了" in str(excinfo.value)
    assert excinfo.value.payload["exit_code"] == 2
    assert broker.pending_count() == 0


async def test_broker_records_run_heartbeats_monotonically() -> None:
    """Run 心跳只认原设备和递增序号，不结算 Future，也不改变设备在线状态。"""
    broker = AgentRunBroker()
    future = broker.register("run_heartbeat", "mac_a", 5)

    assert broker.record_heartbeat(
        "run_heartbeat", "mac_b", 1, 1.0, "wrong device"
    ) is False
    assert broker.record_heartbeat(
        "run_heartbeat", "mac_a", 1, 1.0, "starting"
    ) is True
    assert broker.record_heartbeat(
        "run_heartbeat", "mac_a", 1, 1.1, "duplicate"
    ) is False
    assert broker.record_heartbeat(
        "run_heartbeat", "mac_a", 2, 0.9, "elapsed moved backwards"
    ) is False
    assert broker.record_heartbeat(
        "run_heartbeat", "mac_a", 3, 3.0, "working"
    ) is True

    snapshot = broker.heartbeat_snapshot("run_heartbeat")
    assert snapshot["sequence"] == 3
    assert snapshot["elapsed_seconds"] == 3.0
    assert snapshot["progress_message"] == "working"
    assert snapshot["age_seconds"] is not None
    assert not future.done()
    broker.forget("run_heartbeat")


async def test_stale_run_heartbeat_does_not_settle_or_retry() -> None:
    """Run 心跳超时只标记 stale，不能把未知执行状态改成完成或允许重试。"""
    broker = AgentRunBroker(heartbeat_timeout_seconds=0.02)
    future = broker.register("run_stale_heartbeat", "mac_a", 5)

    await asyncio.sleep(0.04)
    snapshot = broker.heartbeat_snapshot("run_stale_heartbeat")
    assert snapshot["stale"] is True
    assert not future.done()

    # 恢复的心跳清除 stale 标记，且仍不结算 Future。
    assert broker.record_heartbeat(
        "run_stale_heartbeat", "mac_a", 1, 1.0, "still working"
    ) is True
    assert broker.heartbeat_snapshot("run_stale_heartbeat")["stale"] is False
    assert not future.done()

    await asyncio.sleep(0.04)
    assert broker.heartbeat_snapshot("run_stale_heartbeat")["stale"] is True
    assert not future.done()
    broker.forget("run_stale_heartbeat")


async def test_ws_route_records_agent_run_heartbeat() -> None:
    """WebSocket 的 Agent Run 心跳只更新对应 run，不冒充设备心跳。"""
    future = agent_run_broker.register("run_ws_heartbeat", "mac_ws_heartbeat", 5)
    await _handle_message(
        WsEnvelope(
            type=MessageType.AGENT_HEARTBEAT.value,
            device_id="mac_ws_heartbeat",
            payload={
                "run_id": "run_ws_heartbeat",
                "sequence": 1,
                "elapsed_seconds": 2.5,
                "progress_message": "正在分析",
            },
        ),
        device_id="mac_ws_heartbeat",
    )
    snapshot = agent_run_broker.heartbeat_snapshot("run_ws_heartbeat")
    assert snapshot["sequence"] == 1
    assert snapshot["elapsed_seconds"] == 2.5
    assert snapshot["progress_message"] == "正在分析"
    assert not future.done()
    agent_run_broker.forget("run_ws_heartbeat")


async def test_broker_push_event() -> None:
    """事件只转发给正确的设备，并触发 on_event。"""
    broker = AgentRunBroker()
    events: list[tuple[str, str]] = []
    broker.register(
        "run_event", "mac_a", 5, on_event=lambda kind, message: events.append((kind, message))
    )

    assert broker.push_event("run_event", "log", "开始", device_id="mac_b") is False
    assert broker.push_event("run_event", "log", "开始", device_id="mac_a") is True
    assert broker.push_event("run_event", "progress", "50%", device_id="mac_a") is True
    assert events == [("log", "开始"), ("progress", "50%")]
    broker.forget("run_event")


# ---------------------------------------------------------------- HostAdapter
async def test_host_adapter_roundtrip_with_fake_websocket(monkeypatch: Any) -> None:
    """HostAdapter 通过设备注册表下发 agent.run，并传播当前 W3C trace context。"""
    from agent.agents.adapters import host as host_adapter_module

    monkeypatch.setattr(
        host_adapter_module,
        "inject_trace_context",
        lambda: {
            "traceparent": "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01"
        },
    )
    device_id = "mac_broker_roundtrip"
    websocket = CancelAckWebSocket(device_id, stopped=True, reply=True)
    await registry.register(
        DeviceConnection(
            device_id=device_id,
            name="mac",
            hostname="test-mac",
            platform="macOS",
            websocket=websocket,
        )
    )
    try:
        events: list[tuple[str, str]] = []
        adapter = HostAdapter(_host_record(device_id))
        task = asyncio.create_task(
            adapter.run(_request("run_roundtrip"), on_event=lambda k, m: events.append((k, m)))
        )
        await _wait_until(lambda: bool(websocket.sent))

        sent = websocket.sent[0]
        assert sent["type"] == MessageType.AGENT_RUN.value
        assert sent["payload"]["run_id"] == "run_roundtrip"
        assert sent["payload"]["capability"] == "system_info"
        assert sent["payload"]["trace_context"]["traceparent"].startswith("00-")

        # 错误设备的事件与结算必须丢弃
        assert agent_run_broker.push_event(
            "run_roundtrip", "log", "伪造", device_id="mac_other"
        ) is False
        assert agent_run_broker.resolve(
            "run_roundtrip", {"output": "伪造"}, device_id="mac_other"
        ) is False
        assert not task.done()

        # 正确设备：事件回调 + 成功结算
        assert agent_run_broker.push_event(
            "run_roundtrip", "log", "正在执行", device_id=device_id
        ) is True
        assert agent_run_broker.resolve(
            "run_roundtrip",
            {
                "run_id": "run_roundtrip",
                "output": "完成",
                "exit_code": 0,
                "artifacts": ["notes.md"],
                "meta": {"cost": 0.01, "stopped": True},
            },
            device_id=device_id,
        ) is True

        result = await asyncio.wait_for(task, timeout=3)
        assert result.status == AgentRunStatus.COMPLETED
        assert result.output == "完成"
        assert result.artifacts == ["notes.md"]
        assert result.meta["cost"] == 0.01
        assert events == [("log", "正在执行")]
    finally:
        registry.unregister(device_id)


async def test_host_adapter_cancel_sends_agent_cancel() -> None:
    """cancel() 发 agent.cancel，并等待 Host 的 stopped=true 回执。"""
    device_id = "mac_broker_cancel"
    websocket = CancelAckWebSocket(device_id, stopped=True, reply=True)
    await registry.register(
        DeviceConnection(
            device_id=device_id,
            name="mac",
            hostname="test-mac",
            platform="macOS",
            websocket=websocket,
        )
    )
    try:
        adapter = HostAdapter(_host_record(device_id))
        task = asyncio.create_task(adapter.run(_request("run_host_cancel")))
        await _wait_until(lambda: bool(websocket.sent))

        await adapter.cancel("run_host_cancel")
        result = await asyncio.wait_for(task, timeout=3)

        assert result.status == AgentRunStatus.CANCELLED
        types = [item["type"] for item in websocket.sent]
        assert MessageType.AGENT_CANCEL.value in types
    finally:
        agent_run_broker.forget("run_host_cancel")
        registry.unregister(device_id)


class CancelAckWebSocket(FakeWebSocket):
    """收到 agent.cancel 就按 Host 的真实行为回一条 agent.cancelled。"""

    def __init__(self, device_id: str, stopped: bool = True, reply: bool = True) -> None:
        super().__init__()
        self.device_id = device_id
        self.stopped = stopped
        self.reply = reply

    async def send_json(self, data: dict[str, Any]) -> None:
        await super().send_json(data)
        if data.get("type") != MessageType.AGENT_CANCEL.value or not self.reply:
            return
        run_id = str((data.get("payload") or {}).get("run_id") or "")
        await _handle_message(
            WsEnvelope(
                type=MessageType.AGENT_CANCELLED.value,
                device_id=self.device_id,
                payload={"run_id": run_id, "stopped": self.stopped},
            ),
            device_id=self.device_id,
        )


async def _run_with_timeout(
    device_id: str, websocket: FakeWebSocket, run_id: str, timeout: float
) -> tuple[HostAdapter, asyncio.Task[Any]]:
    """注册设备并起一次短超时的 Host 运行。"""
    await registry.register(
        DeviceConnection(
            device_id=device_id,
            name="mac",
            hostname="test-mac",
            platform="macOS",
            websocket=websocket,
        )
    )
    adapter = HostAdapter(_host_record(device_id))
    request = AgentRequest(
        run_id=run_id,
        agent_id="mac_host",
        task_id="task_1",
        subtask_id="sub_1",
        prompt="检查本机",
        capability="system_info",
        working_directory=None,
        timeout_seconds=timeout,
        context={},
    )
    return adapter, asyncio.create_task(adapter.run(request))


async def test_host_adapter_timeout_sends_cancel_and_waits_ack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """超时：必须下发 agent.cancel 并拿到回执，结果标 cancel_confirmed=True。"""
    monkeypatch.setenv("CANCEL_ACK_TIMEOUT_SECONDS", "2")
    monkeypatch.setenv("HOST_TIMEOUT_SLACK_SECONDS", "1")
    get_settings.cache_clear()

    device_id = "mac_broker_ack"
    websocket = CancelAckWebSocket(device_id, stopped=True)
    adapter, task = await _run_with_timeout(device_id, websocket, "run_ack_timeout", 0.05)
    try:
        result = await asyncio.wait_for(task, timeout=5)

        assert result.status == AgentRunStatus.TIMEOUT
        assert result.cancel_confirmed is True
        assert "已确认停止" in (result.error or "")
        types = [item["type"] for item in websocket.sent]
        assert MessageType.AGENT_CANCEL.value in types
        # 回执到达后等待记录必须清理，不能泄漏
        assert agent_run_broker.pending_count() == 0
    finally:
        agent_run_broker.forget("run_ack_timeout")
        registry.unregister(device_id)
        get_settings.cache_clear()


async def test_host_adapter_timeout_without_ack_forbids_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """没有回执：结果标 cancel_confirmed=False，且调度器不许重试。"""
    monkeypatch.setenv("CANCEL_ACK_TIMEOUT_SECONDS", "1")
    monkeypatch.setenv("HOST_TIMEOUT_SLACK_SECONDS", "1")
    get_settings.cache_clear()

    device_id = "mac_broker_noack"
    websocket = CancelAckWebSocket(device_id, reply=False)
    adapter, task = await _run_with_timeout(device_id, websocket, "run_noack", 0.05)
    try:
        result = await asyncio.wait_for(task, timeout=5)

        assert result.status == AgentRunStatus.TIMEOUT
        assert result.cancel_confirmed is False
        assert "未确认停止" in (result.error or "")

        from agent.services.dispatcher import TaskDispatcher

        # 未确认停止 → 绝不重试（否则新旧两个 Agent 会同目录打架）
        assert TaskDispatcher._should_retry(result, attempt=1) is False
    finally:
        agent_run_broker.forget("run_noack")
        registry.unregister(device_id)
        get_settings.cache_clear()


async def test_host_adapter_skips_device_without_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """执行器没配置这个 Agent：不下发，直接失败并说清原因（别等 Mac 才报错）。"""
    device_id = "mac_broker_noagent"
    websocket = FakeWebSocket()
    await registry.register(
        DeviceConnection(
            device_id=device_id,
            name="mac",
            hostname="test-mac",
            platform="macOS",
            websocket=websocket,
            agent_ids=["hermes"],  # 只配了 hermes
        )
    )
    try:
        adapter = HostAdapter(_host_record(device_id))
        result = await adapter.run(_request("run_noagent"))

        assert result.status is AgentRunStatus.FAILED
        assert "mac_host" in (result.error or "")
        assert websocket.sent == []

        health = await adapter.health()
        assert health["ok"] is False
        assert health["status"] == "offline"
    finally:
        registry.unregister(device_id)


def test_result_payload_maps_host_stop_confirmation() -> None:
    """Host 自报 meta.stopped=True 的超时：云端要认成「已确认停止」。"""
    from agent.agents.adapters.host import _result_from_payload

    result = _result_from_payload(
        {"run_id": "r1", "error": "执行超时", "meta": {"stopped": True, "status": "timeout"}},
        default_status=AgentRunStatus.FAILED,
    )
    assert result.status is AgentRunStatus.TIMEOUT
    assert result.cancel_confirmed is True

    unknown = _result_from_payload(
        {"run_id": "r2", "error": "超时", "meta": {"status": "timeout"}},
        default_status=AgentRunStatus.FAILED,
    )
    assert unknown.cancel_confirmed is None

    # 子进程树未停止即使被包装成 FAILED，也必须禁止 Dispatcher 重试。
    from agent.agents.adapters.host import _result_from_payload

    unstopped = _result_from_payload(
        {
            "run_id": "r3",
            "error": "Agent 子进程组未停止",
            "meta": {"stopped": False, "status": "failed"},
        },
        default_status=AgentRunStatus.FAILED,
    )
    assert unstopped.status is AgentRunStatus.FAILED
    assert unstopped.cancel_confirmed is False
    from agent.services.dispatcher import TaskDispatcher

    assert TaskDispatcher._should_retry(unstopped, attempt=1) is False


async def test_ws_route_settles_broker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """云端 ws 路由先确认结果持久化，再把 agent.completed 交给 broker。"""
    async def _persist(**kwargs: Any) -> bool:
        return True

    acknowledgements: list[Any] = []

    async def _send_ack(device_id: str, envelope: Any) -> None:
        acknowledgements.append((device_id, envelope))

    monkeypatch.setattr("agent.api.routes.ws._persist_host_agent_result", _persist)
    monkeypatch.setattr("agent.api.routes.ws.registry.send", _send_ack)
    future = agent_run_broker.register("run_ws_ok", "mac_ws", 5)
    await _handle_message(
        WsEnvelope(
            type=MessageType.AGENT_COMPLETED.value,
            device_id="mac_ws",
            task_id="task_1",
            payload={"run_id": "run_ws_ok", "output": "云端收到"},
        ),
        device_id="mac_ws",
    )

    payload = await future
    assert payload["output"] == "云端收到"
    assert len(acknowledgements) == 1
    assert acknowledgements[0][0] == "mac_ws"
    assert acknowledgements[0][1].type == MessageType.AGENT_RESULT_ACK.value


async def test_ws_route_does_not_ack_unpersisted_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """数据库持久化失败或归属不符时，Broker 不结算且 Host 不收到 ACK。"""
    async def _not_persisted(**kwargs: Any) -> bool:
        return False

    acknowledgements: list[Any] = []

    async def _send_ack(device_id: str, envelope: Any) -> None:
        acknowledgements.append((device_id, envelope))

    monkeypatch.setattr(
        "agent.api.routes.ws._persist_host_agent_result", _not_persisted
    )
    monkeypatch.setattr("agent.api.routes.ws.registry.send", _send_ack)
    future = agent_run_broker.register("run_ws_unpersisted", "mac_ws", 5)

    await _handle_message(
        WsEnvelope(
            type=MessageType.AGENT_COMPLETED.value,
            device_id="mac_ws",
            task_id="task_1",
            payload={"run_id": "run_ws_unpersisted", "output": "不可 ACK"},
        ),
        device_id="mac_ws",
    )

    assert not future.done()
    assert acknowledgements == []
    agent_run_broker.forget("run_ws_unpersisted")


async def test_ws_route_drops_mismatched_connection() -> None:
    """消息自称设备与连接身份不符：ws 层直接丢弃，broker 不被结算。"""
    future = agent_run_broker.register("run_ws_bad", "mac_ws", 5)
    await _handle_message(
        WsEnvelope(
            type=MessageType.AGENT_COMPLETED.value,
            device_id="mac_other",
            task_id="task_1",
            payload={"run_id": "run_ws_bad", "output": "伪造"},
        ),
        device_id="mac_ws",
    )

    assert not future.done()
    agent_run_broker.forget("run_ws_bad")


async def test_ws_rejects_malformed_agent_completed_payload() -> None:
    """终态消息有未知字段时拒绝结算，不能让不兼容协议误报成功。"""
    future = agent_run_broker.register("run_ws_malformed", "mac_ws", 5)
    await _handle_message(
        WsEnvelope(
            type=MessageType.AGENT_COMPLETED.value,
            device_id="mac_ws",
            task_id="task_1",
            payload={
                "run_id": "run_ws_malformed",
                "output": "伪成功",
                "unreviewed_status": "completed",
            },
        ),
        device_id="mac_ws",
    )

    assert not future.done()
    agent_run_broker.forget("run_ws_malformed")


@pytest.mark.parametrize("status", ["pending", "running", "completed"])
def test_agent_failed_payload_cannot_claim_non_failure_status(status: str) -> None:
    """agent.failed 不能把成功态或非终态写入 AgentRun 并提前 ACK。"""
    result = _agent_result_from_payload(
        MessageType.AGENT_FAILED.value,
        {"run_id": "run_bad_status", "error": "bad status", "meta": {"status": status}},
    )
    assert result.status is AgentRunStatus.FAILED


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("failed", AgentRunStatus.FAILED),
        ("timeout", AgentRunStatus.TIMEOUT),
        ("cancelled", AgentRunStatus.CANCELLED),
    ],
)
def test_agent_failed_payload_preserves_only_valid_failure_states(
    status: str, expected: AgentRunStatus
) -> None:
    """agent.failed 保留真实失败终态，但绝不允许成功态冒充失败帧。"""
    result = _agent_result_from_payload(
        MessageType.AGENT_FAILED.value,
        {"run_id": "run_valid_failure", "error": "failed", "meta": {"status": status}},
    )
    assert result.status is expected


async def test_ws_rejects_agent_cancelled_without_boolean_stop_confirmation() -> None:
    """取消回执 stopped 必须是布尔值，不能接受字符串等模糊值。"""
    future = agent_run_broker.register("run_ws_bad_cancel", "mac_ws", 5)
    ack = agent_run_broker.begin_cancel("run_ws_bad_cancel")
    assert ack is not None

    await _handle_message(
        WsEnvelope(
            type=MessageType.AGENT_CANCELLED.value,
            device_id="mac_ws",
            payload={"run_id": "run_ws_bad_cancel", "stopped": "false"},
        ),
        device_id="mac_ws",
    )

    assert not ack.done()
    assert not future.done()
    agent_run_broker.forget("run_ws_bad_cancel")


# ---------------------------------------------------------------- Host 侧运行器
async def test_host_runner_real_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Host 侧：真实子进程跑完后回传 agent.started + agent.completed。"""
    FAKE_AGENT.chmod(0o755)
    monkeypatch.setattr(
        "agent.agents.adapters.cli.get_settings",
        lambda: SimpleNamespace(
            agent_allowed_binaries_list=[Path(sys.executable).name]
        ),
    )
    config_path = tmp_path / "agents.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "agents": [
                    {
                        "id": "fake_cli",
                        "name": "假 CLI",
                        "adapter_type": "cli",
                        "capabilities": ["general_task"],
                        "config": {
                            "command": [
                                sys.executable,
                                str(FAKE_AGENT),
                                "--lines",
                                "2",
                                "--prompt",
                                "{prompt}",
                            ]
                        },
                        "timeout_seconds": 10,
                    }
                ]
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )

    sent: list[tuple[str, str | None, dict[str, Any]]] = []

    async def send(
        message_type: MessageType, task_id: str | None, payload: dict[str, Any]
    ) -> None:
        sent.append((message_type.value, task_id, payload))

    runner = AgentHostRunner(spool_path=tmp_path / "agent-log-spool.sqlite3")
    await runner.handle_run(
        send,
        {
            "run_id": "run_host_runner",
            "agent_id": "fake_cli",
            "task_id": "task_1",
            "subtask_id": "sub_1",
            "prompt": "干活",
            "capability": "general_task",
            "timeout_seconds": 10,
            "context": {},
        },
        config_path=config_path,
    )

    assert sent[0][0] == MessageType.AGENT_STARTED.value
    assert sent[-1][0] == MessageType.AGENT_COMPLETED.value
    assert "干活" in sent[-1][2]["output"]
    assert sent[-1][2]["run_id"] == "run_host_runner"
    log_events = [
        item for item in sent if item[0] == MessageType.AGENT_LOG.value
    ]
    assert len(log_events) == 2
    assert all(item[2]["run_id"] == "run_host_runner" for item in log_events)
    assert all(item[2]["subtask_id"] == "sub_1" for item in log_events)
    assert all(item[2]["agent_id"] == "fake_cli" for item in log_events)
    assert "[stdout]" in log_events[0][2]["message"]
    pending = runner.pending_logs()
    assert len(pending) == 2
    assert {item["log_id"] for item in pending} == {
        item[2]["log_id"] for item in log_events
    }
    assert all(item["run_id"] == "run_host_runner" for item in pending)
    pending_results = runner.pending_results(retry_after_seconds=0)
    assert len(pending_results) == 1
    assert pending_results[0]["run_id"] == "run_host_runner"
    assert pending_results[0]["message_type"] == MessageType.AGENT_COMPLETED.value
    assert pending_results[0]["payload"]["output"] == sent[-1][2]["output"]


async def test_host_runner_emits_run_heartbeats_and_stops_them_on_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """长运行期间发送独立 Run 心跳，完成后停止心跳任务。"""
    from agent.executor import host_runner as host_runner_module

    monkeypatch.setattr(host_runner_module, "AGENT_RUN_HEARTBEAT_INTERVAL_SECONDS", 0.01)
    config_path = tmp_path / "heartbeat-agents.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "agents": [
                    {
                        "id": "fake_heartbeat",
                        "name": "Heartbeat fake",
                        "adapter_type": "cli",
                        "capabilities": ["general_task"],
                        "config": {"command": [sys.executable, "-c", "pass"]},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    class SlowAdapter:
        async def run(self, request: Any, on_event: Any = None) -> AgentResult:
            assert on_event is not None
            on_event("progress", "处理中")
            await asyncio.sleep(0.045)
            return AgentResult(
                status=AgentRunStatus.COMPLETED,
                output="done",
                meta={},
            )

        async def stopped(self, run_id: str) -> bool:
            return True

        async def cancel(self, run_id: str) -> None:
            return None

    monkeypatch.setattr(
        "agent.executor.host_runner.build_adapter", lambda _record: SlowAdapter()
    )
    sent: list[tuple[str, str | None, dict[str, Any]]] = []

    async def send(
        message_type: MessageType, task_id: str | None, payload: dict[str, Any]
    ) -> None:
        sent.append((message_type.value, task_id, payload))

    runner = AgentHostRunner()
    await runner.handle_run(
        send,
        {
            "run_id": "run_heartbeat_host",
            "agent_id": "fake_heartbeat",
            "task_id": "task_1",
            "subtask_id": "sub_1",
            "prompt": "执行",
            "capability": "general_task",
            "timeout_seconds": 10,
            "context": {},
        },
        config_path=config_path,
    )

    heartbeats = [item[2] for item in sent if item[0] == MessageType.AGENT_HEARTBEAT.value]
    assert len(heartbeats) >= 2
    assert [item["sequence"] for item in heartbeats] == list(
        range(1, len(heartbeats) + 1)
    )
    assert all(item["run_id"] == "run_heartbeat_host" for item in heartbeats)
    assert all(item["progress_message"] == "处理中" for item in heartbeats)
    assert sent[-1][0] == MessageType.AGENT_COMPLETED.value
    count_after_completion = len(heartbeats)
    await asyncio.sleep(0.03)
    assert len(
        [item for item in sent if item[0] == MessageType.AGENT_HEARTBEAT.value]
    ) == count_after_completion


async def test_host_runner_rejects_malformed_agent_run_payload(
    tmp_path: Path,
) -> None:
    """Mac 收到不符合协议的 agent.run 时回报明确失败，不启动 CLI。"""
    sent: list[tuple[str, str | None, dict[str, Any]]] = []

    async def send(
        message_type: MessageType, task_id: str | None, payload: dict[str, Any]
    ) -> None:
        sent.append((message_type.value, task_id, payload))

    runner = AgentHostRunner(spool_path=tmp_path / "invalid-agent-spool.sqlite3")
    await runner.handle_run(
        send,
        {
            "run_id": "run_invalid_payload",
            "agent_id": "fake_cli",
            "unreviewed_shell": "rm -rf /",
        },
    )

    assert len(sent) == 1
    assert sent[0][0] == MessageType.AGENT_FAILED.value
    assert sent[0][2]["run_id"] == "run_invalid_payload"
    assert sent[0][2]["meta"]["protocol_error"] is True
    assert runner.active_run_ids() == set()


async def test_host_runner_keeps_cancel_route_until_process_tree_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Agent run 已结束但子进程树未停时，Host 必须保留后续取消路由。"""
    from agent.schemas.enums import AgentRunStatus

    class UnstoppedAdapter:
        def __init__(self) -> None:
            self.is_stopped = False

        async def run(self, request: Any, on_event: Any = None) -> AgentResult:
            return AgentResult(
                status=AgentRunStatus.FAILED,
                output="主进程结束，子进程仍在运行",
                error="process tree not stopped",
                meta={"process_tree_stopped": False},
            )

        async def stopped(self, run_id: str) -> bool:
            return self.is_stopped

        async def cancel(self, run_id: str) -> None:
            self.is_stopped = True

    config_path = tmp_path / "agents.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "agents": [
                    {
                        "id": "fake_cli",
                        "name": "假 CLI",
                        "adapter_type": "cli",
                        "capabilities": ["general_task"],
                        "config": {"command": [sys.executable, "-c", "pass"]},
                    }
                ]
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    adapter = UnstoppedAdapter()
    monkeypatch.setattr(
        "agent.executor.host_runner.build_adapter", lambda _record: adapter
    )
    sent: list[tuple[str, str | None, dict[str, Any]]] = []

    async def send(
        message_type: MessageType, task_id: str | None, payload: dict[str, Any]
    ) -> None:
        sent.append((message_type.value, task_id, payload))

    runner = AgentHostRunner(spool_path=tmp_path / "unstopped-runner.sqlite3")
    await runner.handle_run(
        send,
        {
            "run_id": "run_unstopped",
            "agent_id": "fake_cli",
            "task_id": "task_1",
            "subtask_id": "sub_1",
            "prompt": "执行",
            "capability": "general_task",
            "timeout_seconds": 10,
            "context": {},
        },
        config_path=config_path,
    )

    assert runner.active_run_ids() == {"run_unstopped"}
    assert any(item[2].get("meta", {}).get("stopped") is False for item in sent)
    # 远端结果必须先得到云端持久化 ACK，取消回执才能最终确认。
    assert runner.pending_result_count() == 1
    assert runner.acknowledge_result("run_unstopped") is True

    assert await runner.cancel("run_unstopped") is True
    assert runner.active_run_ids() == set()


async def test_host_runner_unknown_cancel_route_is_not_confirmed_stopped() -> None:
    """执行器重启后找不到内存路由时，不能把未知状态伪装成已停止。"""
    runner = AgentHostRunner()

    assert await runner.cancel("run_route_lost") is False


async def test_broker_keeps_route_after_unconfirmed_stop() -> None:
    """stopped=false 不是清理完成；保留设备路由，允许再次取消。"""
    broker = AgentRunBroker()
    run_future = broker.register("run_late_cancel", "mac_a", 5)
    first_ack = broker.begin_cancel("run_late_cancel")
    assert first_ack is not None

    assert broker.resolve_cancel("run_late_cancel", "mac_a", False) is True
    assert await first_ack is False
    assert broker.device_for("run_late_cancel") == "mac_a"

    second_ack = broker.begin_cancel("run_late_cancel")
    assert second_ack is not None
    assert second_ack is not first_ack
    assert broker.resolve_cancel("run_late_cancel", "mac_a", True) is True
    assert await second_ack is True
    assert (await run_future)["status"] == AgentRunStatus.CANCELLED.value
    assert broker.device_for("run_late_cancel") is None


async def test_broker_restores_cancel_route_after_cloud_restart() -> None:
    """云端重启后可恢复 run→device 路由，但仍必须等待 stopped ACK。"""
    broker = AgentRunBroker()
    ack = broker.restore_cancel_route("run_recovered", "mac_recovered")
    assert ack is not None
    assert broker.device_for("run_recovered") == "mac_recovered"
    assert broker.was_confirmed_stopped("run_recovered") is False

    assert broker.resolve_cancel("run_recovered", "wrong_device", True) is False
    assert not ack.done()
    assert broker.resolve_cancel("run_recovered", "mac_recovered", True) is True
    assert await ack is True
    assert broker.was_confirmed_stopped("run_recovered") is True
    assert broker.device_for("run_recovered") is None


async def test_broker_restored_cancel_route_retries_after_stopped_false() -> None:
    """恢复路由收到 stopped=false 后仍保留，可再次请求并等待新回执。"""
    broker = AgentRunBroker()
    first_ack = broker.restore_cancel_route("run_retry_recovered", "mac_recovered")
    assert first_ack is not None
    assert broker.resolve_cancel("run_retry_recovered", "mac_recovered", False) is True
    assert await first_ack is False

    second_ack = broker.restore_cancel_route("run_retry_recovered", "mac_recovered")
    assert second_ack is not None
    assert second_ack is not first_ack
    assert broker.resolve_cancel("run_retry_recovered", "mac_recovered", True) is True
    assert await second_ack is True


async def test_unconfirmed_cancel_route_expires_after_grace_period() -> None:
    """没有任何迟到 ACK 时，宽限期结束后释放内存路由。"""
    broker = AgentRunBroker()
    future = broker.register("run_cancel_expiry", "mac_a", 5)
    broker.begin_cancel("run_cancel_expiry")

    assert broker.retain_for_late_cancel("run_cancel_expiry", grace_seconds=0.01)
    assert broker.device_for("run_cancel_expiry") == "mac_a"
    await asyncio.sleep(0.03)

    assert broker.device_for("run_cancel_expiry") is None
    assert broker.pending_count() == 0
    assert future.cancelled()


async def test_cancel_local_keeps_route_until_host_stop_ack() -> None:
    """本地等待者可先结束，但取消路由要保留到 Host 明确确认停止。"""
    broker = AgentRunBroker()
    run_future = broker.register("run_local_cancel", "mac_a", 5)
    ack = broker.begin_cancel("run_local_cancel")
    assert ack is not None

    assert broker.cancel_local("run_local_cancel") is True
    assert (await run_future)["status"] == AgentRunStatus.CANCELLED.value
    assert broker.device_for("run_local_cancel") == "mac_a"

    assert broker.resolve_cancel("run_local_cancel", "mac_a", True) is True
    assert await ack is True
    assert broker.device_for("run_local_cancel") is None


async def test_cancel_ack_timeout_does_not_cancel_shared_future(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """wait_for 超时不应取消 Broker 持有的共享 ACK Future。"""
    from agent.agents.adapters import host as host_adapter_module

    run_id = "run_shielded_cancel_ack"
    device_id = "mac_shielded_cancel_ack"
    future = agent_run_broker.register(run_id, device_id, 5)
    ack = agent_run_broker.begin_cancel(run_id)
    assert ack is not None

    async def fake_send(_device_id: str, _envelope: Any) -> None:
        return None

    monkeypatch.setattr(host_adapter_module.device_registry, "send", fake_send)
    monkeypatch.setattr(
        host_adapter_module,
        "get_settings",
        lambda: SimpleNamespace(cancel_ack_timeout_seconds=1),
    )
    adapter = HostAdapter(_host_record(device_id))

    try:
        assert await adapter._cancel_remote(run_id, device_id, wait_ack=True) is False
        assert not ack.done()
        assert agent_run_broker.device_for(run_id) == device_id
        assert agent_run_broker.resolve_cancel(run_id, device_id, True) is True
        assert await ack is True
    finally:
        agent_run_broker.forget(run_id)
        if not future.done():
            future.cancel()


async def test_host_runner_recovers_stop_proof_from_pending_result_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """重启后进程登记已清理时，未 ACK 且 stopped=true 的结果仍可证明进程已停。"""
    runner = AgentHostRunner(spool_path=tmp_path / "recovered-result.sqlite3")
    runner._result_spool.append(
        task_id="task_recovered_result",
        run_id="run_recovered_result",
        message_type=MessageType.AGENT_COMPLETED.value,
        payload={
            "run_id": "run_recovered_result",
            "output": "completed",
            "meta": {"stopped": True},
        },
    )

    async def _no_process_record(_run_id: str) -> bool:
        return False

    monkeypatch.setattr(runner._process_registry, "cancel", _no_process_record)
    cancel_task = asyncio.create_task(runner.cancel("run_recovered_result"))
    await asyncio.sleep(0.02)
    assert not cancel_task.done()

    assert runner.acknowledge_result("run_recovered_result") is True
    assert await asyncio.wait_for(cancel_task, timeout=1) is True


async def test_host_runner_bounds_wait_for_result_ack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """云端 ACK 丢失时，Host 不应永久卡住或误报停止。"""
    runner = AgentHostRunner(spool_path=tmp_path / "bounded-result.sqlite3")
    runner._result_spool.append(
        task_id="task_bounded_result",
        run_id="run_bounded_result",
        message_type=MessageType.AGENT_COMPLETED.value,
        payload={
            "run_id": "run_bounded_result",
            "output": "completed",
            "meta": {"stopped": True},
        },
    )

    async def _no_process_record(_run_id: str) -> bool:
        return False

    monkeypatch.setattr(runner._process_registry, "cancel", _no_process_record)
    monkeypatch.setattr(
        "agent.executor.host_runner.get_settings",
        lambda: SimpleNamespace(cancel_ack_timeout_seconds=1),
    )

    assert await asyncio.wait_for(
        runner.cancel("run_bounded_result"), timeout=2
    ) is False
    assert runner.pending_result_count() == 1
