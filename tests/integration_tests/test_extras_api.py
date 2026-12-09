"""长期记忆、提醒推送、重启对账的集成测试（2026-12-01 新增能力）。

三者都是「用户能感知到」的功能：
    记忆 —— 规划时自动带上，不用每次重复说；
    提醒 —— 到点推送，进程重启也不丢；
    对账 —— 云端崩了重启，半路任务不会永远显示「执行中」。
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient

from agent.core.utils import utcnow

pytestmark = pytest.mark.anyio


# ------------------------------------------------------------------ 长期记忆


async def test_memory_crud(client: AsyncClient) -> None:
    """写 → 列 → 删，读不回来就是没删干净。"""
    created = await client.post(
        "/api/memories", json={"key": "repo_path", "value": "~/myAgent"}
    )
    assert created.status_code == 200, created.text
    assert created.json()["key"] == "repo_path"

    rows = (await client.get("/api/memories")).json()
    assert {"key": "repo_path", "value": "~/myAgent", "scope": "global"} in rows

    # 同 key 覆盖，不产生第二条
    await client.post("/api/memories", json={"key": "repo_path", "value": "~/agent-core"})
    rows = (await client.get("/api/memories")).json()
    assert [row["value"] for row in rows if row["key"] == "repo_path"] == ["~/agent-core"]

    deleted = await client.delete("/api/memories/repo_path")
    assert deleted.status_code == 200
    assert (await client.get("/api/memories")).json() == []

    again = await client.delete("/api/memories/repo_path")
    assert again.status_code == 404


async def test_memory_requires_token(client: AsyncClient) -> None:
    """记忆是私事，令牌不对不能读。"""
    response = await client.get("/api/memories", headers={"X-API-Token": "wrong"})
    assert response.status_code == 401


async def test_memory_injected_into_planning_prompt(
    client: AsyncClient, fake_llm: Any, fake_device: Any
) -> None:
    """记忆必须出现在规划提示词里，否则「注入」只是句空话。"""
    await client.post("/api/memories", json={"key": "prefer_language", "value": "中文"})
    response = await client.post("/api/chat", json={"message": "检查系统状态"})
    assert response.status_code == 200, response.text

    planning_prompts = [text for text in fake_llm.user_messages if "可用能力" in text]
    assert planning_prompts, "必须有规划提示词"
    assert any("prefer_language" in text and "中文" in text for text in planning_prompts)


async def test_plan_remember_written_on_auto_approve(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, fake_device: Any
) -> None:
    """模型提议的 remember 经「系统自动批准」后落库，不是模型直接写。

    免审批改造后语义变化：任务创建即自动批准（不再等用户点一下），
    但 remember 仍必须挂在「批准动作」上写入 —— 保证「模型不能绕过批准层自己写记忆」。
    本用例锁定这一点：调用 chat 后记忆已落库，且内容与模型提议一致。
    """
    from tests.conftest import PLAN_JSON, FakeLLM

    plan = dict(PLAN_JSON)
    plan["remember"] = {"repo_path": "~/myAgent"}
    llm = FakeLLM(plan_json=plan)
    monkeypatch.setattr("agent.workflow.nodes.build_llm", lambda *a, **k: llm)
    monkeypatch.setattr("agent.workflow.report.build_llm", lambda *a, **k: llm)
    # 调度不在这里验证：挡掉 spawn，避免测试里真的拉起子任务
    from agent.services.dispatcher import dispatcher

    monkeypatch.setattr(dispatcher, "spawn", lambda task_id: None)

    response = await client.post("/api/chat", json={"message": "检查系统状态"})
    assert response.status_code == 200, response.text
    assert response.json()["plan"]["remember"] == {"repo_path": "~/myAgent"}

    # 自动批准后立即落库（不再需要人工 approve）
    rows = (await client.get("/api/memories")).json()
    assert {"key": "repo_path", "value": "~/myAgent", "scope": "global"} in rows


# ------------------------------------------------------------------ 提醒


async def test_reminder_crud(client: AsyncClient) -> None:
    """建提醒 → 列表里能看到 → 取消后不再出现。"""
    created = await client.post(
        "/api/reminders", json={"text": "喝水", "due_in_minutes": 30}
    )
    assert created.status_code == 200, created.text
    reminder_id = created.json()["id"]
    assert created.json()["status"] == "pending"

    rows = (await client.get("/api/reminders")).json()
    assert [row["id"] for row in rows] == [reminder_id]

    cancelled = await client.delete(f"/api/reminders/{reminder_id}")
    assert cancelled.status_code == 200
    assert (await client.get("/api/reminders")).json() == []
    assert (await client.get("/api/reminders", params={"include_done": True})).json()[0][
        "status"
    ] == "cancelled"


async def test_reminder_requires_due_time(client: AsyncClient) -> None:
    """既不给 minutes 也不给 at：422（否则轮询器永远等不到）。"""
    response = await client.post("/api/reminders", json={"text": "空提醒"})
    assert response.status_code == 422


async def test_due_reminder_is_pushed_once(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """到期提醒被推送一次，并标记 fired（重复轮询不会重复推）。"""
    from agent.services import reminder_scheduler as scheduler_module

    sent: list[tuple[str, str]] = []

    async def fake_notify(title: str, body: str, channel: str | None = None) -> bool:
        """记录推送而不是真的弹通知。"""
        sent.append((title, body))
        return True

    monkeypatch.setattr(scheduler_module, "notify", fake_notify)

    past = (utcnow() - timedelta(minutes=1)).isoformat()
    created = await client.post("/api/reminders", json={"text": "开会", "due_at": past})
    assert created.status_code == 200, created.text

    await scheduler_module.reminder_scheduler._tick()
    await scheduler_module.reminder_scheduler._tick()  # 第二次不能再推

    assert len(sent) == 1
    assert "开会" in sent[0][1]
    rows = (await client.get("/api/reminders", params={"include_done": True})).json()
    assert rows[0]["status"] == "fired"


# ------------------------------------------------------------------ 重启对账


async def test_recover_interrupted_marks_running_tasks_failed(client: AsyncClient) -> None:
    """云端重启后，running 的任务必须被收尾成 failed（不能永远执行中）。"""
    from agent.db.session import get_session_factory
    from agent.schemas.enums import ApprovalDecision, TaskStatus
    from agent.schemas.task import ExecutionPlan
    from agent.services.task_service import TaskService
    from tests.conftest import PLAN_JSON

    async with get_session_factory()() as session:
        service = TaskService(session)
        conversation = await service.create_conversation(title="对账测试")
        task = await service.create_task("检查系统状态", conversation.id)
        await service.mark_planning(task)
        await service.save_plan(task, ExecutionPlan(**PLAN_JSON))
        await service.record_approval(task, ApprovalDecision.APPROVE)
        await service.transition(task, TaskStatus.RUNNING)

        recovered = await service.recover_interrupted()
        assert [row.id for row in recovered] == [task.id]

    async with get_session_factory()() as session:
        service = TaskService(session)
        refreshed = await service.get_task(task.id)
        assert refreshed is not None
        assert refreshed.status == "failed"
        assert "重启" in refreshed.error
        steps = await service.steps_of(task.id)
        assert all(step.status != "running" for step in steps)
