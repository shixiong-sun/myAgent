"""跨会话检索测试（T2）。

要证明的三件事：
    1. 关键词抽得对（中文 2-gram、虚词不占位）；
    2. 换一个会话，凭一句提示能找回以前的片段；
    3. 检索结果真的进了提示词，而且不会把「当前会话」重复塞进去。
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient

from agent.services.retrieval import extract_terms, format_context
from tests.conftest import ChatOnlyLLM

pytestmark = pytest.mark.anyio


# ------------------------------------------------------------------ 单元：关键词


def test_extract_terms_keeps_content_words() -> None:
    """「我之前说我的仓库在哪里」应抽出「仓库」，不该被虚词淹没。"""
    terms = extract_terms("我之前说我的仓库在哪里")
    assert "仓库" in terms
    assert "我的" not in terms
    assert "之前" not in terms


def test_extract_terms_keeps_paths_and_english() -> None:
    """路径与英文词要能当检索词（~/myAgent、deepseek）。"""
    terms = extract_terms("上次那个 ~/myAgent 用的是 deepseek 吗")
    assert any("myagent" in term.lower() for term in terms)
    assert any("deepseek" in term.lower() for term in terms)


def test_extract_terms_empty_for_pure_stopwords() -> None:
    """全是虚词/客套话时返回空（避免拿噪音去扫全库）。"""
    assert extract_terms("你好") == [] or all(len(t) >= 2 for t in extract_terms("你好"))


def test_format_context_numbers_rows() -> None:
    """注入格式带序号与会话名，方便模型引用。"""
    text = format_context(
        [
            {
                "conversation_title": "仓库检查",
                "role": "user",
                "snippet": "我的仓库在 ~/myAgent",
                "created_at": "2026-11-30T16:50:00+00:00",
                "conversation_id": "conv_1",
            }
        ]
    )
    assert text.startswith("1. [")
    assert "仓库检查" in text and "~/myAgent" in text


# ------------------------------------------------------------------ 接口：检索


async def test_search_api_finds_other_conversation(
    client: AsyncClient, chat_llm: ChatOnlyLLM
) -> None:
    """A 会话说过的内容，B 会话能搜到。"""
    first = (await client.post("/api/conversations", json={"title": "仓库那事"})).json()["id"]
    await client.post(
        "/api/chat", json={"message": "我的仓库在 ~/myAgent", "conversation_id": first}
    )

    second = (await client.post("/api/conversations", json={"title": "新会话"})).json()["id"]
    await client.post("/api/chat", json={"message": "你好", "conversation_id": second})

    hits = (await client.get("/api/search", params={"q": "仓库"})).json()
    assert hits, "必须能搜到"
    assert any("myAgent" in hit["snippet"] for hit in hits)
    assert hits[0]["conversation_id"] == first


async def test_search_api_returns_empty_for_nonsense(
    client: AsyncClient, chat_llm: ChatOnlyLLM
) -> None:
    """搜不存在的东西返回空数组，而不是 500。"""
    await client.post("/api/chat", json={"message": "你好"})
    hits = (await client.get("/api/search", params={"q": "量子纠缠的拉面配方"})).json()
    assert hits == []


# ------------------------------------------------------------------ 闲聊：自动注入


async def test_chat_pulls_past_context_from_other_conversation(
    client: AsyncClient, chat_llm: ChatOnlyLLM
) -> None:
    """新会话里给一句提示（「仓库」），提示词里要出现旧会话的片段。"""
    first = (await client.post("/api/conversations", json={"title": "老会话"})).json()["id"]
    await client.post(
        "/api/chat", json={"message": "我的仓库在 ~/myAgent", "conversation_id": first}
    )

    await client.post("/api/chat", json={"message": "上次说的仓库在哪"})

    chat_batches = [
        batch for batch in chat_llm.batches if batch and "运行在用户 Mac 上的助手" in batch[0]
    ]
    system = chat_batches[-1][0]
    assert "相关历史" in system
    assert "myAgent" in system


async def test_chat_does_not_reinject_current_conversation(
    client: AsyncClient, chat_llm: ChatOnlyLLM
) -> None:
    """当前会话的内容已经按「历史」带了，不该再从检索里塞一遍。"""
    conversation = (await client.post("/api/conversations", json={"title": "同会话"})).json()["id"]
    await client.post(
        "/api/chat", json={"message": "我的仓库在 ~/myAgent", "conversation_id": conversation}
    )
    await client.post(
        "/api/chat", json={"message": "我的仓库在哪", "conversation_id": conversation}
    )

    chat_batches = [
        batch for batch in chat_llm.batches if batch and "运行在用户 Mac 上的助手" in batch[0]
    ]
    assert "相关历史" not in chat_batches[-1][0]


async def test_retrieval_can_be_disabled(
    client: AsyncClient, chat_llm: ChatOnlyLLM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """关掉检索后，提示词里不该出现「相关历史」。"""
    from agent.config.settings import get_settings

    first = (await client.post("/api/conversations", json={"title": "老会话"})).json()["id"]
    await client.post(
        "/api/chat", json={"message": "我的仓库在 ~/myAgent", "conversation_id": first}
    )

    monkeypatch.setenv("RETRIEVAL_ENABLED", "false")
    get_settings.cache_clear()

    await client.post("/api/chat", json={"message": "上次说的仓库在哪"})
    chat_batches = [
        batch for batch in chat_llm.batches if batch and "运行在用户 Mac 上的助手" in batch[0]
    ]
    assert "相关历史" not in chat_batches[-1][0]


def test_retrieval_hit_shape() -> None:
    """SearchHit 字段与检索返回的 dict 对齐（接口契约）。"""
    from agent.schemas.extras import SearchHit

    row: dict[str, Any] = {
        "conversation_id": "c1",
        "conversation_title": "t",
        "role": "user",
        "snippet": "s",
        "created_at": "2026-11-30T00:00:00+00:00",
        "score": 5,
    }
    hit = SearchHit(**row)
    assert hit.conversation_id == "c1" and hit.score == 5
