"""手机就绪契约：ARCHITECTURE §9 的九个接口各调一次，字段名保持稳定。

手机端不依赖任何内部实现，只依赖这些接口与返回字段。所以这里刻意断言
**精确的字段集合**：以后谁改了字段名，这个测试会立刻红，而不是等 App 上线才发现。
"""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from agent.agents.base import AgentResult
from agent.core.utils import utcnow
from agent.db.models import Agent
from agent.db.session import get_session_factory
from agent.schemas.enums import AgentRunStatus, AgentStatus, SubtaskStatus, TaskStatus
from agent.schemas.task import SubtaskPlan
from agent.services.monitor import task_event_bus
from agent.services.result_service import aggregate
from agent.services.task_service import TaskService

pytestmark = pytest.mark.anyio

AGENT_FIELDS = {
    "id",
    "name",
    "adapter_type",
    "capabilities",
    "capability_descriptions",
    "enabled",
    "status",
    "max_concurrency",
    "timeout_seconds",
    "permission_ceiling",
    "last_health_at",
    "last_error",
    "load",
}
HEALTH_FIELDS = {"id", "ok", "status", "last_health_at", "last_error", "detail"}
SUBTASK_FIELDS = {
    "id",
    "seq",
    "title",
    "description",
    "capability",
    "status",
    "agent_id",
    "dependencies",
    "requires_approval",
    "approved_at",
    "started_at",
    "finished_at",
    "duration_seconds",
    "duration",
    "result_summary",
    "error",
}
RUN_FIELDS = {
    "id",
    "subtask_id",
    "subtask_title",
    "agent_id",
    "attempt",
    "status",
    "exit_code",
    "started_at",
    "finished_at",
    "duration_seconds",
    "duration",
    "output_tail",
    "error",
    "artifacts",
}
REPORT_FIELDS = {"markdown", "structured", "status"}
REPORT_STRUCTURED_FIELDS = {
    "mode",
    "goal",
    "status",
    "total",
    "completed_count",
    "failed_count",
    "files",
    "agents",
    "timeline",
    "total_duration",
    "suggestions",
}
SSE_FIELDS = {"at", "task_id", "subtask_id", "agent_id", "kind", "message"}


async def _seed_task() -> tuple[str, list[str]]:
    """注册一个 Agent，建一个带两个子任务的待审批任务。"""
    factory: async_sessionmaker[AsyncSession] = get_session_factory()
    async with factory() as session:
        session.add(
            Agent(
                id="mobile_agent",
                name="手机契约 Agent",
                adapter_type="cli",
                capabilities=["code_analysis", "code_edit"],
                config={"command": ["fake_agent.py"]},
                enabled=True,
                status=AgentStatus.ONLINE.value,
                max_concurrency=1,
                timeout_seconds=60,
            )
        )
        service = TaskService(session)
        conversation = await service.create_conversation("手机契约测试")
        task = await service.create_task("验证手机接口契约", conversation.id)
        await service.mark_planning(task)
        rows = await service.store_subtasks(
            task.id,
            [
                SubtaskPlan(
                    id="s1",
                    title="分析现状",
                    description="分析",
                    capability="code_analysis",
                    requires_approval=True,
                ),
                SubtaskPlan(
                    id="s2",
                    title="实现改动",
                    description="实现",
                    capability="code_edit",
                    depends_on=["s1"],
                ),
            ],
        )
        return task.id, [row.id for row in rows]


async def _settle(subtask_id: str, *, status: SubtaskStatus, output: str) -> None:
    """把子任务推进到终态，并留下一条 run 记录。"""
    factory: async_sessionmaker[AsyncSession] = get_session_factory()
    async with factory() as session:
        service = TaskService(session)
        await service.transition_subtask(subtask_id, SubtaskStatus.READY)
        await service.transition_subtask(subtask_id, SubtaskStatus.ASSIGNED)
        run = await service.start_run(subtask_id, "mobile_agent", 1)
        assert run is not None
        subtask = await service.get_subtask(subtask_id)
        assert subtask is not None
        subtask.started_at = utcnow() - timedelta(seconds=2)
        await session.commit()
        run_status = (
            AgentRunStatus.COMPLETED
            if status is SubtaskStatus.COMPLETED
            else AgentRunStatus.FAILED
        )
        await service.finish_run(
            run.id,
            AgentResult(
                status=run_status,
                output=output,
                exit_code=0 if status is SubtaskStatus.COMPLETED else 1,
                artifacts=["demo.py"] if status is SubtaskStatus.COMPLETED else [],
            ),
        )
        await service.set_subtask_result(subtask_id, output)
        await service.transition_subtask(subtask_id, status)


async def _read_one_sse_event(client: AsyncClient, task_id: str) -> dict[str, Any]:
    """订阅 SSE，等一条 data 事件后返回（发布方随后关闭事件流）。"""

    async def _publish_later() -> None:
        await asyncio.sleep(0.05)
        task_event_bus.publish(
            task_id,
            "subtask_completed",
            "子任务完成",
            subtask_id="sub_demo",
            agent_id="mobile_agent",
        )
        task_event_bus.close_task(task_id)

    publisher = asyncio.create_task(_publish_later())

    async def _read_all() -> list[str]:
        lines: list[str] = []
        async with client.stream("GET", f"/api/tasks/{task_id}/events") as response:
            assert response.status_code == 200
            assert "text/event-stream" in response.headers["content-type"]
            async for line in response.aiter_lines():
                if line.startswith("data:"):
                    lines.append(line)
        return lines

    try:
        data_lines = await asyncio.wait_for(_read_all(), timeout=5)
    finally:
        await publisher
    assert data_lines, "SSE 没有收到任何事件"
    return json.loads(data_lines[0][len("data:") :].strip())


