"""跨会话检索：给一句提示，就去找以前哪个会话聊过这件事。

为什么不用 FTS5：
    实测本机 SQLite 3.50 的 trigram tokenizer 要求查询串 ≥3 个字符，
    中文两字词（「阿九」「仓库」）直接查不出来；unicode61 又把整句当一个 token。
    V1 的数据量只有几千条消息，在库里按关键词打分扫描（LIMIT 2000）是毫秒级，
    而且 SQLite / PostgreSQL 都能跑 —— 不引入索引迁移的复杂度。

检索策略：
    1. 从用户这句话里抽「候选词」：英文/数字/路径按词，中文切 2-gram（去掉含虚词的）；
    2. 扫描最近 scan_limit 条消息，按「命中词数 × 词长」打分；
    3. 默认排除当前会话（当前会话本来就是逐轮带历史的，再塞一遍是浪费）；
    4. 只返回前 N 条，压成短片段注入提示词。
"""

from __future__ import annotations

import re
from typing import Any

from agent.config.settings import get_settings
from agent.core.logging import get_logger

logger = get_logger(__name__)

# 含这些字的 2-gram 视为虚词组合，不作为检索词
_FUNCTION_CHARS = set("的了在是我你他她它吗呢吧啊和就都也很不这那个上下里说要去来把给让被对从到与及或者之其所为以于")
# 整词停用（出现频率高、区分度为零）
_STOP_WORDS = {
    "什么", "怎么", "可以", "这个", "那个", "一下", "帮我", "我的", "我们", "现在",
    "还是", "就是", "然后", "因为", "所以", "但是", "已经", "一个", "没有", "知道",
    "告诉", "记得", "之前", "上次", "以前", "刚才", "继续", "看看", "问题", "东西",
    "你好", "您好", "谢谢", "再见", "好的", "在吗", "嗯嗯", "收到",
}
_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")
_ASCII_WORD = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.\-/]{1,}")

MAX_TERMS = 10
SNIPPET_CHARS = 80


def extract_terms(text: str) -> list[str]:
    """从一句话里抽出可用于检索的关键词（中文 2-gram + 英文/路径词）。"""
    terms: list[str] = []

    for word in _ASCII_WORD.findall(text):
        lowered = word.lower()
        if len(lowered) >= 2:
            terms.append(lowered)

    for run in _CJK_RUN.findall(text):
        if len(run) <= 4:
            if run not in _STOP_WORDS:
                terms.append(run)
            continue
        for index in range(len(run) - 1):
            gram = run[index:index + 2]
            if gram in _STOP_WORDS:
                continue
            if any(ch in _FUNCTION_CHARS for ch in gram):
                continue
            terms.append(gram)

    # 去重保序，最多 MAX_TERMS 个
    seen: set[str] = set()
    unique: list[str] = []
    for term in terms:
        if term in seen:
            continue
        seen.add(term)
        unique.append(term)
        if len(unique) >= MAX_TERMS:
            break
    return unique


def _snippet(content: str, terms: list[str]) -> str:
    """截取命中词附近的片段（没命中就取开头）。"""
    flat = " ".join(content.split())
    lowered = flat.lower()
    position = -1
    for term in terms:
        found = lowered.find(term.lower())
        if found >= 0 and (position < 0 or found < position):
            position = found
    if position < 0:
        return flat[:SNIPPET_CHARS]
    start = max(0, position - SNIPPET_CHARS // 2)
    return flat[start:start + SNIPPET_CHARS]


async def search_messages(
    session: Any,
    query: str,
    limit: int = 5,
    exclude_conversation_id: str | None = None,
) -> list[dict[str, Any]]:
    """在历史消息里检索，返回按相关度排序的片段。

    Args:
        session: AsyncSession。
        query: 用户的原话（会自动抽关键词）。
        limit: 最多返回几条。
        exclude_conversation_id: 排除的会话（通常是当前会话）。

    Returns:
        [{conversation_id, conversation_title, role, snippet, created_at, score}]
    """
    from sqlalchemy import select

    from agent.db.models import Conversation, Message

    settings = get_settings()
    terms = extract_terms(query)
    if not terms:
        return []

    scan_limit = max(100, settings.retrieval_scan_limit)
    rows = (
        await session.execute(
            select(Message, Conversation.title)
            .join(Conversation, Conversation.id == Message.conversation_id)
            .where(Message.conversation_id != (exclude_conversation_id or ""))
            .order_by(Message.created_at.desc())
            .limit(scan_limit)
        )
    ).all()

    scored: list[tuple[int, Any, str]] = []
    for message, title in rows:
        content = message.content or ""
        lowered = content.lower()
        hits = [term for term in terms if term.lower() in lowered]
        if not hits:
            continue
        # 词越长越有区分度：命中「仓库」比命中「我的」有用得多。
        # 门槛是 2：一个 2 字实词命中也算有效（否则「仓库」这种两字查询永远搜不到）。
        score = sum(len(term) for term in hits)
        if score < 2:
            continue
        scored.append((score, (message, title), _snippet(content, hits)))

    scored.sort(key=lambda item: (item[0], item[1][0].created_at), reverse=True)

    results: list[dict[str, Any]] = []
    for score, (message, title), snippet in scored[:limit]:
        results.append(
            {
                "conversation_id": message.conversation_id,
                "conversation_title": title,
                "role": message.role,
                "snippet": snippet,
                "created_at": message.created_at.isoformat() if message.created_at else "",
                "score": score,
            }
        )
    return results


def format_context(results: list[dict[str, Any]]) -> str:
    """把检索结果压成提示词片段（没有命中返回空串）。"""
    if not results:
        return ""
    lines = []
    for index, row in enumerate(results, start=1):
        when = (row.get("created_at") or "")[5:16].replace("T", " ")
        speaker = "用户" if row.get("role") == "user" else "小小"
        lines.append(f"{index}. [{when} {row.get('conversation_title', '')[:12]}] {speaker}：{row.get('snippet', '')}")
    return "\n".join(lines)


async def retrieve_past_context(session: Any, query: str, conversation_id: str | None) -> str:
    """给闲聊用：检索其他会话的片段并压成文本（关闭或没命中返回空串）。"""
    settings = get_settings()
    if not settings.retrieval_enabled:
        return ""
    try:
        results = await search_messages(
            session,
            query,
            limit=settings.retrieval_limit,
            exclude_conversation_id=conversation_id,
        )
    except Exception as exc:  # noqa: BLE001 - 检索失败不能影响主流程
        logger.warning("跨会话检索失败：%s", exc)
        return ""
    return format_context(results)
