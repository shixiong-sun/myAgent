"""模型工厂：换模型只改一处。"""

from __future__ import annotations

from langchain_openai import ChatOpenAI

from agent.config.settings import Settings, get_settings


def build_llm(model: str | None = None, settings: Settings | None = None) -> ChatOpenAI:
    """按配置构造 DeepSeek 客户端；model 为空时用 .env 的默认模型。"""
    s = settings or get_settings()
    key = s.deepseek_api_key.get_secret_value()
    return ChatOpenAI(
        model=model or s.deepseek_model,
        api_key=s.deepseek_api_key if key else None,
        base_url=s.deepseek_base_url,
        temperature=s.temperature,
        timeout=60,
        max_retries=2,
    )
