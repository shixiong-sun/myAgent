"""LangGraph 单节点图：已接入 DeepSeek（OpenAI 兼容协议）。

连接信息全部来自 .env：DEEPSEEK_API_KEY / DEEPSEEK_BASE_URL / DEEPSEEK_MODEL。
"""

from __future__ import annotations

import os
from typing import Annotated, Any, Dict

from dotenv import load_dotenv
from langchain_core.messages import AnyMessage, SystemMessage
from langchain_openai import ChatOpenAI
from langgraph.graph import StateGraph
from langgraph.graph.message import add_messages
from langgraph.runtime import Runtime
from pydantic import SecretStr
from typing_extensions import TypedDict

# 直接跑 python、不经 langgraph dev 时也能读到项目根目录的 .env
load_dotenv()

DEFAULT_MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-flash")
DEFAULT_SYSTEM_PROMPT = os.getenv("SYSTEM_PROMPT", "你是一个简洁、准确的中文助手。")


class Context(TypedDict, total=False):
    """Agent 的运行时上下文参数。

    在创建 assistant 时，或直接调用图时传入；可在 Studio 里按 assistant 切换 model。
    参见：https://langchain-ai.github.io/langgraph/cloud/how-tos/configuration_cloud/
    """

    model: str


class State(TypedDict):
    """Agent 的输入状态。

    messages 带 add_messages reducer：节点 return {"messages": [msg]} 即自动追加。
    参见：https://langchain-ai.github.io/langgraph/concepts/low_level/#state
    """

    messages: Annotated[list[AnyMessage], add_messages]


def build_llm(model: str) -> ChatOpenAI:
    """按 .env 构造 DeepSeek 客户端；换模型只改 DEEPSEEK_MODEL。"""
    api_key = os.getenv("DEEPSEEK_API_KEY", "")
    return ChatOpenAI(
        model=model,
        api_key=SecretStr(api_key) if api_key else None,
        base_url=os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1"),
        temperature=float(os.getenv("TEMPERATURE", "0.7")),
        timeout=60,
        max_retries=2,
    )


async def call_model(state: State, runtime: Runtime[Context]) -> Dict[str, Any]:
    """把整段对话发给 DeepSeek，返回一条 AIMessage。

    模型优先取 runtime 上下文里的 model，其次取 .env 的 DEEPSEEK_MODEL。
    """
    model = (runtime.context or {}).get("model") or DEFAULT_MODEL
    llm = build_llm(model)
    reply = await llm.ainvoke([SystemMessage(content=DEFAULT_SYSTEM_PROMPT), *state["messages"]])
    return {"messages": [reply]}


# 定义图
graph = (
    StateGraph(State, context_schema=Context)
    .add_node(call_model)
    .add_edge("__start__", "call_model")
    .compile(name="New Graph")
)
