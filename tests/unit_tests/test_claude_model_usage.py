"""B3 模型对账：用 JSON 的 ``modelUsage`` 判「跑错模型」，不再用 stderr marker。

背景（2026-12-09 三次真调用实测）：claude-code 在模型名不在官方目录时会往 stderr 写
``[claude-code:unrecognized_model]``，但 JSON 的 ``modelUsage`` 里就是被请求的那个模型
——marker 是「名字不在目录」的告警，不是回落信号。按 marker 判失败会让本机
（``ANTHROPIC_MODEL=deepseek-flash[1m]``）每条 claude 子任务 exit 0 却被判失败。

所以判据改成：请求了模型 → 必须出现在 ``modelUsage`` 的键里（忽略 ``[1m]`` 这类后缀）；
对不上才 FAILED；没有 usage 字段（旧版 CLI）就不凭它判。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import pytest

from agent.agents.adapters import build_adapter
from agent.agents.adapters.claude_code import (
    ClaudeCodeAdapter,
    _model_usage_mismatch,
    _normalize_model_name,
)
from agent.agents.base import AgentRequest
from agent.agents.registry import AgentRecord
from agent.schemas.enums import AgentRunStatus

pytestmark = pytest.mark.anyio

FAKE_AGENT = Path(__file__).resolve().parents[1] / "fakes" / "fake_agent.py"


class _FakeSettings:
    """同时满足白名单与 claude 的 model/config_dir 读取。"""

    def __init__(self, binaries: list[str]) -> None:
        self.agent_allowed_binaries_list = binaries
        self.claude_model = ""
        self.claude_config_dir = ""


@pytest.fixture
def allow_test_binaries(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    binaries = sorted({Path(sys.executable).name, "claude", "codex", "hermes"})
    fake = _FakeSettings(binaries)
    monkeypatch.setattr("agent.agents.adapters.cli.get_settings", lambda: fake)
    monkeypatch.setattr("agent.agents.adapters.claude_code.get_settings", lambda: fake)
    monkeypatch.setattr(
        "agent.agents.adapters.claude_code.ClaudeCodeAdapter._process_env",
        lambda self, req: {
            key: value
            for key, value in os.environ.items()
            if key.startswith("FAKE_CLAUDE_")
        },
    )
    return binaries


def _record(config: dict[str, Any] | None = None) -> AgentRecord:
    return AgentRecord(
        id="claude_code",
        name="claude_code",
        adapter_type="cli",
        capabilities=["general_task"],
        config=config or {},
        enabled=True,
        status="online",
        max_concurrency=1,
        timeout_seconds=30,
        last_health_at=None,
        last_error=None,
    )


def _request(prompt: str = "测试指令") -> AgentRequest:
    return AgentRequest(
        run_id="run_b3",
        agent_id="claude_code",
        task_id="task_1",
        subtask_id="sub_1",
        prompt=prompt,
        capability="general_task",
        working_directory=None,
        timeout_seconds=10,
        context={},
    )


def _install_named_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    FAKE_AGENT.chmod(0o755)
    link = tmp_path / name
    link.symlink_to(FAKE_AGENT)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}")


# ------------------------------------------------------------------ 纯函数
def test_normalize_model_name_strips_runtime_suffix() -> None:
    """``[1m]`` 这类运行时后缀要被去掉，方便请求名与 usage 键对齐。"""
    assert _normalize_model_name("deepseek-flash[1m]") == "deepseek-flash"
    assert _normalize_model_name(" DeepSeek-Flash ") == "deepseek-flash"


@pytest.mark.parametrize("requested", ["", "   "])
def test_mismatch_ignored_when_no_model_requested(requested: str) -> None:
    """用户没要求模型：usage 里是什么都不该判失败。"""
    assert _model_usage_mismatch(requested, {"whatever": {}}) is None


@pytest.mark.parametrize("usage", [None, {}, "deepseek-flash", []])
def test_mismatch_ignored_without_usable_usage(usage: Any) -> None:
    """usage 缺失或形状不认识（旧版 CLI）：不能凭它判失败。"""
    assert _model_usage_mismatch("deepseek-flash", usage) is None


def test_mismatch_ignored_when_suffix_differs() -> None:
    """请求 ``deepseek-flash``，usage 键是 ``deepseek-flash[1m]``：算命中。"""
    assert _model_usage_mismatch("deepseek-flash", {"deepseek-flash[1m]": {}}) is None


def test_mismatch_reported_with_actual_model() -> None:
    """真回落到别的模型：返回实际用到的模型名，供报错和 meta 使用。"""
    assert _model_usage_mismatch("deepseek-flash", {"haiku": {}}) == "haiku"
    assert (
        _model_usage_mismatch("deepseek-flash", {"haiku": {}, "sonnet": {}})
        == "haiku、sonnet"
    )


# ------------------------------------------------------- 走真子进程的适配器
async def test_marker_with_matching_usage_is_only_a_warning(
    allow_test_binaries: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """本机真实形态：stderr 有 unrecognized_model，但 usage 就是请求的模型 → 成功。

    这条是 B3 的回归用例：旧实现会把它判成 FAILED，等于这台机所有 claude 任务全红。
    """
    _install_named_binary(tmp_path, monkeypatch, "claude")
    monkeypatch.setenv("FAKE_CLAUDE_MODELS", "deepseek-flash[1m]")
    monkeypatch.setenv(
        "FAKE_CLAUDE_STDERR",
        '[claude-code:unrecognized_model] {"model":"deepseek-flash[1m]","query_source":"sdk"}',
    )
    adapter = build_adapter(_record({"model": "deepseek-flash"}))

    result = await adapter.run(_request())

    assert isinstance(adapter, ClaudeCodeAdapter)
    assert result.status == AgentRunStatus.COMPLETED
    assert result.meta["model_fallback_marker_ignored"] is True
    assert result.meta["model_fallback_marker"] == "unrecognized_model"
    assert "deepseek-flash[1m]" in result.meta["model_usage"]


async def test_usage_mismatch_fails_the_run(
    allow_test_binaries: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真·跑错模型：请求 deepseek-flash，usage 只有 haiku → FAILED 且报出实际模型。"""
    _install_named_binary(tmp_path, monkeypatch, "claude")
    monkeypatch.setenv("FAKE_CLAUDE_MODELS", "haiku")
    adapter = build_adapter(_record({"model": "deepseek-flash"}))

    result = await adapter.run(_request())

    assert result.status == AgentRunStatus.FAILED
    assert "deepseek-flash" in (result.error or "")
    assert "haiku" in (result.error or "")
    assert result.meta["model_mismatch"] == {
        "requested": "deepseek-flash",
        "actual": "haiku",
    }
    # 失败也要保留输出与费用，排障靠它们
    assert "claude 假结果" in result.output
    assert result.meta["cost"] == 0.001


async def test_marker_without_usage_stays_completed(
    allow_test_binaries: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """旧版 CLI 不返回 modelUsage：只有 marker 时按告警处理，不许判失败。"""
    _install_named_binary(tmp_path, monkeypatch, "claude")
    monkeypatch.setenv("FAKE_CLAUDE_STDERR", "[claude-code:unknown model] x")
    adapter = build_adapter(_record({"model": "deepseek-flash"}))

    result = await adapter.run(_request())

    assert result.status == AgentRunStatus.COMPLETED
    assert result.meta["model_fallback_marker_ignored"] is True
