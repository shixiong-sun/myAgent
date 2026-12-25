"""CLI 进程启动窗口的取消确认测试。"""

from pathlib import Path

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
    # 取消消息可能先于 AGENT_RUN 到达执行器；未知 run 也必须留下 tombstone。
    assert await runner.cancel("run-race") is False
    runner.reserve("run-race")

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
    assert runner.active_run_ids() == set()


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


@pytest.mark.anyio
async def test_host_runner_keeps_adapter_route_until_stop_is_confirmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """run 协程结束但进程未确认停止时，HostRunner 必须保留后续取消路由。"""
    from agent.agents.base import AgentResult
    from agent.executor.host_runner import AgentHostRunner
    from agent.schemas.enums import AgentRunStatus, MessageType

    record = AgentRecord(
        id="hermes",
        name="Hermes",
        adapter_type="cli",
        capabilities=["general_task"],
        config={"command": ["/usr/bin/true", "{prompt}"]},
        enabled=True,
        status="online",
        max_concurrency=1,
        timeout_seconds=30,
        last_health_at=None,
        last_error=None,
        permission_ceiling={"writes": False, "bash": False},
    )

    class UnconfirmedAdapter:
        def __init__(self) -> None:
            self.cancel_calls = 0

        async def health(self) -> dict[str, object]:
            return {"ok": True, "status": "online"}

        async def run(self, _request: object, on_event: object = None) -> AgentResult:
            return AgentResult(
                status=AgentRunStatus.COMPLETED,
                output="CLI viewer exited",
            )

        async def cancel(self, _run_id: str) -> bool:
            self.cancel_calls += 1
            return False

        async def stopped(self, _run_id: str) -> bool:
            return False

    adapter = UnconfirmedAdapter()
    monkeypatch.setattr(
        "agent.executor.host_runner.load_local_agent", lambda *_args: record
    )
    monkeypatch.setattr(
        "agent.executor.host_runner.build_adapter", lambda _record: adapter
    )
    runner = AgentHostRunner()
    sent: list[tuple[MessageType, str | None, dict[str, object]]] = []

    async def send(
        kind: MessageType, task_id: str | None, payload: dict[str, object]
    ) -> None:
        sent.append((kind, task_id, payload))

    await runner.handle_run(
        send,
        {
            "run_id": "run-retained",
            "agent_id": "hermes",
            "task_id": "task-retained",
            "subtask_id": "subtask-retained",
            "prompt": "执行一个长任务",
            "capability": "general_task",
            "working_directory": None,
            "timeout_seconds": 30,
            "context": {},
        },
    )

    assert runner.active_run_ids() == {"run-retained"}
    assert await runner.cancel("run-retained") is False
    assert adapter.cancel_calls == 1
    assert runner.active_run_ids() == {"run-retained"}


@pytest.mark.anyio
async def test_host_timeout_without_stopped_proof_keeps_cancel_route() -> None:
    """Host 超时结果未确认 stopped 时，broker 必须保留原设备路由。"""
    from agent.agents.adapters.host import AgentRunBroker, AgentRunFailedError

    broker = AgentRunBroker()
    future = broker.register("run-timeout-unconfirmed", "mac-1", 60)
    assert broker.fail(
        "run-timeout-unconfirmed",
        {
            "run_id": "run-timeout-unconfirmed",
            "status": "timeout",
            "error": "超时，停止未确认",
            "meta": {"stopped": False},
        },
        "mac-1",
    ) is True
    assert broker.device_for("run-timeout-unconfirmed") == "mac-1"
    with pytest.raises(AgentRunFailedError):
        await future

    ack = broker.begin_cancel("run-timeout-unconfirmed")
    assert ack is not None
    assert broker.resolve_cancel("run-timeout-unconfirmed", "mac-1", True) is True
    assert await ack is True
    assert broker.was_confirmed_stopped("run-timeout-unconfirmed") is True

@pytest.mark.anyio
async def test_cli_process_exit_persists_stopped_tombstone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """进程退出后立即持久化停止证明，覆盖结果 spool 写入前的崩溃窗口。"""
    from agent.agents.base import AgentRequest
    from agent.executor.process_registry import ProcessRegistry
    from agent.schemas.enums import AgentRunStatus

    adapter = _adapter()
    monkeypatch.setattr(
        adapter, "_resolve_executable", lambda _name: ("/usr/bin/true", None)
    )
    registry_path = tmp_path / "cli-process-registry.sqlite3"
    adapter._process_registry = ProcessRegistry(registry_path)
    result = await adapter.run(
        AgentRequest(
            run_id="run-natural-exit",
            agent_id="test-agent",
            task_id="task-natural-exit",
            subtask_id="subtask-natural-exit",
            prompt="test",
            capability="general_task",
            working_directory=None,
            timeout_seconds=10,
            context={},
        )
    )

    assert result.status is AgentRunStatus.COMPLETED
    assert adapter._process_registry.is_stopped("run-natural-exit") is True
    assert adapter._process_registry.get("run-natural-exit") is None

