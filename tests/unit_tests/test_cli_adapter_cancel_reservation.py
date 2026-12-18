"""HostRunner 在首个 await 前预登记 CLI run，取消不能误报已停止。"""

import pytest

from agent.agents.adapters.cli import CliAdapter
from agent.agents.registry import AgentRecord


@pytest.mark.anyio
async def test_reserved_cli_run_is_not_reported_stopped_before_start() -> None:
    record = AgentRecord(
        id="claude",
        name="Claude Code",
        adapter_type="cli",
        capabilities=["general_task"],
        config={"command": ["echo"]},
        enabled=True,
        status="online",
        max_concurrency=1,
        timeout_seconds=60,
        last_health_at=None,
        last_error=None,
    )
    adapter = CliAdapter(record)
    adapter.reserve("run-1")

    assert await adapter.stopped("run-1") is False
    assert await adapter.cancel("run-1") is False
    assert await adapter.stopped("run-1") is False

    adapter.release_reservation("run-1")
    assert await adapter.stopped("run-1") is True
