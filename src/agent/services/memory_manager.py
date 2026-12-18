"""个人记忆系统（阶段 4）。

为什么需要这一层：
    现有 Memory 表只有 key/value/scope，缺来源、置信度、遗忘机制。用户明确要求
    「记忆需要有来源、避免错误信息污染长期记忆、支持查看管理、敏感信息未经授权不存」。
    MemoryManager 在原表上补这些能力，不重复造存储：

    1. 来源（source）：conversation / task / explicit / system，写入必带；
    2. 置信度（confidence）：模型提取的（conversation）默认较低，用户显式说的为 1.0；
       recall 默认过滤低置信度与过期项，避免错误信息污染提示词；
    3. 遗忘（forget / forget_expired）：用户可删单条，也可清理过期项；
    4. 敏感过滤：复用 workflow.memory 的 _is_sensitive，绝不把凭据写进库；
    5. 项目记忆：scope="project:<name>"，聚合工作区上下文。

    与 TaskService.set_memory 的关系：后者仍可用（走默认 source=explicit、confidence=1），
    本服务是增强入口，不破坏旧 API / CLI。
"""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agent.core.logging import get_logger
from agent.core.utils import new_id, utcnow
from agent.db.models import Memory
from agent.services.task_service import DEFAULT_USER_ID
from agent.workflow.memory import _is_sensitive

logger = get_logger(__name__)

# 低于此置信度的记忆默认不注入提示词（避免模型乱记的东西污染长期上下文）
DEFAULT_MIN_CONFIDENCE = 0.5
VALID_SOURCES = frozenset({"conversation", "task", "explicit", "system"})


class MemoryConflictError(ValueError):
    """非显式记忆提取试图覆盖已有事实。"""


class SensitiveMemoryError(ValueError):
    """试图保存敏感信息（凭据等）。"""


class MemoryManager:
    """带来源 / 置信度 / 遗忘的个人记忆管理。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定数据库会话。"""
        self.session = session

    async def remember(
        self,
        key: str,
        value: str,
        *,
        scope: str = "global",
        source: str = "explicit",
        confidence: float = 1.0,
        ttl_days: int | None = None,
        overwrite: bool = False,
    ) -> Memory:
        """写一条带来源的记忆（同 scope+key 覆盖，敏感信息直接拒绝）。

        confidence 只在覆盖时若更高才更新 —— 用户显式确认（1.0）不会被
        后续一次模型提取（0.6）降级，这是「避免错误信息污染长期记忆」的关键。
        """
        if not key.strip():
            raise ValueError("记忆 key 不能为空")
        if source not in VALID_SOURCES:
            raise ValueError(f"未知记忆来源：{source}（允许：{', '.join(sorted(VALID_SOURCES))}）")
        if _is_sensitive(key) or _is_sensitive(value):
            raise SensitiveMemoryError(f"拒绝保存疑似凭据的记忆：{key}")

        confidence = max(0.0, min(1.0, float(confidence)))
        expires_at = utcnow() + timedelta(days=ttl_days) if ttl_days and ttl_days > 0 else None

        row = await self.session.scalar(
            select(Memory).where(
                Memory.user_id == DEFAULT_USER_ID,
                Memory.scope == scope,
                Memory.key == key,
            )
        )
        if row is None:
            row = Memory(
                id=new_id("mem"),
                user_id=DEFAULT_USER_ID,
                scope=scope,
                key=key,
                value=value,
                source=source,
                confidence=confidence,
                expires_at=expires_at,
            )
            self.session.add(row)
        else:
            if row.value != value and source != "explicit" and not overwrite:
                raise MemoryConflictError(
                    f"记忆键 {key} 已存在不同内容；非显式提取不能覆盖，请先由用户确认"
                )
            row.value = value
            row.source = source
            # 置信度只升不降（除非新值也是显式来源）
            if confidence >= row.confidence or source == "explicit":
                row.confidence = confidence
            row.expires_at = expires_at
            row.updated_at = utcnow()
        await self.session.flush()
        return row

    async def recall(
        self,
        *,
        scope: str = "global",
        min_confidence: float = DEFAULT_MIN_CONFIDENCE,
        include_expired: bool = False,
    ) -> list[Memory]:
        """读取记忆：默认排除低置信度与过期项，按置信度/更新时间排序。"""
        stmt = select(Memory).where(
            Memory.user_id == DEFAULT_USER_ID,
            Memory.scope == scope,
            Memory.confidence >= min_confidence,
        )
        if not include_expired:
            stmt = stmt.where(
                (Memory.expires_at.is_(None)) | (Memory.expires_at > utcnow())
            )
        stmt = stmt.order_by(Memory.confidence.desc(), Memory.updated_at.desc())
        return list((await self.session.scalars(stmt)).all())

    async def prompt_text(self, scope: str = "global", limit: int = 20) -> str:
        """把可信记忆压成提示词片段（供规划器注入）。"""
        rows = await self.recall(scope=scope)
        if not rows:
            return "（暂无）"
        return "\n".join(f"- {row.key}：{row.value}" for row in rows[:limit])

    async def confirm(self, key: str, scope: str = "global") -> Memory | None:
        """用户确认一条记忆：置信度升到 1.0，刷新最后确认时间。"""
        row = await self.session.scalar(
            select(Memory).where(
                Memory.user_id == DEFAULT_USER_ID,
                Memory.scope == scope,
                Memory.key == key,
            )
        )
        if row is None:
            return None
        row.confidence = 1.0
        row.last_confirmed_at = utcnow()
        row.updated_at = utcnow()
        await self.session.flush()
        return row

    async def forget(self, key: str, scope: str = "global") -> bool:
        """遗忘单条（真删，用户有权让系统忘掉）。"""
        row = await self.session.scalar(
            select(Memory).where(
                Memory.user_id == DEFAULT_USER_ID,
                Memory.scope == scope,
                Memory.key == key,
            )
        )
        if row is None:
            return False
        await self.session.delete(row)
        await self.session.flush()
        return True

    async def forget_expired(self) -> int:
        """清理所有过期记忆，返回删除条数（遗忘机制）。"""
        rows = (
            await self.session.scalars(
                select(Memory).where(
                    Memory.user_id == DEFAULT_USER_ID,
                    Memory.expires_at.is_not(None),
                    Memory.expires_at <= utcnow(),
                )
            )
        ).all()
        for row in rows:
            await self.session.delete(row)
        await self.session.flush()
        return len(rows)

    async def project_context(self, project: str) -> dict[str, str]:
        """项目记忆聚合：读 scope=project:<name> 下的全部可信记忆。"""
        rows = await self.recall(scope=f"project:{project}")
        return {row.key: row.value for row in rows}

    async def all_scopes(self) -> list[str]:
        """列出所有作用域（用户查看/管理用）。"""
        rows = await self.session.scalars(
            select(Memory.scope)
            .where(Memory.user_id == DEFAULT_USER_ID)
            .distinct()
            .order_by(Memory.scope)
        )
        return list(rows.all())
