"""CLI 进程启动窗口的取消确认测试。"""

import pytest

from agent.agents.adapters.cli import CliAdapter
from agent.agents.registry import AgentRecord


def _adapter() -> CliAdapter:
    record = AgentRecord(
        id="test-agent",
        name="Test Agent",
        adapter_type="cli",
        capabilities=[],
        config={"command": ["/usr/bin/true", "{prompt}"]},
        enabled=True,
        status="online",
        max_concurrency=1,
        timeout_seconds=30,
        last_health_at=None,
        last_error=None,
        permission_ceiling={"writes": False, "bash": False},
    )
    return CliAdapter(record)


@pytest.mark.anyio
async def test_cancel_during_process_start_is_not_reported_as_stopped() -> None:
    """subprocess 尚未登记时，stopped 必须返回 False，不能让云端提前重试。"""
    adapter = _adapter()
    adapter._starting.add("run-1")

    await adapter.cancel("run-1")
    assert await adapter.stopped("run-1") is False

    adapter._starting.discard("run-1")
    assert await adapter.stopped("run-1") is True


@pytest.mark.anyio
async def test_remote_cancel_false_keeps_run_tracked_for_retry() -> None:
    """Host 回报 stopped=false 后必须保留 run/device 映射，允许再次取消。"""
    from agent.agents.adapters.host import AgentRunBroker

    broker = AgentRunBroker()
    future = broker.register("run-remote", "mac-1", 60)
    assert broker.resolve_cancel("run-remote", "mac-1", False) is True
    assert broker.device_for("run-remote") == "mac-1"
    assert not future.done()

    ack = broker.begin_cancel("run-remote")
    assert ack is not None
    assert broker.resolve_cancel("run-remote", "mac-1", True) is True
    assert await future == {
        "run_id": "run-remote",
        "status": "cancelled",
        "error": "运行已取消",
        "meta": {"stopped": True, "cancel_confirmed": True},
    }
    assert await ack is True
    assert broker.device_for("run-remote") is None


@pytest.mark.anyio
async def test_cancel_before_host_runner_starts_run_is_confirmed_without_launch() -> None:
    """AGENT_CANCEL 先于后台 AGENT_RUN 协程执行时，不得误报成功后再启动进程。"""
    from agent.executor.host_runner import AgentHostRunner
    from agent.schemas.enums import MessageType

    runner = AgentHostRunner()
    runner.reserve("run-race")
    assert await runner.cancel("run-race") is False

    sent: list[tuple[MessageType, str | None, dict[str, object]]] = []

    async def send(kind: MessageType, task_id: str | None, payload: dict[str, object]) -> None:
        sent.append((kind, task_id, payload))

    await runner.handle_run(
        send,
        {"run_id": "run-race", "agent_id": "agent-race", "task_id": "task-race"},
    )
    assert sent == [
        (MessageType.AGENT_CANCELLED, "task-race", {"run_id": "run-race", "stopped": True})
    ]
    assert runner.active_run_ids() == []


@pytest.mark.anyio
async def test_host_cancel_before_broker_registration_blocks_dispatch() -> None:
    """HostAdapter 还没登记 run 时收到取消，后续 run 必须消费 tombstone 而不下发。"""
    from agent.agents.adapters.host import AgentRunBroker

    broker = AgentRunBroker()
    broker.mark_cancel_before_start("run-before-register")
    assert broker.consume_cancel_before_start("run-before-register") is True
    assert broker.consume_cancel_before_start("run-before-register") is False


@pytest.mark.anyio
async def test_late_agent_failed_during_cancel_cannot_settle_run() -> None:
    """取消中的 agent.failed 不能清除 broker 路由或替代 stopped=true。"""
    from agent.agents.adapters.host import AgentRunBroker

    broker = AgentRunBroker()
    future = broker.register("run-cancel-fail", "mac-1", 60)
    ack = broker.begin_cancel("run-cancel-fail")
    assert ack is not None

    assert broker.fail(
        "run-cancel-fail",
        {"run_id": "run-cancel-fail", "error": "回执发送异常"},
        "mac-1",
    ) is False
    assert broker.device_for("run-cancel-fail") == "mac-1"
    assert not future.done()
    assert not ack.done()

    assert broker.resolve_cancel("run-cancel-fail", "mac-1", True) is True
    payload = await future
    assert payload["status"] == "cancelled"
    assert payload["meta"]["stopped"] is True
    assert await ack is True
    assert broker.was_confirmed_stopped("run-cancel-fail") is True


@pytest.mark.anyio
async def test_late_agent_completed_during_cancel_cannot_replace_stop_ack() -> None:
    """取消中的 agent.completed 不是进程树停止证明。"""
    from agent.agents.adapters.host import AgentRunBroker

    broker = AgentRunBroker()
    future = broker.register("run-cancel-complete", "mac-1", 60)
    ack = broker.begin_cancel("run-cancel-complete")
    assert ack is not None

    assert broker.resolve(
        "run-cancel-complete",
        {"run_id": "run-cancel-complete", "status": "completed"},
        "mac-1",
    ) is False
    assert broker.device_for("run-cancel-complete") == "mac-1"
    assert not future.done()

    assert broker.resolve_cancel("run-cancel-complete", "mac-1", True) is True
    assert (await future)["status"] == "cancelled"
    assert await ack is True


@pytest.mark.anyio
async def test_host_adapter_without_route_never_claims_stopped() -> None:
    """缺少 broker 路由时只写启动前 tombstone，不能把未知状态当作已停止。"""
    from agent.agents.adapters.host import HostAdapter, agent_run_broker

    record = AgentRecord(
        id="host-agent",
        name="Host Agent",
        adapter_type="host",
        capabilities=[],
        config={},
        enabled=True,
        status="online",
        max_concurrency=1,
        timeout_seconds=30,
        last_health_at=None,
        last_error=None,
        permission_ceiling={"writes": False, "bash": False},
    )
    adapter = HostAdapter(record)

    assert await adapter.cancel("run-without-route") is False
    assert await adapter.stopped("run-without-route") is False
    assert agent_run_broker.consume_cancel_before_start("run-without-route") is True
