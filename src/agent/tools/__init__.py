"""统一工具中心（阶段 6）。

把 MCP / HTTP API / 本地命令 / 文件系统 / GitHub 等外部能力纳入同一套注册、
参数定义、权限管理、调用日志、异常处理与结果格式。不把每个工具写成特殊逻辑。
"""

from agent.tools.base import Tool, ToolContext, ToolResult, ToolSpec
from agent.tools.registry import ToolRegistry, tool_registry

__all__ = [
    "Tool",
    "ToolContext",
    "ToolResult",
    "ToolSpec",
    "ToolRegistry",
    "tool_registry",
]
