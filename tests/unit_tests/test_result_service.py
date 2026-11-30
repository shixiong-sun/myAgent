"""结果汇总测试：状态判定、改动文件并集、耗时、失败清单与模型兜底。

用临时 SQLite 造出真实的 subtasks / agent_runs 行，再走 result_service.aggregate 的真实路径。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from langchain_core.messages import AIMessage
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agent.agents.base import AgentResult
from agent.core.utils import utcnow
from agent.db.models import Agent, Base
from agent.schemas.enums import (
    AgentRunStatus,
    AgentStatus,
    ApprovalDecision,
    SubtaskStatus,
    TaskStatus,
)
from agent.schemas.task import SubtaskPlan
from agent.services.result_service import aggregate
from agent.services.task_service import TaskService
from agent.workflow.aggregator import REPORT_SECTIONS

pytestmark = pytest.mark.anyio


class StubLLM:
    """固定返回一段 Markdown 的假模型。"""

    def __init__(self, text: str) -> None:
        """记录要返回的文本。"""
        self.text = text
        self.batches: list[list[Any]] = []

    async def ainvoke(self, messages: list[Any]) -> AIMessage:
        """记录提示词并返回固定报告。"""
        self.batches.append(messages)
        return AIMessage(content=self.text)


@pytest.fixture
async def agg_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[dict[str, Any]]:
    """独立 SQLite + 一个 approved/running 的任务和两个子任务。"""
    monkeypatch.setenv("ORCHESTRATOR_MODE", "agents")

    from agent.config.settings import get_settings

    get_settings.cache_clear()

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'agg.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(
        "agent.services.result_service.get_session_factory", lambda: factory
    )
    # 默认禁用真实模型；需要验证「模型报告」的用例自己再覆盖
    def _no_real_llm(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("测试禁用真实模型调用")

    monkeypatch.setattr("agent.workflow.aggregator.build_llm", _no_real_llm)

    async with factory() as session:
        session.add_all(
            [
                Agent(
                    id=agent_id,
                    name=agent_id,
                    adapter_type="cli",
                    capabilities=["code_analysis", "code_edit"],
                    config={},
                    enabled=True,
                    status=AgentStatus.ONLINE.value,
                    max_concurrency=1,
                    timeout_seconds=60,
                )
                for agent_id in ("agent_a", "agent_b")
            ]
        )
        service = TaskService(session)
        conversation = await service.create_conversation("汇总测试")
        task = await service.create_task("完成一次改造", conversation.id)
        await service.mark_planning(task)
        rows = await service.store_subtasks(
            task.id,
            [
                SubtaskPlan(
                    id="s1",
                    title="分析现状",
                    description="分析",
                    capability="code_analysis",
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
        await service.record_approval(task, ApprovalDecision.APPROVE)
        await service.claim_for_dispatch(task)

    yield {
        "factory": factory,
        "task_id": task.id,
        "subtask_ids": [row.id for row in rows],
    }

    await engine.dispose()
    get_settings.cache_clear()


async def _settle(
    env: dict[str, Any],
    subtask_id: str,
    agent_id: str,
    *,
    final: SubtaskStatus,
    output: str,
    artifacts: list[str] | None = None,
    meta: dict[str, Any] | None = None,
    error: str | None = None,
    seconds: float = 3.0,
    attempt: int = 1,
) -> None:
    """把子任务推进到指定终态（走真实状态机与 run 落库）。"""
    factory: async_sessionmaker[AsyncSession] = env["factory"]
    async with factory() as session:
        service = TaskService(session)
        if attempt == 1:
            await service.transition_subtask(subtask_id, SubtaskStatus.READY)
            await service.transition_subtask(subtask_id, SubtaskStatus.ASSIGNED)
        run = await service.start_run(subtask_id, agent_id, attempt)
        assert run is not None
        subtask = await service.get_subtask(subtask_id)
        assert subtask is not None
        # 把开始时间往前拨，验证「耗时可读」
        subtask.started_at = utcnow() - timedelta(seconds=seconds)
        await session.commit()

        run_status = {
            SubtaskStatus.COMPLETED: AgentRunStatus.COMPLETED,
            SubtaskStatus.FAILED: AgentRunStatus.FAILED,
            SubtaskStatus.TIMEOUT: AgentRunStatus.TIMEOUT,
        }[final]
        await service.finish_run(
            run.id,
            AgentResult(
                status=run_status,
                output=output,
                error=error,
                exit_code=0 if final is SubtaskStatus.COMPLETED else 1,
                artifacts=artifacts or [],
                meta=meta or {},
            ),
        )
        await service.set_subtask_result(subtask_id, output)
        await service.transition_subtask(subtask_id, final, error=error)


async def _persisted(env: dict[str, Any]) -> Any:
    """用新会话读取任务，确认 aggregate/result_summary/report 已落库。"""
    factory: async_sessionmaker[AsyncSession] = env["factory"]
    async with factory() as session:
        return await TaskService(session).get_task(env["task_id"])


async def test_all_success_aggregates_to_succeeded(
    agg_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """全部成功 → SUCCEEDED；模型报告被采用并落库。"""
    s1, s2 = agg_env["subtask_ids"]
    stub = StubLLM("## 总体结论\n全部完成，报告来自模型。")
    monkeypatch.setattr("agent.workflow.aggregator.build_llm", lambda *a, **k: stub)

    await _settle(
        agg_env, s1, "agent_a", final=SubtaskStatus.COMPLETED,
        output="分析完成", artifacts=["a.py"], meta={"artifacts": ["m.py"]},
    )
    await _settle(
        agg_env, s2, "agent_b", final=SubtaskStatus.COMPLETED,
        output="实现完成", artifacts=["b.py", "a.py"],
    )

    result = await aggregate(agg_env["task_id"])

    assert result.status is TaskStatus.SUCCEEDED
    assert result.structured["completed_count"] == 2
    assert result.structured["failed_count"] == 0
    assert result.structured["all_completed"] is True
    assert result.markdown == stub.text
    assert stub.batches, "必须真的调用模型"

    task = await _persisted(agg_env)
    assert task.aggregate == result.structured
    assert task.result_summary == stub.text
    assert task.report == stub.text


async def test_files_union_and_duration_readable(agg_env: dict[str, Any]) -> None:
    """改动文件取所有 run 的并集（meta.artifacts + result.artifacts），耗时可读。"""
    s1, s2 = agg_env["subtask_ids"]
    await _settle(
        agg_env, s1, "agent_a", final=SubtaskStatus.COMPLETED,
        output="分析完成", artifacts=["a.py"], meta={"artifacts": ["m.py"]},
        seconds=5.0,
    )
    await _settle(
        agg_env, s2, "agent_b", final=SubtaskStatus.COMPLETED,
        output="实现完成", artifacts=["b.py", "a.py"], seconds=2.0,
    )

    result = await aggregate(agg_env["task_id"])

    assert result.structured["files"] == ["m.py", "a.py", "b.py"]
    timeline = result.structured["timeline"]
    first = timeline[0]
    assert first["duration_seconds"] is not None
    assert first["duration_seconds"] >= 4.5
    assert "秒" in first["duration"]
    assert result.structured["total_duration"] != "—"


async def test_partial_failure_fallback_report_contains_failed_item(
    agg_env: dict[str, Any]
) -> None:
    """部分失败 → PARTIAL；模型异常时兜底报告仍含六段且列出失败项。"""
    s1, s2 = agg_env["subtask_ids"]
    await _settle(
        agg_env, s1, "agent_a", final=SubtaskStatus.COMPLETED, output="这一步成功"
    )
    await _settle(
        agg_env, s2, "agent_b", final=SubtaskStatus.FAILED,
        output="", error="编译失败：缺少依赖",
    )

    result = await aggregate(agg_env["task_id"])

    assert result.status is TaskStatus.PARTIAL
    assert result.structured["failed_count"] == 1
    markdown = result.markdown
    for section in REPORT_SECTIONS:
        assert section in markdown
    assert "编译失败：缺少依赖" in markdown
    assert "实现改动" in markdown


async def test_all_failed_aggregates_to_failed(agg_env: dict[str, Any]) -> None:
    """全部失败 → FAILED。"""
    s1, s2 = agg_env["subtask_ids"]
    await _settle(
        agg_env, s1, "agent_a", final=SubtaskStatus.FAILED, output="", error="失败一"
    )
    await _settle(
        agg_env, s2, "agent_b", final=SubtaskStatus.TIMEOUT, output="", error="超时二"
    )

    result = await aggregate(agg_env["task_id"])

    assert result.status is TaskStatus.FAILED
    assert result.structured["completed_count"] == 0
    assert result.structured["timeout_count"] == 1
    assert "全部失败" in result.markdown


async def test_retry_and_agent_usage_counts(agg_env: dict[str, Any]) -> None:
    """同一子任务重试两次：retry_count 与各 Agent 用量统计正确。"""
    s1, s2 = agg_env["subtask_ids"]
    factory: async_sessionmaker[AsyncSession] = agg_env["factory"]

    # 重试期间子任务保持 running（真实 dispatcher 的行为），只换 run
    async with factory() as session:
        service = TaskService(session)
        await service.transition_subtask(s1, SubtaskStatus.READY)
        await service.transition_subtask(s1, SubtaskStatus.ASSIGNED)
        first = await service.start_run(s1, "agent_a", 1)
        assert first is not None
        await service.finish_run(
            first.id,
            AgentResult(
                status=AgentRunStatus.TIMEOUT, output="", error="第一次超时"
            ),
        )
        second = await service.start_run(s1, "agent_b", 2)
        assert second is not None
        await service.finish_run(
            second.id,
            AgentResult(
                status=AgentRunStatus.COMPLETED, output="重试成功", exit_code=0
            ),
        )
        await service.set_subtask_result(s1, "重试成功")
        await service.transition_subtask(s1, SubtaskStatus.COMPLETED)

    await _settle(
        agg_env, s2, "agent_a", final=SubtaskStatus.COMPLETED, output="完成"
    )

    result = await aggregate(agg_env["task_id"])

    assert result.structured["retry_count"] == 1
    agents = {item["agent_id"]: item for item in result.structured["agents"]}
    assert agents["agent_a"]["runs"] == 2
    assert agents["agent_b"]["runs"] == 1
    assert agents["agent_b"]["retries"] == 1
    assert agents["agent_b"]["completed"] == 1