async def test_mobile_api_contract(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§9 九个接口串起来各调一次，断言返回结构稳定。"""
    task_id, (first_id, second_id) = await _seed_task()
    await _settle(first_id, status=SubtaskStatus.COMPLETED, output="分析完成")
    await _settle(second_id, status=SubtaskStatus.FAILED, output="")

    from agent.agents.registry import agent_registry

    await agent_registry.load_from_db()

    # 1) GET /api/agents
    agents_response = await client.get("/api/agents")
    assert agents_response.status_code == 200
    agents = agents_response.json()
    assert len(agents) == 1
    assert set(agents[0]) == AGENT_FIELDS
    assert set(agents[0]["load"]) == {"running", "max_concurrency", "slots"}
    assert agents[0]["capabilities"] == ["code_analysis", "code_edit"]

    # 2) GET /api/agents/{id}
    detail_response = await client.get("/api/agents/mobile_agent")
    assert detail_response.status_code == 200
    assert set(detail_response.json()) == AGENT_FIELDS

    # 3) POST /api/agents/{id}/health
    health_response = await client.post("/api/agents/mobile_agent/health")
    assert health_response.status_code == 200
    health = health_response.json()
    assert set(health) == HEALTH_FIELDS
    assert health["id"] == "mobile_agent"
    assert isinstance(health["ok"], bool)

    # 4) POST /api/agents/{id}/enable、/disable
    disabled = (
        await client.post("/api/agents/mobile_agent/disable")
    ).json()
    assert set(disabled) == AGENT_FIELDS | {"message"}
    assert disabled["enabled"] is False
    assert isinstance(disabled["message"], str)
    enabled = (await client.post("/api/agents/mobile_agent/enable")).json()
    assert enabled["enabled"] is True

    # 5) GET /api/tasks/{id}/subtasks
    subtasks_response = await client.get(f"/api/tasks/{task_id}/subtasks")
    assert subtasks_response.status_code == 200
    subtasks = subtasks_response.json()
    assert len(subtasks) == 2
    for row in subtasks:
        assert set(row) == SUBTASK_FIELDS
    assert subtasks[0]["status"] == "completed"
    assert subtasks[1]["status"] == "failed"
    assert subtasks[1]["dependencies"] == [subtasks[0]["id"]]

    # 6) GET /api/tasks/{id}/runs
    runs_response = await client.get(f"/api/tasks/{task_id}/runs")
    assert runs_response.status_code == 200
    runs = runs_response.json()
    assert len(runs) == 2
    for row in runs:
        assert set(row) == RUN_FIELDS
    assert runs[0]["agent_id"] == "mobile_agent"
    assert runs[0]["attempt"] == 1
    assert runs[0]["exit_code"] == 0
    assert runs[0]["artifacts"] == ["demo.py"]

    # 7) POST /api/tasks/{id}/subtasks/{sid}/approve
    # 审批接口会触发调度；这里用假实现挡住，契约测试只关心返回结构。
    from agent.services.dispatcher import dispatcher

    monkeypatch.setattr(dispatcher, "spawn_orchestrated", lambda task_id: None)
    # 使用独立的真实待审批任务验证批准契约；上面的 task_id 已用于
    # 完成/失败子任务、AgentRun 和报告接口，不应拿已完成子任务重复审批。
    factory: async_sessionmaker[AsyncSession] = get_session_factory()
    async with factory() as session:
        service = TaskService(session)
        approval_conversation = await service.create_conversation("子任务审批契约")
        approval_task = await service.create_task(
            "验证子任务审批接口", approval_conversation.id
        )
        await service.mark_planning(approval_task)
        approval_rows = await service.store_subtasks(
            approval_task.id,
            [
                SubtaskPlan(
                    id="approval",
                    title="待审批操作",
                    description="验证批准 API 契约",
                    capability="code_edit",
                    requires_approval=True,
                )
            ],
        )
        approval_subtask_id = approval_rows[0].id
        await service.transition(approval_task, TaskStatus.AWAITING_APPROVAL)
        await service.transition_subtask(
            approval_subtask_id,
            SubtaskStatus.BLOCKED,
            error="等待子任务级审批",
        )
        approval_task_id = approval_task.id

    approve_response = await client.post(
        f"/api/tasks/{approval_task_id}/subtasks/{approval_subtask_id}/approve"
    )
    assert approve_response.status_code == 200, approve_response.text
    approved = approve_response.json()
    assert set(approved) == {"task_id", "subtask_id", "status", "message"}
    assert approved["task_id"] == approval_task_id
    assert approved["subtask_id"] == approval_subtask_id

    # 8) GET /api/tasks/{id}/report（先 404，再汇总后 200）
    early = await client.get(f"/api/tasks/{task_id}/report")
    assert early.status_code == 404
    assert "尚未完成汇总" in early.json()["detail"]

    def _no_real_llm(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("契约测试不调用真实模型")

    monkeypatch.setattr("agent.workflow.aggregator.build_llm", _no_real_llm)
    aggregated = await aggregate(task_id)

    report_response = await client.get(f"/api/tasks/{task_id}/report")
    assert report_response.status_code == 200
    report = report_response.json()
    assert set(report) == REPORT_FIELDS
    assert report["markdown"] == aggregated.markdown
    assert REPORT_STRUCTURED_FIELDS <= set(report["structured"])

    # 9) GET /api/tasks/{id}/events（SSE 取一条事件）
    task_event_bus.reset()
    event = await _read_one_sse_event(client, task_id)
    assert set(event) == SSE_FIELDS
    assert event["task_id"] == task_id
    assert event["kind"] == "subtask_completed"
    assert event["agent_id"] == "mobile_agent"
    assert event["subtask_id"] == "sub_demo"
