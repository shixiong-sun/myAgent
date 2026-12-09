"""阶段 7：稳定性、可观测性与安全边界。

守的不变量：
    1. 结构化日志（json）字段固定，能带上下文；text 格式带 [k=v] 尾注；
    2. bind_context 是 contextvars 语义：嵌套覆盖、退出恢复、异步任务不串味；
    3. /health 暴露调度指标（活跃任务 / 未决运行 / 恢复轮询是否在跑）；
    4. 免审批不突破权限边界（审批不参与授权）。
"""

from __future__ import annotations

import asyncio
import json
import logging

import pytest

from agent.core.logging import bind_context

pytestmark = pytest.mark.anyio


def _capture_json_logs(caplog: pytest.LogCaptureFixture) -> list[dict[str, object]]:
    """从 caplog 里挑出能解析成 JSON 的记录。"""
    rows: list[dict[str, object]] = []
    for record in caplog.records:
        text = record.getMessage()
        try:
            rows.append(json.loads(text))
        except (ValueError, TypeError):
            continue
    return rows


# ---------------------------------------------------------------- 1. 结构化日志
def test_json_formatter_emits_fixed_fields(caplog: pytest.LogCaptureFixture) -> None:
    """json 格式产出固定字段：ts / level / logger / message + 上下文。"""
    # 直接用 JsonFormatter 验证格式，不受全局 handler 影响
    from agent.core.logging import _JsonFormatter

    formatter = _JsonFormatter()
    record = logging.LogRecord(
        name="probe", level=logging.INFO, pathname=__file__, lineno=1,
        msg="hello", args=(), exc_info=None,
    )
    # 直接设 log_context（不调 filter：filter 会用 contextvars 覆盖它）
    record.log_context = {"task_id": "t1"}
    payload = json.loads(formatter.format(record))
    assert set(payload) >= {"ts", "level", "logger", "message"}
    assert payload["task_id"] == "t1"
    assert payload["level"] == "INFO"


def test_text_formatter_appends_context() -> None:
    """text 格式在有上下文时追加 [k=v]，无上下文时保持原样。"""
    from agent.core.logging import _TextFormatter

    formatter = _TextFormatter(fmt="%(levelname)s %(message)s")
    record = logging.LogRecord(
        name="probe", level=logging.INFO, pathname=__file__, lineno=1,
        msg="hi", args=(), exc_info=None,
    )
    record.log_context = {}
    assert "task_id" not in formatter.format(record)

    record.log_context = {"task_id": "t2"}
    out = formatter.format(record)
    assert "[task_id=t2]" in out


# ---------------------------------------------------------------- 2. 上下文不串味
def test_bind_context_nested_and_restored() -> None:
    """嵌套覆盖同名字段，退出后恢复外层。"""
    from agent.core.logging import _LOG_CONTEXT

    with bind_context(task_id="outer", subtask_id="s1"):
        assert _LOG_CONTEXT.get() == {"task_id": "outer", "subtask_id": "s1"}
        with bind_context(task_id="inner"):
            assert _LOG_CONTEXT.get() == {"task_id": "inner", "subtask_id": "s1"}
        assert _LOG_CONTEXT.get() == {"task_id": "outer", "subtask_id": "s1"}
    assert _LOG_CONTEXT.get() == {}


async def test_bind_context_isolated_between_async_tasks() -> None:
    """两个并发协程各自 bind，互不影响（contextvars 语义）。"""
    from agent.core.logging import _LOG_CONTEXT

    seen: dict[str, dict[str, str]] = {}

    async def worker(name: str) -> None:
        with bind_context(task_id=name):
            await asyncio.sleep(0.01)
            seen[name] = dict(_LOG_CONTEXT.get())

    await asyncio.gather(worker("a"), worker("b"))
    assert seen["a"] == {"task_id": "a"}
    assert seen["b"] == {"task_id": "b"}


# ---------------------------------------------------------------- 4. 免审批不提权
def test_approval_does_not_grant_permissions() -> None:
    """审批状态不参与权限授予：approved=True 不会比 False 多出写/命令权限。"""
    from agent.services.dispatcher import derive_permissions

    # general_task 能力本来就不授予写/命令权限，批不批都一样
    assert derive_permissions("general_task", requires_approval=True, approved=True) == (
        False,
        False,
    )
    assert derive_permissions("general_task", requires_approval=False, approved=False) == (
        False,
        False,
    )
    # code_edit 的写权限来自能力本身，与审批无关
    writes_approved, _ = derive_permissions(
        "code_edit", requires_approval=True, approved=True
    )
    writes_auto, _ = derive_permissions(
        "code_edit", requires_approval=False, approved=False
    )
    assert writes_approved == writes_auto is True


def test_permission_ceiling_is_hard_boundary() -> None:
    """Agent 的 permission_ceiling 是硬边界：审批也绕不过。"""
    from agent.services.dispatcher import derive_permissions

    writes, bash = derive_permissions(
        "code_edit",
        requires_approval=True,
        approved=True,
        ceiling_writes=False,
        ceiling_bash=False,
    )
    assert (writes, bash) == (False, False)
