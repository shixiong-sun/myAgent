# 新建 LangGraph 项目

[![CI](https://github.com/langchain-ai/new-langgraph-project/actions/workflows/unit-tests.yml/badge.svg)](https://github.com/langchain-ai/new-langgraph-project/actions/workflows/unit-tests.yml)
[![Integration Tests](https://github.com/langchain-ai/new-langgraph-project/actions/workflows/integration-tests.yml/badge.svg)](https://github.com/langchain-ai/new-langgraph-project/actions/workflows/integration-tests.yml)

本模板用一个简单示例演示如何基于 [LangGraph](https://github.com/langchain-ai/langgraph) 搭建应用，目的是带你上手 [LangGraph Server](https://langchain-ai.github.io/langgraph/concepts/langgraph_server/#langgraph-server) 与可视化调试 IDE [LangGraph Studio](https://langchain-ai.github.io/langgraph/concepts/langgraph_studio/)。

<div align="center">
  <img src="./static/studio_ui.png" alt="LangGraph Studio 界面中的图视图" width="75%" />
</div>

核心逻辑写在 `src/agent/graph.py`，是一个单步应用：把 `messages` 整段对话交给 **DeepSeek**，返回一条 AI 回复。

你可以在这个图的基础上继续扩展，编排更复杂的智能体工作流，并在 LangGraph Studio 中可视化与调试。

## 模型配置（DeepSeek）

连接信息全部走 `.env`，`graph.py` 不含任何硬编码密钥。

| 变量 | 值 | 说明 |
|---|---|---|
| `DEEPSEEK_API_KEY` | `sk-…` | 模型调用凭证 |
| `DEEPSEEK_BASE_URL` | `https://api.deepseek.com/v1` | OpenAI 兼容端点，可直连 |
| `DEEPSEEK_MODEL` | `deepseek-flash` / `deepseek-v4-pro` | 默认 `deepseek-flash` |
| `SYSTEM_PROMPT` | 任意中文 | 系统提示词 |
| `TEMPERATURE` | `0.7` | 生成温度 |

切模型有两种方式：改 `.env` 的 `DEEPSEEK_MODEL`（全局），或在调用时传上下文（单次）：

```python
await graph.ainvoke({"messages": [{"role": "user", "content": "你好"}]},
                    context={"model": "deepseek-v4-pro"})
```

注意节点是 `async def`，同步 `graph.invoke()` 会抛 `No synchronous function provided`，请用 `ainvoke` / `astream`。

## 快速开始

1. 安装依赖，同时安装后面用来启动服务的 [LangGraph CLI](https://langchain-ai.github.io/langgraph/concepts/langgraph_cli/)。

```bash
cd path/to/your/app
uv sync                      # 本项目用 uv 管理依赖
pip install -e . "langgraph-cli[inmem]"   # 或手动装
```

2. （可选）按需修改代码与工程配置。需要用到密钥时，创建 `.env` 文件。

```bash
cp .env.example .env
```

如果想开启 LangSmith 追踪，把 LangSmith API Key 填进 `.env`。

```text
# .env
LANGSMITH_API_KEY=lsv2...
```

3. 启动 LangGraph Server。

```shell
langgraph dev
```

更多关于 LangGraph Server 的上手内容，[看这里](https://langchain-ai.github.io/langgraph/tutorials/langgraph-platform/local-server/)。

## 如何定制

1. **定义运行时上下文**：改 `graph.py` 里的 `Context` 类，把你想按 assistant 逐个配置的参数暴露出来。比如在聊天类应用里，你可能想定义动态的系统提示词或指定使用哪个模型。关于 LangGraph 运行时上下文的更多内容，[看这里](https://langchain-ai.github.io/langgraph/agents/context/?h=context#static-runtime-context)。

2. **扩展图**：应用的核心逻辑定义在 [graph.py](./src/agent/graph.py)。改这个文件就能加新节点、新边，或调整数据流转。

## 开发

在 LangGraph Studio 里迭代图时，你可以修改历史状态，从之前的某个状态重新跑，用来调试指定节点。本地改动会通过热重载自动生效。

后续提问会延续同一个 thread。点右上角的 `+` 按钮可以新建一个全新的 thread，清空历史。

更多高级特性和示例见 [LangGraph 官方文档](https://langchain-ai.github.io/langgraph/)。这些资料能帮你把本模板改成贴合自己场景的东西，搭出更成熟的对话型智能体。

LangGraph Studio 还与 [LangSmith](https://smith.langchain.com/) 打通，提供更深入的追踪能力和团队协作能力，方便分析并优化智能体表现。
