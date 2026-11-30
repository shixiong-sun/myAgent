"""适配器契约：所有 Agent（本机 CLI / 远端 Host / 自定义 HTTP）都必须实现这套接口。

为什么把契约单独放在 base.py：
    dispatcher 只认识 AgentRequest / AgentResult，不关心下游是 claude 还是 codex。
    新增一种 Agent = 新增一个适配器，调度逻辑一行不用改。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from agent.schemas.enums import AgentRunStatus


@dataclass
class AgentRequest:
    """一次 Agent 运行需要的全部信息。"""

    run_id: str            # myAgent 的 AgentRun.id，同时是幂等键
    agent_id: str
    task_id: str
    subtask_id: str
    prompt: str            # 交给下游 Agent 的完整指令（含目标/上下文/交付要求）
    capability: str
    working_directory: str | None
    timeout_seconds: int
    context: dict[str, Any]  # 上游结果、审批范围、仓库路径等


@dataclass
class AgentResult:
    """Agent 运行结果。任何异常都必须转成 status=failed 的返回值。"""

    status: AgentRunStatus   # completed/failed/timeout/cancelled
    output: str
    error: str | None = None
    exit_code: int | None = None
    external_run_id: str | None = None
    artifacts: list[str] = field(default_factory=list)  # 改动/产出的文件路径
    meta: dict[str, Any] = field(default_factory=dict)


class AgentAdapter(ABC):
    """Agent 适配器抽象。

    约定：
        - run() 自己处理启动、等待、超时与解析，不把等待丢给 dispatcher 轮询；
        - 任何异常都转成 AgentResult，不许把异常抛给 dispatcher 崩掉整轮。
    """

    @abstractmethod
    async def health(self) -> dict[str, Any]:
        """返回健康检查结果（至少包含 ok 与 status）。"""

    @abstractmethod
    async def run(
        self,
        req: AgentRequest,
        on_event: Callable[[str, str], None] | None = None,
    ) -> AgentResult:
        """执行一次 Agent 运行。

        Args:
            req: 运行参数。
            on_event: 可选的进度回调，参数为 (事件类型, 消息)。
        """

    @abstractmethod
    async def cancel(self, run_id: str) -> None:
        """取消一次正在进行的运行（不存在时静默返回）。"""
