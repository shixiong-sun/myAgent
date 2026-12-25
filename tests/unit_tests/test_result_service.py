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
        agg_env, s1, "agent_a", final=SubtaskStatus.COMPLETED,
        output="这一步完成：已逐项核对目标代码的正确性，未发现阻塞问题，并给出三条改进建议。"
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


# ---------------------------------------------------------------- R3-T3 假成功回归
# 两组产出都来自真链路，不是编的：
#   · codex 自述失败 —— 本次三 Agent 派发实测 task_e15aa253872443a2 的 output 原文；
#   · df -h 表格 —— REALCHAIN-REPORT.md B2 的 task_712a3a0c，三个子任务各跑一次 df -h，
#     目标却是「只读检查某目录」，报告自称无实质产出、任务仍 succeeded。
_CODEX_GIVE_UP_OUTPUT = (
    "未修改任何文件；未产生改动路径。请修复命令沙箱，"
    "或直接提供 a.py 的完整内容后重试。"
)
_DF_TABLE_OUTPUT = (
    "Filesystem      Size  Used Avail Use% Mounted on\n"
    "/dev/disk1s1   932G  401G  521G  44% /\n"
)


async def test_codex_give_up_output_downgrades_to_partial(
    agg_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """exit_code=0 但产出是「请修复沙箱」→ PARTIAL + 报告标红，不许绿灯。"""
    s1, s2 = agg_env["subtask_ids"]
    stub = StubLLM("## 总体结论\n模型说全部成功（故意漏标可疑，靠代码兜底）。")
    monkeypatch.setattr("agent.workflow.aggregator.build_llm", lambda *a, **k: stub)

    await _settle(
        agg_env, s1, "agent_a", final=SubtaskStatus.COMPLETED,
        output="分析完成：目标函数的算法复杂度为 O(1)，逻辑清晰，未发现异常分支，可以安全合入。",
    )
    await _settle(
        agg_env, s2, "agent_b", final=SubtaskStatus.COMPLETED,
        output=_CODEX_GIVE_UP_OUTPUT,
    )

    result = await aggregate(agg_env["task_id"])

    assert result.status is TaskStatus.PARTIAL, "假成功必须降级，不能 succeeded"
    assert result.structured["suspicious_count"] == 1
    assert result.structured["all_completed"] is True, "子任务状态仍是 completed"
    assert result.structured["completed_count"] == 2
    suspicious_item = result.structured["suspicious"][0]
    assert suspicious_item["id"] == s2
    assert "自述无法完成" in suspicious_item["suspicious_reason"]
    # 模型漏标时代码侧必须补红
    assert "⚠️" in result.markdown
    assert "产出可疑" in result.markdown
    assert _CODEX_GIVE_UP_OUTPUT[:12] not in result.markdown or "产出可疑" in result.markdown

    # aggregate() 只落结构化结论与报告，终态由 dispatcher._aggregate() 走状态机设；
    # 这里确认落库的是「建议状态 + 可疑清单」，状态机的接线由调度器测试覆盖。
    task = await _persisted(agg_env)
    assert task.aggregate["status"] == TaskStatus.PARTIAL.value
    assert task.aggregate["suspicious_count"] == 1


async def test_all_suspicious_downgrades_to_failed(
    agg_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """全部子任务都假成功 → FAILED（一个有效交付都没有）。"""
    s1, s2 = agg_env["subtask_ids"]
    monkeypatch.setattr(
        "agent.workflow.aggregator.build_llm", lambda *a, **k: StubLLM("## 总体结论\n全部成功。")
    )
    for sid in (s1, s2):
        await _settle(
            agg_env, sid, "agent_a", final=SubtaskStatus.COMPLETED,
            output=_CODEX_GIVE_UP_OUTPUT,
        )

    result = await aggregate(agg_env["task_id"])

    assert result.status is TaskStatus.FAILED
    assert result.structured["suspicious_count"] == 2
    assert "产出可疑（2 项）" in result.markdown


async def test_df_table_mismatch_downgrades_to_partial(
    agg_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """真链路 B2：目标是检查目录，产出却是 df -h 表格 → PARTIAL。"""
    s1, s2 = agg_env["subtask_ids"]
    monkeypatch.setattr(
        "agent.workflow.aggregator.build_llm", lambda *a, **k: StubLLM("## 总体结论\n成功。")
    )
    await _settle(
        agg_env, s1, "agent_a", final=SubtaskStatus.COMPLETED,
        output="分析完成：已阅读目标文件并逐项核对实现细节，结论是代码符合预期，无阻塞问题。",
    )
    await _settle(
        agg_env, s2, "agent_b", final=SubtaskStatus.COMPLETED,
        output=_DF_TABLE_OUTPUT,
    )

    result = await aggregate(agg_env["task_id"])

    assert result.status is TaskStatus.PARTIAL
    assert result.structured["suspicious_count"] == 1
    assert "磁盘命令原始输出" in result.structured["suspicious"][0]["suspicious_reason"]


async def test_normal_report_not_flagged_as_suspicious(
    agg_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """防误伤：正常审查报告里出现「请修复以下问题」也不许判可疑。"""
    s1, s2 = agg_env["subtask_ids"]
    monkeypatch.setattr(
        "agent.workflow.aggregator.build_llm", lambda *a, **k: StubLLM("## 总体结论\n全部成功。")
    )
    normal_review = (
        "审查 a.py 完成。实现为 x*17，功能正确。\n"
        "发现 3 个问题：缺少类型注解、命名违反 PEP8、硬编码魔法数字。\n"
        "请修复以下问题以提升可维护性：补充类型注解与单测。"
    )
    await _settle(
        agg_env, s1, "agent_a", final=SubtaskStatus.COMPLETED, output=normal_review
    )
    await _settle(
        agg_env, s2, "agent_b", final=SubtaskStatus.COMPLETED,
        output="实现完成：已按要求更新目标模块，补充类型注解并同步更新对应单元测试，全部通过。"
    )

    result = await aggregate(agg_env["task_id"])

    assert result.status is TaskStatus.SUCCEEDED
    assert result.structured["suspicious_count"] == 0
    assert "产出可疑" not in result.markdown


def test_suspicious_output_reason_direct() -> None:
    """纯函数边界：空产出、磁盘目标放行、阈值可注入、artifacts 放行。"""
    from agent.services.result_service import suspicious_output_reason

    assert suspicious_output_reason("", "审查代码", "code_review", False) is not None
    assert suspicious_output_reason("", "审查代码", "code_review", True) is None
    assert (
        suspicious_output_reason(_DF_TABLE_OUTPUT, "查看磁盘剩余空间", "disk_usage", False)
        is None
    )
    assert (
        suspicious_output_reason(
            _DF_TABLE_OUTPUT, "只读检查某目录", "code_analysis", False
        )
        is not None
    )
    # 长报告里偶然出现「请提供」不算——阈值以上直接放行
    long_report = "正常产出。" * 200 + "请提供更多信息。"
    assert suspicious_output_reason(long_report, "审查代码", "code_review", False) is None


def test_disk_output_judged_by_goal_not_capability() -> None:
    """派错能力的真实事故形态：目标是审代码，能力却被标成 disk_usage。

    旧实现把 capability 当「放宽」条件（`capability not in _DISK_CAPABILITIES`），
    恰好让这个事故逃过判定。结论：能力标签不能证明产出对了，判据只能看目标。
    """
    from agent.services.result_service import suspicious_output_reason

    # 1) 目标审代码 + 能力 disk_usage + df 表格 → 必须判可疑
    reason = suspicious_output_reason(
        _DF_TABLE_OUTPUT, "检查 src 目录的代码并给结论", "disk_usage", False
    )
    assert reason is not None and "磁盘" in reason

    # 2) 目标要查磁盘 + 能力 disk_usage + df 表格 → 正常
    assert (
        suspicious_output_reason(
            _DF_TABLE_OUTPUT, "看看磁盘还剩多少空间", "disk_usage", False
        )
        is None
    )

    # 3) 目标审代码 + 能力 code_analysis + 正常分析报告 → 正常
    normal_report = (
        "已阅读 src/agent 下 12 个文件并逐项核对实现：调度链路符合预期，"
        "发现 2 处边界问题（超时未回收租约、重试未限次），建议下一轮处理。"
    )
    assert (
        suspicious_output_reason(normal_report, "检查 src 目录的代码", "code_analysis", False)
        is None
    )

    # 4) 目标为空（没有任何判据）时退回能力标签兜底，不许无证据判可疑
    assert suspicious_output_reason(_DF_TABLE_OUTPUT, "", "disk_usage", False) is None
    assert (
        suspicious_output_reason(_DF_TABLE_OUTPUT, "", "code_analysis", False) is not None
    )


async def test_misassigned_disk_capability_still_flagged(
    agg_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """汇总层复现：真任务「检查代码」被规划器派成 disk_usage，仍不许绿灯。"""
    s1, s2 = agg_env["subtask_ids"]
    factory: async_sessionmaker[AsyncSession] = agg_env["factory"]
    async with factory() as session:
        service = TaskService(session)
        row = await service.get_subtask(s2)
        assert row is not None
        # 模拟规划器派错能力：标签是磁盘类，但用户要的是审代码
        row.capability = "disk_usage"
        await session.commit()

    monkeypatch.setattr(
        "agent.workflow.aggregator.build_llm", lambda *a, **k: StubLLM("## 总体结论\n成功。")
    )
    await _settle(
        agg_env, s1, "agent_a", final=SubtaskStatus.COMPLETED,
        output="分析完成：已阅读目标文件并逐项核对实现细节，结论是代码符合预期，无阻塞问题。",
    )
    await _settle(
        agg_env, s2, "agent_b", final=SubtaskStatus.COMPLETED,
        output=_DF_TABLE_OUTPUT,
    )

    result = await aggregate(agg_env["task_id"])

    assert result.status is TaskStatus.PARTIAL
    assert result.structured["suspicious_count"] == 1
    assert "磁盘命令原始输出" in result.structured["suspicious"][0]["suspicious_reason"]


def test_short_output_without_artifacts_is_suspicious() -> None:
    """真机复测发现：codex 只输出「文件改动路径：无。」没有实质结论。"""
    from agent.services.result_service import suspicious_output_reason

    real_output = "文件改动路径：无。"
    reason = suspicious_output_reason(
        real_output, "分析 a.py 的算法复杂度并给出结论", "code_analysis", False
    )
    assert reason is not None and "元信息" in reason

    # 有改动文件说明真动手了，放行
    assert (
        suspicious_output_reason(
            real_output, "分析 a.py 的算法复杂度", "code_analysis", True
        )
        is None
    )

    # 长度过线的正常产出不误伤
    ok_output = "这是一份正常的分析结论。" + "函数复杂度为常数级。" * 4
    assert len(ok_output) > 40
    assert (
        suspicious_output_reason(ok_output, "分析算法复杂度", "code_analysis", False)
        is None
    )


async def test_verification_section_recorded_in_aggregate(
    agg_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """阶段 5：结构化结果里必须有独立 verification 段，且落库可查。"""
    s1, s2 = agg_env["subtask_ids"]
    stub = StubLLM("## 总体结论\n完成。")
    monkeypatch.setattr("agent.workflow.aggregator.build_llm", lambda *a, **k: stub)

    await _settle(
        agg_env, s1, "agent_a", final=SubtaskStatus.COMPLETED,
        output="分析完成，结论清晰", artifacts=["a.py"],
    )
    await _settle(
        agg_env, s2, "agent_b", final=SubtaskStatus.FAILED,
        output="", artifacts=[], error="编译失败",
    )

    result = await aggregate(agg_env["task_id"])
    verification = result.structured["verification"]
    assert set(verification) == {"verified", "unverified", "passed", "summary"}
    assert s1 in verification["verified"]
    # 失败项必须在 unverified 里，并带原因
    unverified_ids = {row["id"] for row in verification["unverified"]}
    assert s2 in unverified_ids
    assert verification["passed"] is False
    assert "1/2" in verification["summary"]



@pytest.mark.parametrize(
    "output",
    [
        "无法真实读取 5 个上游文件；本次未产生文件改动。",
        "本次未产生文件改动。",
        "sandbox-exec: sandbox_apply: Operation not permitted",
        "Unable to actually read upstream files; no files changed.",
    ],
)
def test_suspicious_output_reason_detects_modified_failure_wording(output: str) -> None:
    """真实失败措辞插入修饰词、空格或沙箱错误时，不能被 exit 0 掩盖。"""
    from agent.services.result_service import suspicious_output_reason

    reason = suspicious_output_reason(
        output,
        "开发并测试库存管理工具",
        "code_testing",
        has_artifacts=False,
        exit_code=0,
    )

    assert reason is not None
    assert "无法完成" in reason


# ---------------------------------------------------------------- P6 结果验证
_DISK_OK_OUTPUT = (
    "Filesystem      Size   Used  Avail Capacity  Mounted on\n"
    "/dev/disk3s1s1  234Gi  120Gi  54Gi    69%   /\n"
)


async def test_structured_item_verification_fields_present(
    agg_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """结构化结果每项都带 verification: {passed, reason, check_name}。

    top-level verification 保持旧四键不变（API 向后兼容）。
    """
    s1, s2 = agg_env["subtask_ids"]
    factory: async_sessionmaker[AsyncSession] = agg_env["factory"]
    async with factory() as session:
        service = TaskService(session)
        row = await service.get_subtask(s1)
        assert row is not None
        row.capability = "disk_usage"
        task_row = await service.get_task(agg_env["task_id"])
        assert task_row is not None
        # 目标改成磁盘查询，避免现有 suspicious 产出可疑规则把磁盘输出标成错配
        task_row.user_input = "查看磁盘使用率"
        await session.commit()

    monkeypatch.setattr(
        "agent.workflow.aggregator.build_llm",
        lambda *a, **k: StubLLM("## 总体结论\n完成。"),
    )
    await _settle(
        agg_env, s1, "agent_a", final=SubtaskStatus.COMPLETED,
        output=_DISK_OK_OUTPUT,
    )
    await _settle(
        agg_env, s2, "agent_b", final=SubtaskStatus.FAILED,
        output="", error="编译失败",
    )

    result = await aggregate(agg_env["task_id"])
    timeline = {item["id"]: item for item in result.structured["timeline"]}
    assert timeline[s1]["verification"] == {
        "passed": True,
        "reason": "通过",
        "check_name": "capability.disk.usage",
    }
    assert set(timeline[s2]["verification"]) == {"passed", "reason", "check_name"}
    assert timeline[s2]["verification"]["passed"] is False
    assert timeline[s2]["verification"]["check_name"] == "exit_code"

    # 旧契约字段不丢失
    verification = result.structured["verification"]
    assert set(verification) == {"verified", "unverified", "passed", "summary"}
    assert s1 in verification["verified"]
    unverified = {row["id"]: row for row in verification["unverified"]}
    assert s2 in unverified
    assert unverified[s2]["check_name"] == "exit_code"
    # completed 列表与 timeline 共用同一 dict，也带 verification 字段
    completed_ids = [item["id"] for item in result.structured["completed"]]
    assert completed_ids == [s1]


async def test_completed_but_verification_failed_is_not_greenlit(
    agg_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """即使历史数据里状态是 completed，独立验证失败也不得绿灯。

    fallback 报告必须出现独立的「结果验证」段落并区分执行成功 ≠ 验证成功。
    """
    s1, s2 = agg_env["subtask_ids"]
    factory: async_sessionmaker[AsyncSession] = agg_env["factory"]
    async with factory() as session:
        service = TaskService(session)
        row = await service.get_subtask(s1)
        assert row is not None
        row.capability = "disk_usage"
        task_row = await service.get_task(agg_env["task_id"])
        assert task_row is not None
        task_row.user_input = "查看磁盘使用率"
        await session.commit()

    def _no_real_llm(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("测试禁用真实模型调用")

    monkeypatch.setattr("agent.workflow.aggregator.build_llm", _no_real_llm)
    await _settle(
        agg_env, s1, "agent_a", final=SubtaskStatus.COMPLETED,
        output="命令执行完成，但没有磁盘百分比",
    )
    await _settle(
        agg_env, s2, "agent_b", final=SubtaskStatus.COMPLETED,
        output="实现完成，已更新 src/a.py", artifacts=["src/a.py"],
    )

    result = await aggregate(agg_env["task_id"])

    assert result.status is not TaskStatus.SUCCEEDED
    assert result.status is TaskStatus.PARTIAL
    structured = result.structured
    assert structured["verification"]["passed"] is False
    assert s1 not in structured["verification"]["verified"]
    unverified = {row["id"]: row for row in structured["verification"]["unverified"]}
    assert unverified[s1]["check_name"] == "capability.disk.usage"
    assert "百分比" in unverified[s1]["reason"]
    assert s2 in structured["verification"]["verified"]

    for section in REPORT_SECTIONS:
        assert section in result.markdown
    assert "## 结果验证" in result.markdown
    assert "被阻止交付" in result.markdown
    assert "Agent 执行成功" in result.markdown and "结果验证成功" in result.markdown
    assert "capability.disk.usage" in result.markdown


async def test_host_result_is_persisted_before_delivery_ack(
    agg_env: dict[str, Any],
) -> None:
    """Host 结果只有在 AgentRun 数据库提交后才具备 ACK 条件。"""
    factory: async_sessionmaker[AsyncSession] = agg_env["factory"]
    subtask_id = agg_env["subtask_ids"][0]
    async with factory() as session:
        service = TaskService(session)
        await service.transition_subtask(subtask_id, SubtaskStatus.READY)
        await service.transition_subtask(subtask_id, SubtaskStatus.ASSIGNED)
        run = await service.start_run(subtask_id, "agent_a", 1)
        assert run is not None
        run.meta = {"device_id": "device_result_owner"}
        await session.commit()

        result = AgentResult(
            status=AgentRunStatus.COMPLETED,
            output="持久化结果",
            exit_code=0,
            artifacts=["output.txt"],
            meta={"stopped": True},
        )
        assert await service.persist_host_result(
            run.id, agg_env["task_id"], "device_result_owner", result
        )
        # ACK 丢失后重发同一结果必须幂等。
        assert await service.persist_host_result(
            run.id, agg_env["task_id"], "device_result_owner", result
        )
        # 仅 output/exit_code 相同但 artifacts 或 meta 不同的冲突结果不能 ACK。
        conflicting_artifacts = AgentResult(
            status=AgentRunStatus.COMPLETED,
            output="持久化结果",
            exit_code=0,
            artifacts=["tampered.txt"],
            meta={"stopped": True},
        )
        assert not await service.persist_host_result(
            run.id, agg_env["task_id"], "device_result_owner", conflicting_artifacts
        )
        conflicting_meta = AgentResult(
            status=AgentRunStatus.COMPLETED,
            output="持久化结果",
            exit_code=0,
            artifacts=["output.txt"],
            meta={"stopped": False},
        )
        assert not await service.persist_host_result(
            run.id, agg_env["task_id"], "device_result_owner", conflicting_meta
        )
        # 另一台设备不能冒充原执行设备。
        assert not await service.persist_host_result(
            run.id, agg_env["task_id"], "other_device", result
        )

    async with factory() as session:
        from agent.db.models import AgentRun, Subtask

        stored = await session.get(AgentRun, run.id)
        subtask = await session.get(Subtask, subtask_id)
        assert stored is not None
        assert stored.status == AgentRunStatus.COMPLETED.value
        assert stored.output == "持久化结果"
        assert stored.meta["artifacts"] == ["output.txt"]
        assert subtask is not None
        assert subtask.result == "持久化结果"


async def test_late_host_result_is_retained_after_cancel_finalization(
    agg_env: dict[str, Any],
) -> None:
    """取消已收口后才补到的 Host 结果也必须保存在 AgentRun 审计数据中。"""
    factory: async_sessionmaker[AsyncSession] = agg_env["factory"]
    subtask_id = agg_env["subtask_ids"][0]
    async with factory() as session:
        service = TaskService(session)
        await service.transition_subtask(subtask_id, SubtaskStatus.READY)
        await service.transition_subtask(subtask_id, SubtaskStatus.ASSIGNED)
        run = await service.start_run(subtask_id, "agent_a", 1)
        assert run is not None
        run.meta = {"device_id": "device_late_result"}
        await session.commit()

        assert await service.cancel_open_runs(agg_env["task_id"]) == 1
        result = AgentResult(
            status=AgentRunStatus.COMPLETED,
            output="取消收口后迟到的结果",
            exit_code=0,
            artifacts=["late-result.txt"],
            meta={"stopped": True},
        )
        assert await service.persist_host_result(
            run.id, agg_env["task_id"], "device_late_result", result
        )

    async with factory() as session:
        from agent.db.models import AgentRun, Subtask

        stored = await session.get(AgentRun, run.id)
        assert stored is not None
        assert stored.status == AgentRunStatus.CANCELLED.value
        assert stored.output == "取消收口后迟到的结果"
        assert stored.meta["late_result"]["status"] == AgentRunStatus.COMPLETED.value
        assert stored.meta["late_result"]["output"] == "取消收口后迟到的结果"
        assert stored.meta["artifacts"] == ["late-result.txt"]
        subtask = await session.get(Subtask, subtask_id)
        assert subtask is not None
        assert subtask.result == "取消收口后迟到的结果"


async def test_late_host_result_is_retained_after_timeout_finalization(
    agg_env: dict[str, Any],
) -> None:
    """云端先标记 TIMEOUT、Host 后补到最终结果时仍必须持久化并 ACK。"""
    factory: async_sessionmaker[AsyncSession] = agg_env["factory"]
    subtask_id = agg_env["subtask_ids"][0]
    async with factory() as session:
        service = TaskService(session)
        await service.transition_subtask(subtask_id, SubtaskStatus.READY)
        await service.transition_subtask(subtask_id, SubtaskStatus.ASSIGNED)
        run = await service.start_run(subtask_id, "agent_a", 1)
        assert run is not None
        run.meta = {"device_id": "device_timeout_late"}
        await session.commit()
        await service.finish_run(
            run.id,
            AgentResult(
                status=AgentRunStatus.TIMEOUT,
                output="",
                error="云端等待超时",
                meta={"stopped": False},
            ),
        )
        late_result = AgentResult(
            status=AgentRunStatus.COMPLETED,
            output="Host 最终补传的完整结果",
            exit_code=0,
            artifacts=["late-output.txt"],
            meta={"stopped": True},
        )
        assert await service.persist_host_result(
            run.id, agg_env["task_id"], "device_timeout_late", late_result
        )
        assert await service.persist_host_result(
            run.id, agg_env["task_id"], "device_timeout_late", late_result
        )

    async with factory() as session:
        from agent.db.models import AgentRun, Subtask

        stored = await session.get(AgentRun, run.id)
        subtask = await session.get(Subtask, subtask_id)
        assert stored is not None
        assert stored.status == AgentRunStatus.TIMEOUT.value
        assert stored.meta["late_result"]["output"] == "Host 最终补传的完整结果"
        assert stored.meta["late_result"]["artifacts"] == ["late-output.txt"]
        assert subtask is not None
        assert subtask.result == "Host 最终补传的完整结果"
