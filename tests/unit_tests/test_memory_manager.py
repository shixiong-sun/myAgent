"""个人记忆系统单元测试（阶段 4）。

覆盖：带来源写入、敏感信息拒绝、置信度只升不降、过期过滤与遗忘、
用户确认、项目记忆聚合、作用域列举。用独立临时 SQLite。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agent.core.utils import utcnow
from agent.db.models import Base
from agent.services.memory_manager import MemoryManager, SensitiveMemoryError

pytestmark = pytest.mark.anyio


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """独立临时库。"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'mem.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


async def test_remember_with_source_and_confidence(
    db: async_sessionmaker[AsyncSession],
) -> None:
    """写入带来源/置信度，recall 能读到。"""
    async with db() as session:
        manager = MemoryManager(session)
        await manager.remember(
            "repo_path", "~/myAgent", scope="project:myagent",
            source="conversation", confidence=0.7,
        )
        rows = await manager.recall(scope="project:myagent")
        assert len(rows) == 1
        assert rows[0].source == "conversation"
        assert rows[0].confidence == 0.7
        assert await manager.project_context("myagent") == {"repo_path": "~/myAgent"}


async def test_sensitive_memory_rejected(db: async_sessionmaker[AsyncSession]) -> None:
    """敏感信息（凭据）拒绝写入，不污染长期记忆。"""
    async with db() as session:
        manager = MemoryManager(session)
        with pytest.raises(SensitiveMemoryError):
            await manager.remember("api_key", "sk-123456")
        with pytest.raises(SensitiveMemoryError):
            await manager.remember("密码", "hunter2")
        assert await manager.recall() == []


async def test_confidence_never_downgraded_by_low_source(
    db: async_sessionmaker[AsyncSession],
) -> None:
    """用户显式确认（1.0）不会被后续低置信度模型提取（0.6）降级。"""
    async with db() as session:
        manager = MemoryManager(session)
        await manager.remember("city", "深圳", source="explicit", confidence=1.0)
        await manager.remember("city", "深圳", source="conversation", confidence=0.6)
        rows = await manager.recall()
        assert rows[0].confidence == 1.0

        # recall 默认过滤低置信度（< 0.5）
        await manager.remember("guess", "可能是 X", source="conversation", confidence=0.3)
        assert "guess" not in {row.key for row in await manager.recall()}
        assert "guess" in {row.key for row in await manager.recall(min_confidence=0.0)}


async def test_forget_and_expired(
    db: async_sessionmaker[AsyncSession],
) -> None:
    """用户遗忘单条 + 过期自动遗忘。"""
    async with db() as session:
        manager = MemoryManager(session)
        await manager.remember("keep", "保留")
        await manager.remember("drop", "删掉")
        assert await manager.forget("drop") is True
        assert await manager.forget("drop") is False

        # 一条过期记忆
        row = await manager.remember("expired", "会忘掉", ttl_days=1)
        row.expires_at = utcnow() - timedelta(days=1)
        await session.flush()
        assert "expired" not in {m.key for m in await manager.recall()}
        deleted = await manager.forget_expired()
        assert deleted == 1
        assert {m.key for m in await manager.recall()} == {"keep"}


async def test_confirm_raises_confidence(
    db: async_sessionmaker[AsyncSession],
) -> None:
    """用户确认把置信度升到 1.0 并记录时间。"""
    async with db() as session:
        manager = MemoryManager(session)
        await manager.remember("nick", "阿九", source="conversation", confidence=0.6)
        row = await manager.confirm("nick")
        assert row is not None
        assert row.confidence == 1.0
        assert row.last_confirmed_at is not None
        assert await manager.confirm("not_exist") is None


async def test_scopes_and_prompt_text(
    db: async_sessionmaker[AsyncSession],
) -> None:
    """作用域列举 + 提示词文本只含可信记忆。"""
    async with db() as session:
        manager = MemoryManager(session)
        await manager.remember("repo", "~/myAgent", scope="project:myagent")
        await manager.remember("lang", "中文", scope="global")
        assert set(await manager.all_scopes()) == {"global", "project:myagent"}
        prompt = await manager.prompt_text()
        assert "中文" in prompt
        assert "repo" not in prompt  # 不同 scope
