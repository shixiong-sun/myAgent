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
from agent.agents.base import AgentRequest
from agent.agents.registry import AgentRecord
from agent.api.routes.ws import _handle_message
from agent.executor.host_runner import AgentHostRunner
from agent.schemas.enums import AgentRunStatus, MessageType
from agent.schemas.messages import WsEnvelope
from agent.services.registry import DeviceConnection, registry

pytestmark = pytest.mark.anyio

FAKE_AGENT = Path(__file__).resolve().parents[1] / "fakes" / "fake_agent.py"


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

    assert broker.resolve("run_ok", {"output": "完成"}, device_id="mac_a") is True
    assert await future == {"output": "完成"}
    assert broker.pending_count() == 0
    # 已结算，重复结算返回 False
    assert broker.resolve("run_ok", {"output": "重复"}, device_id="mac_a") is False


async def test_broker_device_mismatch_dropped() -> None:
    """来源设备不符：丢弃且保持等待，正确设备仍能结算。"""
    broker = AgentRunBroker()
    future = broker.register("run_mismatch", "mac_a", 5)

    assert broker.resolve("run_mismatch", {"output": "伪造"}, device_id="mac_b") is False
    assert not future.done()

    assert broker.resolve("run_mismatch", {"output": "真的"}, device_id="mac_a") is True
    assert await future == {"output": "真的"}


async def test_broker_timeout_cleans_up() -> None:
    """超时：等待者抛 TimeoutError，等待表清空。"""
    broker = AgentRunBroker()
    future = broker.register("run_timeout", "mac_a", 0.05)

    with pytest.raises(asyncio.TimeoutError):
        await future
    assert broker.pending_count() == 0
    assert broker.resolve("run_timeout", {"output": "迟到"}, device_id="mac_a") is False


async def test_broker_fail_settles_with_payload() -> None:
    """agent.failed：等待者收到 AgentRunFailedError，payload 原样保留。"""
    broker = AgentRunBroker()
    future = broker.register("run_fail", "mac_a", 5)

    assert broker.fail(
        "run_fail", {"error": "炸了", "exit_code": 2}, device_id="mac_a"
    ) is True
    with pytest.raises(AgentRunFailedError) as excinfo:
        await future
    assert "炸了" in str(excinfo.value)
    assert excinfo.value.payload["exit_code"] == 2
    assert broker.pending_count() == 0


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
async def test_host_adapter_roundtrip_with_fake_websocket() -> None:
    """HostAdapter 通过设备注册表下发 agent.run，并按 run_id 结算。"""
    device_id = "mac_broker_roundtrip"
    websocket = FakeWebSocket()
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
                "meta": {"cost": 0.01},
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
    """cancel() 发 agent.cancel，并让 run() 立刻以 cancelled 结束。"""
    device_id = "mac_broker_cancel"
    websocket = FakeWebSocket()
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
        registry.unregister(device_id)


# ---------------------------------------------------------------- 云端 ws 路由
async def test_ws_route_settles_broker() -> None:
    """云端 ws 路由把 agent.completed 交给 broker 结算。"""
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

    runner = AgentHostRunner()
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
