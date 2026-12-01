"""真实 Agent 冒烟测试：真的拉起本机的 claude / hermes，并解析它们的输出。

为什么要单独一个文件、而且默认跳过：
    它花真钱、要网、依赖本机装了什么 CLI —— 放进默认测试集会让 CI 变慢变脆。
    但「适配器能不能跟真实 CLI 对上」又是最容易漏的一环（参数写错、
    输出格式变了、-p 其实是 profile 名……），所以留一个显式的开关：

        XIAOXIAO_REAL_AGENT=1 uv run pytest tests/integration_tests/test_real_agent_smoke.py

默认 `uv run pytest` 会跳过这两个用例（skip 而不是 fail）。
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from agent.agents.adapters.claude_code import ClaudeCodeAdapter
from agent.agents.adapters.hermes import HermesAdapter
from agent.agents.base import AgentRequest
from agent.agents.registry import AgentRecord
from agent.schemas.enums import AgentRunStatus

pytestmark = pytest.mark.anyio

REAL_ENABLED = os.environ.get("XIAOXIAO_REAL_AGENT") == "1"
SKIP_REASON = "设置 XIAOXIAO_REAL_AGENT=1 才跑真实 Agent（会真花钱、要联网）"


def _record(agent_id: str, command: list[str]) -> AgentRecord:
    """构造一条真实的 AgentRecord（命令写绝对路径，白名单用 basename 判）。"""
    return AgentRecord(
        id=agent_id,
        name=agent_id,
        adapter_type="cli",
        capabilities=["general_task"],
        config={"command": command, "bash_args": []},
        enabled=True,
        status="online",
        max_concurrency=1,
        timeout_seconds=180,
        last_health_at=None,
        last_error=None,
    )


def _request(run_id: str, prompt: str, cwd: Path) -> AgentRequest:
    """构造一次真实运行请求（只读，不写文件、不跑命令）。"""
    return AgentRequest(
        run_id=run_id,
        agent_id=run_id,
        task_id="task_real",
        subtask_id="sub_real",
        prompt=prompt,
        capability="general_task",
        working_directory=str(cwd),
        timeout_seconds=180,
        context={"allow_writes": False, "allow_bash": False},
    )


def _allow_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """把 tmp_path 加进 ALLOWED_ROOTS，否则工作目录校验会先把运行拦下来。"""
    monkeypatch.setenv("ALLOWED_ROOTS", str(tmp_path))
    from agent.config.settings import get_settings

    get_settings.cache_clear()


@pytest.mark.skipif(not REAL_ENABLED, reason=SKIP_REASON)
async def test_real_claude_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真 claude：`claude -p <prompt> --output-format json` 能跑通并解析出 result。"""
    _allow_tmp(tmp_path, monkeypatch)
    binary = shutil.which("claude") or "/Users/sunchangpeng/.local/bin/claude"
    if not Path(binary).exists():
        pytest.skip(f"本机没有 claude：{binary}")

    adapter = ClaudeCodeAdapter(
        _record("claude_code", [binary, "-p", "{prompt}", "--output-format", "json"])
    )
    result = await adapter.run(
        _request("run_real_claude", "只回复两个字：ok。不要调用任何工具。", tmp_path)
    )

    assert result.status is AgentRunStatus.COMPLETED, result.error
    assert result.exit_code == 0
    assert result.output.strip(), "claude 应该返回非空结果"
    # claude 的 JSON 里带 session_id / subtype，适配器要解析进 meta
    assert result.meta.get("session_id") or result.external_run_id


@pytest.mark.skipif(not REAL_ENABLED, reason=SKIP_REASON)
async def test_real_hermes_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真 hermes：`hermes -z <prompt>` 能跑通（-z 是一次性提示词，-p 是 profile 名）。"""
    _allow_tmp(tmp_path, monkeypatch)
    binary = shutil.which("hermes") or "/Users/sunchangpeng/.local/bin/hermes"
    if not Path(binary).exists():
        pytest.skip(f"本机没有 hermes：{binary}")

    adapter = HermesAdapter(_record("hermes", [binary, "-z", "{prompt}"]))
    result = await adapter.run(
        _request("run_real_hermes", "只回复两个字：ok。不要调用任何工具。", tmp_path)
    )

    assert result.status is AgentRunStatus.COMPLETED, result.error
    assert result.exit_code == 0
    assert result.output.strip()
