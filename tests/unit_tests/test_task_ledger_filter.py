"""任务台账过滤：调度卡不许混进「最近任务」。

为什么要测：卡本身也是 `tasks` 表里的一行（`intent='dispatch_card'`），
不显式排除的话「最近任务」列表会一半是卡，手机端任务列表同理。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from agent.db.models import Base
from agent.services.dispatch_board import CARD_INTENT, CardSpec, DispatchBoard
from agent.services.task_service import DISPATCH_CARD_INTENT, TaskService

pytestmark = pytest.mark.anyio


async def _make_factory(
    tmp_path: Path, name: str
) -> tuple[AsyncEngine, async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / name}", connect_args={"timeout": 30}
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


def _spec() -> CardSpec:
    return CardSpec(
        round_name="R2",
        card_id="R2-T3",
        title="dispatch 台账过滤卡片",
        why="卡混在用户任务列表里，分不清谁是谁",
        acceptance=["最近任务里看不到卡", "--cards 能看到"],
        timebox_min=10,
        branch="r2-t3-ledger-filter",
        role="学习 / 优化",
        handle="@xiaoxiao",
    )


async def test_list_tasks_hides_dispatch_cards_by_default(tmp_path: Path) -> None:
    engine, factory = await _make_factory(tmp_path, "ledger.db")
    try:
        async with factory() as session:
            service = TaskService(session)
            conversation = await service.create_conversation("测试会话")
            await service.create_task("看一下本机磁盘", conversation.id)
            await service.create_task("读一下 a.py", conversation.id)

        async with factory() as session:
            await DispatchBoard(session).create_card(_spec())

        async with factory() as session:
            visible = await TaskService(session).list_tasks(limit=50)
        assert [task.intent for task in visible] == ["execute_task", "execute_task"]

        async with factory() as session:
            everything = await TaskService(session).list_tasks(limit=50, include_cards=True)
        assert len(everything) == 3
        assert sum(1 for task in everything if task.intent == CARD_INTENT) == 1

        # 状态过滤与卡片过滤要能同时生效
        async with factory() as session:
            pending = await TaskService(session).list_tasks(limit=50, status="pending")
        assert all(task.intent != CARD_INTENT for task in pending)
    finally:
        await engine.dispose()


def test_intent_constant_matches_dispatch_board() -> None:
    """两份常量必须一致：不一致就会「过滤了但没滤掉」，而且不会报错。"""
    assert DISPATCH_CARD_INTENT == CARD_INTENT == "dispatch_card"
