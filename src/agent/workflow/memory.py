"""闲聊后的自动记忆提取：把「以后叫我阿九」这类事实真正存下来。

为什么单独一层（而不是塞进 chat_node）：
    节点只负责「怎么回答」，回答完的副作用交给服务层。
    这里做的事是「读一段对话 → 判断什么值得长期记 → 写记忆表」，
    放后台跑，用户不等它。

两条硬约束：
    1. **绝不阻塞回复**：调用方 create_task 丢后台，任何异常只记日志；
    2. **绝不记敏感信息**：密码/token/密钥这类，即使模型返回也直接丢。
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

from agent.config.settings import get_settings
from agent.core.logging import get_logger
from agent.workflow.prompts import MEMORY_EXTRACT_SYSTEM, MEMORY_EXTRACT_USER

logger = get_logger(__name__)

# 合法的记忆键：英文、数字、下划线、点、横线（会被拼进提示词，必须干净）
_KEY_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9_.-]{0,63}$")
# 硬过滤：命中这些词的键/值一律不记（宁可少记，也不能把凭据写进库）
_SENSITIVE_WORDS = (
    "password", "passwd", "token", "api_key", "apikey", "secret", "private_key",
    "密码", "密钥", "令牌", "凭据",
)

# 后台任务强引用集合：不存引用的话，事件循环可能提前回收任务
_capture_tasks: set[asyncio.Task[Any]] = set()


def _is_sensitive(text: str) -> bool:
    """判断文本里是否含凭据类关键词。"""
    lowered = text.lower()
    return any(word in lowered for word in _SENSITIVE_WORDS)


def _clean_items(payload: dict[str, Any]) -> list[tuple[str, str]]:
    """把模型输出清洗成可安全入库的 (key, value) 列表。"""
    raw_items = payload.get("memories")
    if not isinstance(raw_items, list):
        return []

    cleaned: list[tuple[str, str]] = []
    seen: set[str] = set()
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "").strip()
        value = str(item.get("value") or "").strip()
        if not key or not value:
            continue
        if not _KEY_RE.match(key):
            logger.warning("记忆键不合法，已丢弃：%r", key)
            continue
        if len(value) > 500:
            value = value[:500]
        if _is_sensitive(key) or _is_sensitive(value):
            logger.info("疑似凭据，拒绝写入记忆：%s", key)
            continue
        if key in seen:
            continue
        seen.add(key)
        cleaned.append((key, value))
    return cleaned


async def extract_memories(user_input: str, reply: str) -> list[tuple[str, str]]:
    """让模型从一轮对话里挑出值得长期记住的事实（失败返回空列表）。"""
    settings = get_settings()
    if not settings.memory_auto_capture:
        return []
    if not user_input.strip():
        return []

    # 延迟导入：nodes 会拉起 langgraph，测试里也更容易 monkeypatch build_llm
    from agent.workflow.nodes import ask_json

    try:
        payload = await ask_json(
            system=MEMORY_EXTRACT_SYSTEM,
            user=MEMORY_EXTRACT_USER.format(user_input=user_input, reply=reply[:1500]),
            retries=0,  # 记忆提取失败就失败，不值得为一个后台副作用重试三次
        )
    except Exception as exc:  # noqa: BLE001 - 后台副作用绝不能影响主流程
        logger.info("记忆提取跳过（%s）", exc)
        return []

    return _clean_items(payload)


async def capture_memories(user_input: str, reply: str) -> list[str]:
    """提取并写入记忆表，返回实际写入的键。"""
    items = await extract_memories(user_input, reply)
    if not items:
        return []

    from agent.db.session import get_session_factory
    from agent.services.task_service import TaskService

    written: list[str] = []
    try:
        async with get_session_factory()() as session:
            service = TaskService(session)
            for key, value in items:
                if await service.set_memory(key, value):
                    written.append(key)
        logger.info("自动记忆：写入 %s", "、".join(written))
    except Exception as exc:  # noqa: BLE001 - 写失败也不能影响用户
        logger.warning("自动记忆写入失败：%s", exc)
    return written


def spawn_capture(user_input: str, reply: str) -> None:
    """在后台启动一次记忆提取（不阻塞回复）。"""
    if not get_settings().memory_auto_capture:
        return
    task = asyncio.create_task(
        capture_memories(user_input, reply), name="memory-capture"
    )
    _capture_tasks.add(task)
    task.add_done_callback(_capture_tasks.discard)


async def drain_capture_tasks() -> None:
    """等所有后台记忆任务跑完（测试与优雅退出用）。"""
    if not _capture_tasks:
        return
    await asyncio.gather(*list(_capture_tasks), return_exceptions=True)
