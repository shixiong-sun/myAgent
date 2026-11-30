"""`langgraph dev` / LangGraph Studio 的入口文件。

langgraph.json 里写的是 `./src/agent/graph.py:graph`，为了不破坏这个入口，
这里只做一次转发；真正的图定义在 agent/workflow/graph.py。
"""

from __future__ import annotations

from agent.workflow.graph import graph, planning_graph  # noqa: F401

__all__ = ["graph", "planning_graph"]
