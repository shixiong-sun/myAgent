"""记忆与提醒的数据结构（Pydantic）。

放在单独文件里，避免 schemas/task.py 越堆越大：
    任务相关的模型变化慢，记忆/提醒是后加的能力，分开更好 review。
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field, model_validator


class MemoryItem(BaseModel):
    """一条长期记忆（key-value）。"""

    key: str = Field(description="记忆的键，如 repo_path / prefer_language")
    value: str = Field(description="记忆的值")
    scope: str = Field(default="global", description="作用域，默认 global")


class MemoryCreate(BaseModel):
    """写一条记忆（同 key 覆盖）。"""

    key: str = Field(min_length=1, max_length=128, description="键")
    value: str = Field(default="", max_length=4000, description="值")
    scope: str = Field(default="global", max_length=32, description="作用域")

    @model_validator(mode="after")
    def _check_key(self) -> MemoryCreate:
        """禁止空白键与带换行的键（键会被塞进提示词，必须干净）。"""
        if not self.key.strip():
            raise ValueError("key 不能为空")
        if "\n" in self.key:
            raise ValueError("key 不能包含换行")
        return self


class ReminderCreate(BaseModel):
    """建一条提醒：`due_in_minutes` 与 `due_at` 二选一。"""

    text: str = Field(min_length=1, max_length=500, description="提醒内容")
    due_in_minutes: int | None = Field(
        default=None, ge=1, le=10080, description="多少分钟后提醒（最长 7 天）"
    )
    due_at: datetime | None = Field(default=None, description="绝对到期时间（ISO 8601）")
    channel: str | None = Field(
        default=None, max_length=16, description="推送通道覆盖：macos / webhook / log"
    )

    @model_validator(mode="after")
    def _check_due(self) -> ReminderCreate:
        """必须给出一种到期时间，否则轮询器永远等不到。"""
        if self.due_in_minutes is None and self.due_at is None:
            raise ValueError("due_in_minutes 与 due_at 至少给一个")
        return self


class SearchHit(BaseModel):
    """一条跨会话检索结果（命中片段的简短上下文）。"""

    conversation_id: str
    conversation_title: str = ""
    role: str = ""
    snippet: str = ""
    created_at: str = ""
    score: int = 0


class ReminderItem(BaseModel):
    """一条提醒（返回给客户端）。"""

    id: str
    text: str
    due_at: datetime
    status: str
    channel: str = ""
    fired_at: datetime | None = None

    @classmethod
    def from_row(cls, row: object) -> ReminderItem:
        """从 ORM 行构造（避免到处重复写字段映射）。"""
        return cls(
            id=str(getattr(row, "id")),
            text=str(getattr(row, "text")),
            due_at=getattr(row, "due_at"),
            status=str(getattr(row, "status")),
            channel=str(getattr(row, "channel") or ""),
            fired_at=getattr(row, "fired_at"),
        )
