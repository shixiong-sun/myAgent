"""子任务能力 → Agent 路由器。

为什么需要备用能力：
    规划器可能拆出 code_review，但当下一台机器只注册了 code_analysis 的 Agent。
    如果直接判「无可用 Agent」，用户会看到一个明明能干活的系统却失败。
    这里按 CAPABILITY_FALLBACKS 逐级降级，同时保留 exclude 参数，
    让调度器在「上次失败且没有副作用」时换一个 Agent 重跑。

为什么要把「实际服务的能力」一起返回：
    权限是按能力推导的。降级到 general_task 的 Agent 拿到的是 general_task 的
    权限面，而不是原本 code_edit 的权限面 —— 调度器必须知道这件事，
    否则「能力降级」会顺带把写文件 / 跑命令的权限扩出去。

不做的事：
    不启动 Agent、不写数据库。选人只读注册表快照（但会原子抢占并发名额），
    真正的运行交给适配器。
"""

from __future__ import annotations

from dataclasses import dataclass

from agent.agents.registry import AgentRecord, AgentRegistry
from agent.core.logging import get_logger

logger = get_logger(__name__)

# 能力 → 备用能力（按顺序尝试）。最后一级统一落到 general_task。
CAPABILITY_FALLBACKS: dict[str, list[str]] = {
    "code_review": ["code_analysis", "general_task"],
    "code_edit": ["general_task"],
    "code_testing": ["code_analysis", "general_task"],
    "code_analysis": ["general_task"],
    "repo_operations": ["general_task"],
    "documentation": ["general_task"],
    "research": ["general_task"],
    "system_info": ["general_task"],
    "shell_run": ["general_task"],
    "file_operations": ["general_task"],
    "disk_usage": ["general_task"],
}


@dataclass(frozen=True)
class AgentPick:
    """一次选人的结果：选中谁、按哪个能力接的活、有没有降级。"""

    agent: AgentRecord
    # 实际服务的能力（降级后是备用能力，不是子任务原始能力）
    served_capability: str
    # 子任务原本要求的能力
    requested_capability: str

    @property
    def degraded(self) -> bool:
        """是否发生了能力降级（权限必须按 served_capability 收紧）。"""
        return self.served_capability != self.requested_capability


async def pick_agent(
    registry: AgentRegistry,
    capability: str,
    exclude: set[str] | None = None,
) -> AgentPick | None:
    """按能力挑一个 Agent；本能力无人可用时按备用能力降级。

    Args:
        registry: Agent 注册表。
        capability: 子任务需要的能力标签。
        exclude: 本次不参与选择的 Agent ID（重新路由时排除刚失败的）。

    Returns:
        选中的 Agent（并发名额已抢占，调用方必须 release_slot）；
        注册表为空或所有候选都不可用时返回 None。
    """
    if not registry.list_agents():
        return None

    excluded = set(exclude or ())
    tried: set[str] = set()
    chains = [capability, *CAPABILITY_FALLBACKS.get(capability, [])]
    for index, candidate in enumerate(chains):
        if not candidate or candidate in tried:
            continue
        tried.add(candidate)
        agent = await registry.pick(candidate, exclude=excluded)
        if agent is not None:
            if index > 0:
                logger.info(
                    "能力 %s 无可用 Agent，降级到 %s（选中 %s）",
                    capability,
                    candidate,
                    agent.id,
                )
            return AgentPick(
                agent=agent,
                served_capability=candidate,
                requested_capability=capability,
            )
    return None
