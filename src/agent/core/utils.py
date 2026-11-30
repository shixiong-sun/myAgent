"""通用小工具：ID 生成、时间、哈希、从模型回复里抠 JSON。

单独放一个文件，是为了让业务代码不重复写这些琐碎逻辑。
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timezone
from typing import Any, cast


def utcnow() -> datetime:
    """带时区的当前时间（统一用 UTC 存库，展示时再转本地时区）。"""
    return datetime.now(timezone.utc)


def new_id(prefix: str) -> str:
    """生成形如 task_3f2a9c1d8e7b4a56 的短 ID，比完整 UUID 好读好贴。"""
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def sha256_text(text: str) -> str:
    """文本哈希，用来做「方案指纹」和「证据完整性校验」。"""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def truncate(text: str, limit: int = 4000) -> str:
    """截断超长输出（比如 df -h 之后误跑了 cat 大文件），防止把库撑爆。"""
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n...（已截断，原长 {len(text)} 字符）"


def ensure_utc(value: datetime | None) -> datetime | None:
    """把时间统一成带时区的 UTC。

    SQLite 的 DateTime(timezone=True) 读出来经常是 naive datetime，
    直接和 utcnow() 相减会抛 TypeError，所以计算耗时前必须先补时区。
    """
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def elapsed_seconds(start: datetime | None, end: datetime | None = None) -> float | None:
    """计算两个时间点之间的秒数；起点缺失返回 None（表示「没有开始」）。"""
    start_utc = ensure_utc(start)
    if start_utc is None:
        return None
    end_utc = ensure_utc(end) or utcnow()
    return max(0.0, (end_utc - start_utc).total_seconds())


def format_duration(seconds: float | None) -> str:
    """把秒数转成中文可读耗时（给报告、API 与 CLI 共用）。"""
    if seconds is None:
        return "—"
    value = max(0.0, float(seconds))
    if value < 60:
        return f"{value:.1f} 秒"
    total = int(round(value))
    minutes, sec = divmod(total, 60)
    if minutes < 60:
        return f"{minutes} 分 {sec} 秒"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} 小时 {minutes} 分"


_JSON_OBJECT_RE = re.compile(r"\{.*\}", re.DOTALL)


def extract_json_object(text: str) -> dict[str, Any]:
    """从模型回复中抠出第一个 JSON 对象。

    为什么需要它：即使提示词要求「只输出 JSON」，模型仍可能包 ```json 代码块
    或加一句「好的，以下是方案」。直接 json.loads 会炸，所以先做宽容提取。
    """
    text = text.strip()

    # 1) 优先剥掉 ```json ... ``` 代码块围栏
    if "```" in text:
        blocks = re.findall(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
        for block in blocks:
            try:
                return cast("dict[str, Any]", json.loads(block))
            except json.JSONDecodeError:
                continue

    # 2) 直接尝试整段解析
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            return data
    except json.JSONDecodeError:
        pass

    # 3) 贪婪截取第一对花括号
    match = _JSON_OBJECT_RE.search(text)
    if match:
        try:
            return cast("dict[str, Any]", json.loads(match.group(0)))
        except json.JSONDecodeError:
            pass

    raise ValueError(f"模型回复里找不到合法 JSON：{text[:200]!r}")
