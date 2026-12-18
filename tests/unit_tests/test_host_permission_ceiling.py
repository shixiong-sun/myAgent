"""执行器本机必须再次执行 Agent 权限上限。"""

from types import SimpleNamespace

from agent.schemas.enums import AgentRunStatus
from agent.agents.base import AgentResult
from agent.agents.registry import AgentRecord
import agent.executor.host_runner as host_runner


def test_local_agent_uses_cloud_ceiling_when_local_config_omits_it(monkeypatch) -> None:
    local_entry = {
        "id": "claude_code",
        "name": "Claude Code",
        "adapter_type": "cli",
        "capabilities": ["code_edit"],
        "config": {"command": ["/usr/bin/true"]},
    }
    monkeypatch.setattr(host_runner, "_merged_agent_entries", lambda config_path=None: [local_entry])
    monkeypatch.setattr(
        host_runner,
        "load_agent_entries",
        lambda: [{"id": "claude_code", "permission_ceiling": {"writes": False, "bash": True}}],
    )
    monkeypatch.setattr(host_runner, "get_settings", lambda: SimpleNamespace(agent_timeout_seconds=900))

    record = host_runner.load_local_agent("claude_code")
    assert record is not None
    assert record.ceiling_writes is False
    assert record.ceiling_bash is True


def test_missing_permission_ceiling_defaults_to_no_privileges(monkeypatch) -> None:
    local_entry = {
        "id": "custom_agent",
        "adapter_type": "cli",
        "capabilities": [],
        "config": {"command": ["/usr/bin/true"]},
    }
    monkeypatch.setattr(host_runner, "_merged_agent_entries", lambda config_path=None: [local_entry])
    monkeypatch.setattr(host_runner, "load_agent_entries", lambda: [])
    monkeypatch.setattr(host_runner, "get_settings", lambda: SimpleNamespace(agent_timeout_seconds=900))

    record = host_runner.load_local_agent("custom_agent")
    assert record is not None
    assert record.ceiling_writes is False
    assert record.ceiling_bash is False


class _FakeAdapter:
    def __init__(self) -> None:
        self.context = None

    async def run(self, request, on_event=None):
        self.context = dict(request.context)
        return AgentResult(status=AgentRunStatus.COMPLETED, output="ok")

    async def stopped(self, run_id: str) -> bool:
        return True

    async def cancel(self, run_id: str) -> None:
        return None


@pytest.mark.anyio
async def test_host_runner_intersects_cloud_permissions_with_local_ceiling(monkeypatch) -> None:
    import pytest

    record = AgentRecord(
        id="claude_code",
        name="Claude Code",
        adapter_type="cli",
        capabilities=["code_edit"],
        config={"command": ["/usr/bin/true"]},
        enabled=True,
        status="online",
        max_concurrency=1,
        timeout_seconds=900,
        last_health_at=None,
        last_error=None,
        permission_ceiling={"writes": False, "bash": True},
    )
    adapter = _FakeAdapter()
    monkeypatch.setattr(host_runner, "load_local_agent", lambda agent_id, config_path=None: record)
    monkeypatch.setattr(host_runner, "build_adapter", lambda _: adapter)
    events = []

    async def send(kind, task_id, payload):
        events.append((kind, task_id, payload))

    runner = host_runner.AgentHostRunner()
    await runner.handle_run(
        send,
        {
            "run_id": "run-1",
            "agent_id": "claude_code",
            "task_id": "task-1",
            "prompt": "test",
            "context": {"allow_writes": True, "allow_bash": True},
        },
    )

    assert adapter.context is not None
    assert adapter.context["allow_writes"] is False
    assert adapter.context["allow_bash"] is True
    completed = [payload for kind, _, payload in events if kind.value == "agent.completed"]
    assert completed
    assert completed[0]["meta"]["permission_audit"]["effective_allow_writes"] is False
