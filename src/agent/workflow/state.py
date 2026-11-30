"""工作流状态定义。

LangGraph 的状态就是一个 TypedDict：节点返回的 dict 会被合并进来。
字段保持扁平、可 JSON 序列化（要存 checkpointer、也要落库）。
"""

from __future__ import annotations

from typing import Annotated, Any

from langgraph.graph.message import add_messages
from typing_extensions import TypedDict


class PlanningState(TypedDict, total=False):
    """规划图 + 闲聊图共用的状态。"""

    # 对话历史（add_messages 是 reducer：返回的 list 会追加而不是覆盖）
    messages: Annotated[list[Any], add_messages]

    # 业务字段
    task_id: str                 # 关联的任务 ID（闲聊为空）
    user_input: str              # 用户原话
    capability_catalog: str      # 可用能力清单（文本，直接拼进提示词）
    memories: str                # 长期记忆压成的文本（已格式化成 "- 键：值" 多行）
    history: list[dict[str, Any]]  # 本会话最近若干轮消息（role/content），闲聊用
    past_context: str            # 跨会话检索到的相关历史片段（空的表示没命中）

    # 规划产物
    plan: dict[str, Any]         # ExecutionPlan 的 JSON 快照（local 模式）
    subtasks: list[dict[str, Any]]  # SubtaskPlan 的 JSON 快照（agents 模式）
    # 规划器识别出的工作目录（已通过 allowed_roots 校验；None = 未指定）
    working_directory: str | None
    agent_capabilities: list[str]   # 当前可用 Agent 的能力集合（agents 模式规划用）
    risk: str                    # low / medium / high

    # 审批结果
    decision: str                # approve / reject

    # 给用户的回复
    reply: str
