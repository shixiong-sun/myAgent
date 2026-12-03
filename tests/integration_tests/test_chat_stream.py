"""流式对话集成测试：/api/chat/stream 必须真的「边生成边推」，不是攒完一次吐。

用假模型（tests.conftest.FakeLLM.astream）切成三块，所以断言 delta 至少 3 个、
拼起来等于落库的助手消息。这条用例的价值在于：如果哪天有人把流式改回一次性返回，
delta 数量会掉到 1，测试立刻红。
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient

pytestmark = pytest.mark.anyio


def _parse_sse(raw: str) -> list[tuple[str, dict[str, Any]]]:
    """把 SSE 原文切成 [(event, data)]。"""
    import json

    events: list[tuple[str, dict[str, Any]]] = []
    name = "message"
    for line in raw.splitlines():
        if line.startswith("event: "):
            name = line[len("event: ") :].strip()
        elif line.startswith("data: "):
            events.append((name, json.loads(line[len("data: ") :])))
    return events


async def test_chat_stream_emits_deltas(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    chat_only_llm: Any,
) -> None:
    """必须借 chat_only_llm 夹具：它替换 nodes/report 的 build_llm 且意图恒为 chat。

    否则意图分类会真的去构造 ChatOpenAI（会联网、会留下跨 loop 未关闭的 httpx
    连接池，下一个用例就报 `RuntimeError: Event loop is closed` —— 踩过）。
    """
    from agent.api.routes import chat as chat_module

    # chat.py 直接 import 了 build_llm，夹具管不到它，这里单独替换成同一个假模型
    monkeypatch.setattr(chat_module, "build_llm", lambda: chat_only_llm, raising=True)

    response = await client.post("/api/chat/stream", json={"message": "你好呀"})
    assert response.status_code == 200
    events = _parse_sse(response.text)
    names = [name for name, _ in events]

    assert names[0] == "open"
    assert "meta" in names, f"缺少 meta 事件：{names}"
    assert names[-1] == "done"
    deltas = [payload["text"] for name, payload in events if name == "delta"]
    assert len(deltas) >= 3, f"只收到 {len(deltas)} 个 delta，说明没有真流式"
    streamed = "".join(deltas)
    assert streamed.strip(), "delta 拼起来是空的"

    # 落库的那条助手消息必须和流出来的内容一致（不然刷新后历史会变样）
    conversation_id = next(payload["conversation_id"] for name, payload in events if name == "meta")
    history = (await client.get(f"/api/conversations/{conversation_id}/messages")).json()
    assistant = [row for row in history if row["role"] == "assistant"]
    assert assistant, "没有落库助手消息"
    assert assistant[-1]["content"].strip() == streamed.strip()
