"""把节点组装成图。

两张图，各管一条路：
    planning_graph：规划 → 审批闸门(interrupt) → 收尾
    chat_graph    ：闲聊回复

为什么不做成一张大图：
    意图分类已经由 workflow/intent.py 在 API 入口做掉了（要先知道意图才能决定
    要不要建任务表记录）。把分类节点再塞进图里会导致模型被调用两次、而且
    图里还得处理「建任务」这种副作用，反而更难测。
"""

from __future__ import annotations

from typing import Any

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph

from agent.workflow.nodes import approval_gate_node, chat_node, finalize_node, plan_node
from agent.workflow.state import PlanningState


def build_chat_graph() -> Any:
    """闲聊图：一个节点到底。"""
    builder = StateGraph(PlanningState)
    builder.add_node("chat", chat_node)
    builder.add_edge(START, "chat")
    builder.add_edge("chat", END)
    return builder.compile(name="xiaoxiao_chat")


def build_planning_graph(checkpointer: Any = None) -> Any:
    """规划图。

    Args:
        checkpointer: 状态持久化后端。启用 interrupt（暂停/恢复）必须传。
                      运行期用 workflow/checkpoint.py 里的持久化实现
                      （init_planning_graph）；这里的默认内存版只给测试和
                      `langgraph dev` 预览用。
    """
    builder = StateGraph(PlanningState)
    builder.add_node("plan", plan_node)
    builder.add_node("approval_gate", approval_gate_node)
    builder.add_node("finalize", finalize_node)

    builder.add_edge(START, "plan")
    builder.add_edge("plan", "approval_gate")
    builder.add_edge("approval_gate", "finalize")
    builder.add_edge("finalize", END)

    return builder.compile(checkpointer=checkpointer, name="xiaoxiao_planning")


# 进程内单例：全服务共用同一份 checkpointer，thread_id 用 task_id 区分任务
CHECKPOINTER = InMemorySaver()

chat_graph = build_chat_graph()
planning_graph = build_planning_graph(CHECKPOINTER)

# langgraph.json 里声明的入口也是这张规划图，`langgraph dev` 里能直接可视化它
graph = planning_graph
