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
    timeout_seconds: float
    context: dict[str, Any]  # 上游结果、审批范围、仓库路径等


@dataclass
class AgentResult:
    """Agent 运行结果。任何异常都必须转成 status=failed 的返回值。"""

    status: AgentRunStatus   # completed/failed/timeout/cancelled
    output: str
    error: str | None = None
    exit_code: int | None = None
    external_run_id: str | None = None
    artifacts: list[str] = field(default_factory=list)  # Agent 声明的路径，不是已验证的交付证据
    meta: dict[str, Any] = field(default_factory=dict)
    # 超时/取消时「远端进程是否确认已停止」：
    #   None = 与取消无关（正常结束）或本机执行（进程死了就是死了）；
    #   True = 远端回了 agent.cancelled{stopped: true}；
    #   False = 回执超时/失败 —— 此时绝不能重试，否则新旧两个 Agent 会同目录打架。
    cancel_confirmed: bool | None = None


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

    async def stopped(self, run_id: str) -> bool:
        """取消之后确认「这次运行真的停了没有」。

        默认 True：本机适配器的 cancel 已经是同步杀进程，没有独立进程可查。
        Host 侧（CliAdapter）必须覆盖成真实检查，否则云端无法判断能不能重试。
        """
        return True

