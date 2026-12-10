"""主动自动化单元测试（阶段 5）。

覆盖：规则 CRUD、启用/禁用、HMAC 验签、事件过滤、周期到期、触发动作建任务、
失败重规划建议（只建议不执行）。用独立临时 SQLite，webhook 验签用真实 hmac。
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agent.core.utils import utcnow
from agent.db.models import Base, Subtask, Task
from agent.schemas.enums import TaskStatus
from agent.services.automation_manager import (
    AutomationManager,
    WebhookRejected,
    analyze_failure,
)

pytestmark = pytest.mark.anyio


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """独立临时库。"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'auto.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


async def test_create_enable_disable_delete(db: async_sessionmaker[AsyncSession]) -> None:
    """规则默认禁用；启停/删除生效。"""
    async with db() as session:
        manager = AutomationManager(session)
        rule = await manager.create(
            "daily-check", "interval", "notify", "检查仓库",
            interval_seconds=3600,
        )
        assert rule.enabled is False
        assert rule.next_run_at is not None

        assert (await manager.set_enabled(rule.id, True)).enabled is True
        assert [row.id for row in await manager.list_rules(enabled_only=True)] == [rule.id]
        assert (await manager.set_enabled(rule.id, False)).enabled is False
        assert await manager.delete(rule.id) is True
        assert await manager.delete(rule.id) is False


async def test_create_validates_trigger_and_action(
    db: async_sessionmaker[AsyncSession],
) -> None:
    """非法触发类型/动作/周期被拒。"""
    async with db() as session:
        manager = AutomationManager(session)
        with pytest.raises(ValueError):
            await manager.create("x", "bogus", "notify", "")
        with pytest.raises(ValueError):
            await manager.create("x", "interval", "bogus", "")
        with pytest.raises(ValueError):
            await manager.create("x", "interval", "notify", "", interval_seconds=0)


async def test_webhook_hmac_and_event_filter(
    db: async_sessionmaker[AsyncSession],
) -> None:
    """HMAC 验签 + 事件过滤：签名错/事件不在清单都拒绝。"""
    secret = "webhook_secret_123"
    body = json.dumps({"action": "opened"}).encode()
    good_sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    async with db() as session:
        manager = AutomationManager(session)
        rule = await manager.create(
            "github", "webhook", "notify", "GitHub: {{event}}",
            webhook_secret=secret, event_filter="push,pull_request", enabled=True,
        )

        # 无签名 / 错签名 → 拒
        with pytest.raises(WebhookRejected):
            await manager.verify_webhook("github", "push", body, None)
        with pytest.raises(WebhookRejected):
            await manager.verify_webhook("github", "push", body, "sha256=bad")

        # 签名对但事件不在清单 → 拒
        with pytest.raises(WebhookRejected, match="过滤清单"):
            await manager.verify_webhook("github", "issues", body, good_sig)

        # 签名对且事件在清单 → 通过
        ok = await manager.verify_webhook("github", "push", body, good_sig)
        assert ok.id == rule.id

        # 未启用的规则 → 拒
        await manager.set_enabled(rule.id, False)
        with pytest.raises(WebhookRejected):
            await manager.verify_webhook("github", "push", body, good_sig)


async def test_interval_due_and_trigger_creates_task(
    db: async_sessionmaker[AsyncSession],
) -> None:
    """周期到期触发 create_task，幂等键防重复建任务。"""
    async with db() as session:
        manager = AutomationManager(session)
        rule = await manager.create(
            "nightly", "interval", "create_task", "巡检 {{trigger}}",
            interval_seconds=3600, enabled=True,
        )
        # 把 next_run_at 拨到过去
        rule.next_run_at = utcnow()
        await session.flush()

        due = await manager.due_intervals()
        assert [row.id for row in due] == [rule.id]
        assert rule.next_run_at > utcnow()  # 下次时间已推进

        run = await manager.trigger(rule, "interval")
        assert run.status == "completed"
        assert run.created_task_id is not None
        # 同一规则+触发再跑一次，幂等复用同一任务
        run2 = await manager.trigger(rule, "interval")
        assert run2.created_task_id == run.created_task_id


async def test_notify_action_does_not_fail(
    db: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    """notify 动作在 log 通道下完成，不抛异常。"""
    from agent.config.settings import get_settings

    monkeypatch.setenv("NOTIFY_CHANNEL", "log")
    get_settings.cache_clear()
    try:
        async with db() as session:
            manager = AutomationManager(session)
            rule = await manager.create("notice", "webhook", "notify", "有事件 {{event}}")
            run = await manager.trigger(rule, "webhook", event="push", payload={"x": 1})
            assert run.status == "completed"
            assert run.result["notified"] is True
    finally:
        get_settings.cache_clear()


async def test_analyze_failure_reports_suggestions(
    db: async_sessionmaker[AsyncSession],
) -> None:
    """失败重规划：分类统计 + 建议，且 auto_execute 永远 False。"""
    from agent.db.models import AgentRun

    async with db() as session:
        task = Task(
            id="task_fail", user_input="做点事", conversation_id="c1",
            user_id="u1", status=TaskStatus.FAILED.value,
        )
        session.add(task)
        session.add(
            Subtask(id="s1", task_id="task_fail", seq=1, title="失败步", status="failed")
        )
        from agent.db.models import Agent

        session.add(Agent(id="a1", name="A"))
        await session.flush()
        session.add(
            AgentRun(
                id="r1", task_id="task_fail", subtask_id="s1", agent_id="a1",
                attempt=1, status="failed", error="无可用 Agent 能处理 capability=X",
            )
        )
        await session.commit()

        subtasks = (await session.scalars(
            select(Subtask).where(Subtask.task_id == "task_fail")
        )).all()
        runs = (await session.scalars(
            select(AgentRun).where(AgentRun.task_id == "task_fail")
        )).all()
        report = analyze_failure(task, subtasks, runs)
        assert report["failed_count"] == 1
        assert report["auto_execute"] is False
        assert any("无可用 Agent" in item for item in report["suggestions"])
