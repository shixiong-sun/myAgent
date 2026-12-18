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
