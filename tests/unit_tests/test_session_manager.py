"""Agent 会话管理单元测试（阶段 2）。

覆盖：创建、上下文累积与恢复、暂停/继续、人工接管、中断、非法迁移被拒、历史留痕。
用独立临时 SQLite 库，不打真实 Agent。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agent.db.models import Agent, Base
from agent.schemas.enums import SessionStatus, StateTransitionError
from agent.services.session_manager import SessionManager, SessionNotFoundError

pytestmark = pytest.mark.anyio


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """独立临时库 + 一条 agent 记录。"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'sessions.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add(Agent(id="claude_code", name="Claude", adapter_type="cli"))
        await session.commit()
    yield factory
    await engine.dispose()


async def test_create_and_resume_context(db: async_sessionmaker[AsyncSession]) -> None:
    """创建会话 → 累积上下文 → 恢复时带上 external_session_id。"""
    async with db() as session:
        manager = SessionManager(session)
        await manager.create(
            "sess_1", "claude_code", task_id="t1", external_session_id="ext_001"
        )
        await manager.save_context("sess_1", {"repo": "/tmp/repo", "step": 1})
        await manager.save_context("sess_1", {"step": 2})

        ctx = await manager.resume_context("sess_1")
        assert ctx["repo"] == "/tmp/repo"
        assert ctx["step"] == 2  # 浅合并覆盖
        assert ctx["external_session_id"] == "ext_001"
        assert ctx["session_id"] == "sess_1"


async def test_pause_resume_and_history(db: async_sessionmaker[AsyncSession]) -> None:
    """暂停 → 恢复，历史里能查到两次状态迁移。"""
    async with db() as session:
        manager = SessionManager(session)
        await manager.create("sess_2", "claude_code")
        await manager.pause("sess_2")
        assert (await manager.get("sess_2")).status == SessionStatus.PAUSED.value
        await manager.resume("sess_2")
        assert (await manager.get("sess_2")).status == SessionStatus.ACTIVE.value

        events = await manager.history("sess_2")
        kinds = [event.kind for event in events]
        assert kinds == ["created", "paused", "resumed"]
        # from/to 记的是迁移前后的真实状态
        paused = next(event for event in events if event.kind == "paused")
        assert paused.payload["from"] == "active"
        assert paused.payload["to"] == "paused"


async def test_hand_off_and_take_back(db: async_sessionmaker[AsyncSession]) -> None:
    """人工接管置 assigned_to=human，取回后清空。"""
    async with db() as session:
        manager = SessionManager(session)
        await manager.create("sess_3", "claude_code")
        await manager.hand_off("sess_3", owner="alice")
        handed = await manager.get("sess_3")
        assert handed.status == SessionStatus.HANDED_OFF.value
        assert handed.assigned_to == "alice"

        await manager.take_back("sess_3")
        taken = await manager.get("sess_3")
        assert taken.status == SessionStatus.ACTIVE.value
        assert taken.assigned_to is None


async def test_illegal_transition_rejected(db: async_sessionmaker[AsyncSession]) -> None:
    """终态不允许再迁移；非法迁移抛 StateTransitionError。"""
    async with db() as session:
        manager = SessionManager(session)
        await manager.create("sess_4", "claude_code")
        await manager.end("sess_4")
        with pytest.raises(StateTransitionError):
            await manager.resume("sess_4")
        assert (await manager.get("sess_4")).ended_at is not None


async def test_missing_session_raises(db: async_sessionmaker[AsyncSession]) -> None:
    """不存在的会话抛 SessionNotFoundError。"""
    async with db() as session:
        manager = SessionManager(session)
        with pytest.raises(SessionNotFoundError):
            await manager.pause("does_not_exist")
        assert await manager.find("does_not_exist") is None
