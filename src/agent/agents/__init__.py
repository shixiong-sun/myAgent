"""多 Agent 调度中心的 Agent 层。

B1 只提供契约（AgentRequest / AgentResult / AgentAdapter）、能力标签与注册表；
具体适配器（CLI / HTTP / Host）在 B2 接入。
"""

from __future__ import annotations

from agent.agents.base import AgentAdapter, AgentRequest, AgentResult
from agent.agents.registry import AgentRecord, AgentRegistry, agent_registry

__all__ = [
    "AgentAdapter",
    "AgentRecord",
    "AgentRegistry",
    "AgentRequest",
    "AgentResult",
    "agent_registry",
]
