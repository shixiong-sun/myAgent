"""工具契约（阶段 6）：所有工具统一参数定义、结果格式与权限口径。

设计一个工具 = 实现 Tool 接口 + 声明 ToolSpec（名字/描述/参数 schema/风险等级）。
调用方只认 ToolResult，不关心工具是 HTTP / 本地命令 / MCP / 文件系统。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from agent.core.utils import truncate

# 统一结果里文本字段的上限，防止大输出撑爆数据库/SSE
MAX_TOOL_OUTPUT_CHARS = 100_000


@dataclass
class ToolContext:
    """一次工具调用的上下文：权限、工作目录、调用来源。"""

    # 是否允许写文件（与 Agent 的 allow_writes 同口径）
    allow_writes: bool = False
    # 是否允许执行命令（与 Agent 的 allow_bash 同口径）
    allow_bash: bool = False
    # 工作目录（文件系统 / 本地命令工具用）
    working_directory: str | None = None
    # 谁发起的（task_id / agent_id / automation_id），记进调用日志
    source: str = ""
    # 额外挂载（HTTP 超时、header 等），由具体工具解释
    options: dict[str, Any] = field(default_factory=dict)
    # 是否已通过可信的服务端审批获得高风险动作授权；绝不能由 HTTP 请求体设置。
    # 放在末尾以保持现有位置参数调用的兼容性。
    allow_high_risk: bool = False


@dataclass
class ToolResult:
    """统一工具调用结果：成功/失败、结构化数据、人类可读输出、调用元数据。"""

    ok: bool
    output: str = ""
    data: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    duration_ms: int = 0
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """序列化成 API / 日志都能用的字典（输出截断）。"""
        return {
            "ok": self.ok,
            "output": truncate(self.output, MAX_TOOL_OUTPUT_CHARS),
            "data": self.data,
            "error": self.error,
            "duration_ms": self.duration_ms,
            "meta": self.meta,
        }


class ToolError(Exception):
    """工具调用失败（权限不足、参数非法、执行失败）。"""


@dataclass
class ToolSpec:
    """工具的声明式元信息：给模型看的参数说明 + 给系统看的权限要求。"""

    name: str
    description: str
    # kind: http / command / filesystem / mcp / custom
    kind: str = "custom"
    # JSON Schema 风格的参数说明（简化：{param: "说明"}）
    parameters: dict[str, str] = field(default_factory=dict)
    # low / medium / high：高风险工具需要更严格的权限上下文
    risk_level: str = "low"
    # 是否需要 allow_writes 才能调用
    requires_write: bool = False
    # 是否需要 allow_bash 才能调用
    requires_bash: bool = False
    timeout_seconds: int = 60


# 工具实现可以是同步或异步函数：Callable[[params, context], ToolResult | Awaitable[ToolResult]]
ToolHandler = Callable[[dict[str, Any], ToolContext], ToolResult | Awaitable[ToolResult]]


class Tool(ABC):
    """工具抽象基类；复杂工具可继承它，简单工具直接用函数注册。"""

    @abstractmethod
    def spec(self) -> ToolSpec:
        """返回工具声明。"""

    @abstractmethod
    async def invoke(
        self, params: dict[str, Any], context: ToolContext
    ) -> ToolResult:
        """执行工具，任何异常都要转成 ToolResult(ok=False)。"""
