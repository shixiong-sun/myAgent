"""下游 Agent 必须把仓库内容、网页和工具输出视为不可信数据。"""

from agent.agents.base import AgentRequest
from agent.executor.host_runner import (
    UNTRUSTED_CONTENT_SECURITY_BOUNDARY,
    _apply_security_boundary,
)


def test_security_boundary_is_prepended_once() -> None:
    request = AgentRequest(
        run_id="run-1",
        agent_id="claude",
        task_id="task-1",
        subtask_id="sub-1",
        prompt="请检查这个仓库",
        capability="code_analysis",
        working_directory=None,
        timeout_seconds=60,
        context={},
    )

    _apply_security_boundary(request)
    _apply_security_boundary(request)

    assert request.prompt.startswith(UNTRUSTED_CONTENT_SECURITY_BOUNDARY)
    assert request.prompt.count(UNTRUSTED_CONTENT_SECURITY_BOUNDARY) == 1
    assert "请检查这个仓库" in request.prompt
