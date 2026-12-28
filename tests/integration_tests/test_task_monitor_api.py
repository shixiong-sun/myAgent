"""任务监控 API 集成测试：/subtasks、/runs、/report、/events(SSE)。

用 httpx ASGITransport 打真实 FastAPI 路由 + 临时 SQLite，不联网。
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
from agent.db.models import Agent, ExecutionLog
from agent.db.session import get_session_factory
from agent.schemas.enums import AgentRunStatus, AgentStatus, SubtaskStatus
from agent.schemas.task import SubtaskPlan
from agent.services.monitor import task_event_bus
from agent.services.result_service import aggregate
from agent.services.task_service import TaskService
from agent.workflow.aggregator import REPORT_SECTIONS

pytestmark = pytest.mark.anyio


async def _seed_task(plans: list[SubtaskPlan]) -> tuple[str, list[str]]:
    """建任务 + 子任务，并注册一个可用的 Agent（run 记录需要它）。"""
    factory: async_sessionmaker[AsyncSession] = get_session_factory()
    async with factory() as session:
        session.add(
            Agent(
                id="agent_api",
                name="agent_api",
                adapter_type="cli",
                capabilities=["code_analysis", "code_edit"],
                config={},
                enabled=True,
                status=AgentStatus.ONLINE.value,
                max_concurrency=1,
                timeout_seconds=60,
            )
        )
        service = TaskService(session)
        conversation = await service.create_conversation("监控 API 测试")
        task = await service.create_task("完成监控接口", conversation.id)
        await service.mark_planning(task)
        rows = await service.store_subtasks(task.id, plans)
        return task.id, [row.id for row in rows]


async def _settle(
    subtask_id: str,
    *,
    final: SubtaskStatus,
    output: str,
    error: str | None = None,
    artifacts: list[str] | None = None,
) -> None:
    """把一个子任务推进到终态（带 3 秒可读耗时）。"""
    factory: async_sessionmaker[AsyncSession] = get_session_factory()
    async with factory() as session:
        service = TaskService(session)
        await service.transition_subtask(subtask_id, SubtaskStatus.READY)
        await service.transition_subtask(subtask_id, SubtaskStatus.ASSIGNED)
        run = await service.start_run(subtask_id, "agent_api", 1)
        assert run is not None
        subtask = await service.get_subtask(subtask_id)
        assert subtask is not None
        subtask.started_at = utcnow() - timedelta(seconds=3)
        await session.commit()
        run_status = (
            AgentRunStatus.COMPLETED
            if final is SubtaskStatus.COMPLETED
            else AgentRunStatus.FAILED
        )
        await service.finish_run(
            run.id,
            AgentResult(
                status=run_status,
                output=output,
                error=error,
                exit_code=0 if final is SubtaskStatus.COMPLETED else 1,
                artifacts=artifacts or [],
            ),
        )
        await service.set_subtask_result(subtask_id, output)
        await service.transition_subtask(subtask_id, final, error=error)


def _plan(subtask_id: str, capability: str, depends_on: list[str] | None = None) -> SubtaskPlan:
    """构造子任务计划。"""
    return SubtaskPlan(
        id=subtask_id,
        title=f"子任务 {subtask_id}",
        description=f"执行 {subtask_id}",
        capability=capability,
        depends_on=depends_on or [],
    )


async def test_subtasks_endpoint_has_status_agent_dependency_duration(
    client: AsyncClient,
) -> None:
    """GET /subtasks 返回状态、Agent、依赖、耗时与结果摘要。"""
    task_id, (s1, s2) = await _seed_task(
        [_plan("s1", "code_analysis"), _plan("s2", "code_edit", ["s1"])]
    )
    await _settle(s1, final=SubtaskStatus.COMPLETED, output="分析完成")
    await _settle(s2, final=SubtaskStatus.FAILED, output="", error="实现失败")

    response = await client.get(f"/api/tasks/{task_id}/subtasks")
    assert response.status_code == 200, response.text
    rows = response.json()

    assert [row["status"] for row in rows] == ["completed", "failed"]
    assert rows[0]["agent_id"] == "agent_api"
    assert rows[1]["dependencies"] == [rows[0]["id"]]
    assert rows[0]["duration_seconds"] is not None
    assert "秒" in rows[0]["duration"]
    assert "分析完成" in rows[0]["result_summary"]
    assert rows[1]["error"] == "实现失败"


async def test_runs_endpoint_returns_tail_and_metadata(client: AsyncClient) -> None:
    """GET /runs 返回 agent/attempt/status/exit_code/耗时/输出尾部 500 字。"""
    task_id, (s1, s2) = await _seed_task(
        [_plan("s1", "code_analysis"), _plan("s2", "code_edit", ["s1"])]
    )
    long_output = "a" * 600 + "尾部标记"
    await _settle(s1, final=SubtaskStatus.COMPLETED, output="ok", artifacts=["a.py"])
    await _settle(
        s2, final=SubtaskStatus.FAILED, output=long_output, error="失败"
    )

    response = await client.get(f"/api/tasks/{task_id}/runs")
    assert response.status_code == 200, response.text
    rows = response.json()
    assert len(rows) == 2
    failed_run = rows[1]
    assert failed_run["agent_id"] == "agent_api"
    assert failed_run["attempt"] == 1
    assert failed_run["status"] == "failed"
    assert failed_run["exit_code"] == 1
    assert failed_run["duration_seconds"] is not None
    assert failed_run["output_tail"].endswith("尾部标记")
    assert len(failed_run["output_tail"]) <= 500
    assert rows[0]["artifacts"] == ["a.py"]


async def test_report_endpoint_404_before_aggregate_then_returns_markdown(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """未汇总时 /report 404（中文说明）；汇总后返回 markdown + structured + status。"""
    task_id, (s1, s2) = await _seed_task(
        [_plan("s1", "code_analysis"), _plan("s2", "code_edit", ["s1"])]
    )
    await _settle(
        s1, final=SubtaskStatus.COMPLETED, output="分析完成", artifacts=["a.py"]
    )
    await _settle(s2, final=SubtaskStatus.FAILED, output="", error="实现失败")

    early = await client.get(f"/api/tasks/{task_id}/report")
    assert early.status_code == 404
    assert "尚未完成汇总" in early.json()["detail"]

    def _no_real_llm(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("测试禁用真实模型调用")

    monkeypatch.setattr("agent.workflow.aggregator.build_llm", _no_real_llm)
    result = await aggregate(task_id)
    assert result.status.value == "partial"

    response = await client.get(f"/api/tasks/{task_id}/report")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["markdown"] == result.markdown
    assert data["structured"]["files"] == ["a.py"]
    assert data["status"]
    for section in REPORT_SECTIONS:
        assert section in data["markdown"]


async def test_events_sse_disconnect_cleans_subscription(client: AsyncClient) -> None:
    """客户端中途断开（关闭生成器）：pump 协程与总线订阅都要被清理。"""
    from agent.api.routes.tasks import _event_stream

    task_id, _ = await _seed_task([_plan("s1", "code_analysis")])
    task_event_bus.reset()

    stream = _event_stream(task_id)
    reader = asyncio.create_task(anext(stream))
    await asyncio.sleep(0.02)  # 等 pump 完成订阅
    assert task_event_bus.subscriber_count(task_id) == 1
    task_event_bus.publish(task_id, "run_log", "一行日志")

    chunk = await asyncio.wait_for(reader, timeout=2)
    assert "一行日志" in chunk

    # 模拟客户端断开：关闭 SSE 生成器 → finally 取消 pump 并退订
    await stream.aclose()
    for _ in range(100):
        if task_event_bus.subscriber_count(task_id) == 0:
            break
        await asyncio.sleep(0.01)
    assert task_event_bus.subscriber_count(task_id) == 0


async def test_events_sse_streams_event_and_ends(client: AsyncClient) -> None:
    """SSE：能取到一条事件，close_task 后流正常结束。"""
    task_id, _ = await _seed_task([_plan("s1", "code_analysis")])
    task_event_bus.reset()

    async def _publish_later() -> None:
        # 等 SSE 先完成订阅，再发布事件并结束任务流
        await asyncio.sleep(0.05)
        task_event_bus.publish(
            task_id,
            "subtask_started",
            "子任务开始",
            subtask_id="sub_1",
            agent_id="agent_api",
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

    assert len(data_lines) == 1
    event = json.loads(data_lines[0][len("data:") :].strip())
    assert event["kind"] == "subtask_started"
    assert event["task_id"] == task_id
    assert event["subtask_id"] == "sub_1"
    assert event["agent_id"] == "agent_api"
    assert event["message"] == "子任务开始"


async def test_logs_endpoint_returns_newest_limit_in_chronological_order(
    client: AsyncClient,
) -> None:
    """日志超过 limit 时应返回最新一段，并按时间正序供 UI 阅读。"""
    task_id, _ = await _seed_task([_plan("s1", "code_analysis")])
    factory: async_sessionmaker[AsyncSession] = get_session_factory()
    async with factory() as session:
        session.add_all(
            [
                ExecutionLog(
                    task_id=task_id,
                    kind="log",
                    level="info",
                    message=f"tail-{index:03d}",
                )
                for index in range(251)
            ]
        )
        await session.commit()

    response = await client.get(f"/api/tasks/{task_id}/logs?limit=200")
    assert response.status_code == 200, response.text
    rows = response.json()
    assert len(rows) == 200
    assert rows[0]["message"] == "tail-051"
    assert rows[-1]["message"] == "tail-250"
