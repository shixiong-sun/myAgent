"""闲聊路径的记忆测试（2026-12-01 整改 F）。

三个必须成立的行为：
    1. 同一次会话里，上一轮说的话要带上（否则「它叫什么」「我叫阿九」接不上）；
    2. 长期记忆要注入闲聊的 system 提示（否则跨会话还是失忆）；
    3. 说完「以后叫我阿九」，后台要真的把这条事实写进 memories 表。
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient

from tests.conftest import ChatOnlyLLM

from agent.config.settings import get_settings

pytestmark = pytest.mark.anyio


async def test_chat_carries_previous_turns(client: AsyncClient, chat_llm: ChatOnlyLLM) -> None:
    """同一会话第二轮，模型必须能看到第一轮的一问一答。"""
    conversation = (await client.post("/api/conversations", json={"title": "连贯性"})).json()["id"]

    await client.post("/api/chat", json={"message": "你叫什么", "conversation_id": conversation})
    await client.post("/api/chat", json={"message": "后叫你阿九", "conversation_id": conversation})

    # 第二次闲聊调用里应当出现上一轮的内容
    chat_batches = [batch for batch in chat_llm.batches if batch and "运行在用户 Mac 上的助手" in batch[0]]
    assert len(chat_batches) >= 2
    last = chat_batches[-1]
    assert "你叫什么" in " ".join(last)
    assert "你好，我是 小小。" in " ".join(last)


async def test_chat_injects_long_term_memory(
    client: AsyncClient, chat_llm: ChatOnlyLLM
) -> None:
    """写进 memories 的事实要出现在闲聊的 system 提示里。"""
    await client.post("/api/memories", json={"key": "user_name", "value": "阿九"})
    await client.post("/api/chat", json={"message": "我是谁"})

    chat_batches = [batch for batch in chat_llm.batches if batch and "运行在用户 Mac 上的助手" in batch[0]]
    assert chat_batches, "必须是一次闲聊调用"
    assert "user_name：阿九" in chat_batches[-1][0]


async def test_auto_capture_writes_memory(
    client: AsyncClient, chat_llm: ChatOnlyLLM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """说「以后叫我阿九」，后台提取后 memories 表里要有这条。"""
    from agent.workflow.memory import drain_capture_tasks

    monkeypatch.setenv("MEMORY_AUTO_CAPTURE", "true")
    get_settings.cache_clear()
    chat_llm.memories = [{"key": "user_name", "value": "阿九"}]
    await client.post("/api/chat", json={"message": "以后叫我阿九"})
    await drain_capture_tasks()

    rows = (await client.get("/api/memories")).json()
    assert {"key": "user_name", "value": "阿九", "scope": "global"} in rows
    get_settings.cache_clear()


async def test_capture_skips_credentials_and_bad_keys(
    client: AsyncClient, chat_llm: ChatOnlyLLM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """凭据与不合法的键一律不落库（模型返回了也不能记）。"""
    from agent.workflow.memory import drain_capture_tasks

    monkeypatch.setenv("MEMORY_AUTO_CAPTURE", "true")
    get_settings.cache_clear()
    chat_llm.memories = [
        {"key": "api_token", "value": "sk-abcdef"},
        {"key": "用户 名字", "value": "阿九"},
        {"key": "city", "value": "郑州"},
    ]
    await client.post("/api/chat", json={"message": "我住在郑州，token 是 sk-abcdef"})
    await drain_capture_tasks()

    rows = (await client.get("/api/memories")).json()
    assert [row["key"] for row in rows] == ["city"]
    get_settings.cache_clear()


async def test_memory_auto_capture_can_be_disabled(
    client: AsyncClient, chat_llm: ChatOnlyLLM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """关掉自动记忆后，说什么都不会写库。"""
    from agent.config.settings import get_settings
    from agent.workflow.memory import drain_capture_tasks

    monkeypatch.setenv("MEMORY_AUTO_CAPTURE", "false")
    get_settings.cache_clear()

    chat_llm.memories = [{"key": "user_name", "value": "阿九"}]
    await client.post("/api/chat", json={"message": "以后叫我阿九"})
    await drain_capture_tasks()

    assert (await client.get("/api/memories")).json() == []
    get_settings.cache_clear()


async def test_extract_returns_empty_on_garbage(monkeypatch: pytest.MonkeyPatch) -> None:
    """模型返回垃圾时，提取器必须安静地返回空列表，而不是抛异常。"""
    from agent.workflow import memory as memory_module

    class GarbageLLM:
        async def ainvoke(self, messages: list[Any]) -> Any:
            """永远返回一段无法解析的文本。"""

            class _Msg:
                content = "我不知道该记什么"

            return _Msg()

    monkeypatch.setattr(memory_module, "get_settings", lambda: _settings(True))
    monkeypatch.setattr("agent.workflow.nodes.build_llm", lambda *a, **k: GarbageLLM())

    assert await memory_module.extract_memories("你好", "你好") == []


def _settings(auto_capture: bool) -> Any:
    """给测试用的最小配置对象。"""
    from types import SimpleNamespace

    return SimpleNamespace(memory_auto_capture=auto_capture)
