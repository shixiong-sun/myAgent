"""适配器工厂：AgentRecord → 具体 AgentAdapter。

调度器只认 base.AgentAdapter，具体用哪种下游由注册表的 adapter_type + id 决定；
新增 Agent 类型只需要在这里登记一条，调度逻辑不用改。
"""

from __future__ import annotations

from agent.agents.adapters.claude_code import ClaudeCodeAdapter
from agent.agents.adapters.cli import CliAdapter
from agent.agents.adapters.codex import CodexAdapter
from agent.agents.adapters.custom_http import CustomHttpAdapter
from agent.agents.adapters.executor_capability import ExecutorCapabilityAdapter
from agent.agents.adapters.hermes import HermesAdapter
from agent.agents.adapters.host import HostAdapter
from agent.agents.base import AgentAdapter
from agent.agents.registry import AgentRecord

__all__ = [
    "ClaudeCodeAdapter",
    "CliAdapter",
    "CodexAdapter",
    "CustomHttpAdapter",
    "ExecutorCapabilityAdapter",
    "HermesAdapter",
    "HostAdapter",
    "build_adapter",
]


def build_adapter(record: AgentRecord) -> AgentAdapter:
    """按注册记录构造适配器。

    Args:
        record: 数据库/配置文件里的 Agent 快照。

    Returns:
        对应的 AgentAdapter 实例。

    Raises:
        ValueError: adapter_type 不在已知取值内（配置错误要尽早暴露）。
    """
    if record.adapter_type == "host":
        return HostAdapter(record)
    if record.adapter_type == "http":
        return CustomHttpAdapter(record)

    if record.adapter_type == "executor":
        # 本机能力：通过在线执行器调用确定性函数，不拉 CLI
        return ExecutorCapabilityAdapter(record)

    if record.adapter_type == "cli":
        if record.id == "claude_code":
            return ClaudeCodeAdapter(record)
        if record.id == "codex":
            return CodexAdapter(record)
        if record.id == "hermes":
            return HermesAdapter(record)
        return CliAdapter(record)

    raise ValueError(f"未知的 Agent 适配器类型：{record.adapter_type}")
