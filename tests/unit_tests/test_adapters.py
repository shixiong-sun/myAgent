"""Agent 适配器测试：全部拉起真实的 fake_agent 子进程，不 mock subprocess。

覆盖：成功、非零退出、超时（SIGTERM 后 kill）、取消、输出截断、
白名单外二进制被拒、claude JSON 解析、codex 纯文本解析、工厂路由。
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from agent.agents.adapters import build_adapter
from agent.agents.adapters.claude_code import ClaudeCodeAdapter
from agent.agents.adapters.cli import MAX_OUTPUT_CHARS, CliAdapter
from agent.agents.adapters.codex import CodexAdapter
from agent.agents.adapters.custom_http import CustomHttpAdapter
from agent.agents.adapters.hermes import HermesAdapter
from agent.agents.adapters.host import HostAdapter
from agent.agents.base import AgentRequest
from agent.agents.registry import AgentRecord
from agent.schemas.enums import AgentRunStatus

pytestmark = pytest.mark.anyio

FAKE_AGENT = Path(__file__).resolve().parents[1] / "fakes" / "fake_agent.py"


class _FakeSettings:
    """只实现适配器需要的那一个配置项。"""

    def __init__(self, binaries: list[str]) -> None:
        self.agent_allowed_binaries_list = binaries


@pytest.fixture
def allow_test_binaries(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """放宽白名单：测试用的 Python 解释器 + 三个真实 Agent 名字。

    这不是 mock 子进程，只是让「白名单校验」这道门放行测试二进制。
    """
    binaries = sorted({Path(sys.executable).name, "claude", "codex", "hermes"})
    monkeypatch.setattr(
        "agent.agents.adapters.cli.get_settings", lambda: _FakeSettings(binaries)
    )
    return binaries


def _record(
    agent_id: str = "fake_cli",
    adapter_type: str = "cli",
    config: dict[str, Any] | None = None,
) -> AgentRecord:
    """构造一个测试用 AgentRecord。"""
    return AgentRecord(
        id=agent_id,
        name=agent_id,
        adapter_type=adapter_type,
        capabilities=["general_task"],
        config=config or {},
        enabled=True,
        status="online",
        max_concurrency=1,
        timeout_seconds=30,
        last_health_at=None,
        last_error=None,
    )


def _request(
    run_id: str = "run_1", timeout: int = 10, prompt: str = "测试指令"
) -> AgentRequest:
    """构造一次测试用运行请求。"""
    return AgentRequest(
        run_id=run_id,
        agent_id="fake_cli",
        task_id="task_1",
        subtask_id="sub_1",
        prompt=prompt,
        capability="general_task",
        working_directory=None,
        timeout_seconds=timeout,
        context={},
    )


def _command(*args: str) -> list[str]:
    """拼一条以当前 Python 解释器启动 fake_agent 的命令。"""
    return [sys.executable, str(FAKE_AGENT), *args]


def _install_named_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """把 fake_agent 以指定名字（claude/codex）暴露到 PATH 上。"""
    FAKE_AGENT.chmod(0o755)
    link = tmp_path / name
    link.symlink_to(FAKE_AGENT)
    monkeypatch.setenv(
        "PATH", f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}"
    )


# ---------------------------------------------------------------- 通用 CLI
async def test_cli_success(allow_test_binaries: list[str]) -> None:
    """成功运行：completed、exit_code=0、输出带回。"""
    record = _record(config={"command": _command("--lines", "3", "--prompt", "{prompt}")})
    result = await CliAdapter(record).run(_request())

    assert result.status == AgentRunStatus.COMPLETED
    assert result.exit_code == 0
    assert "第 3 行输出：测试指令" in result.output


async def test_cli_prompt_via_stdin(allow_test_binaries: list[str]) -> None:
    """命令模板没有 {prompt} 时，指令从 stdin 传入。"""
    record = _record(config={"command": _command("--read-stdin", "--lines", "1")})
    result = await CliAdapter(record).run(_request(prompt="来自标准输入"))

    assert result.status == AgentRunStatus.COMPLETED
    assert "来自标准输入" in result.output


async def test_cli_nonzero_exit_keeps_output(allow_test_binaries: list[str]) -> None:
    """非零退出码：status=failed，但 stdout 照样带回。"""
    record = _record(
        config={
            "command": _command(
                "--exit", "3", "--lines", "1", "--stderr-lines", "1", "--prompt", "{prompt}"
            )
        }
    )
    result = await CliAdapter(record).run(_request())

    assert result.status == AgentRunStatus.FAILED
    assert result.exit_code == 3
    assert "第 1 行输出" in result.output
    assert "退出码非 0" in (result.error or "")
    assert "错误第 1 行" in (result.error or "")


async def test_cli_timeout_is_killed(allow_test_binaries: list[str]) -> None:
    """超时：先 terminate 再等待，最终 status=timeout。"""
    record = _record(config={"command": _command("--sleep", "30")})
    started = time.monotonic()
    result = await CliAdapter(record).run(_request(timeout=1))
    elapsed = time.monotonic() - started

    assert result.status == AgentRunStatus.TIMEOUT
    assert "超时" in (result.error or "")
    # SIGTERM 默认就会杀掉 Python，不应该等满 30 秒
    assert elapsed < 10


async def test_cli_cancel(allow_test_binaries: list[str]) -> None:
    """取消：terminate 子进程，run 返回 cancelled。"""
    adapter = CliAdapter(_record(config={"command": _command("--sleep", "30")}))
    task = asyncio.create_task(adapter.run(_request(run_id="run_cancel", timeout=30)))
    await asyncio.sleep(0.5)

    await adapter.cancel("run_cancel")
    result = await asyncio.wait_for(task, timeout=10)

    assert result.status == AgentRunStatus.CANCELLED
    assert "取消" in (result.error or "")


async def test_cli_output_truncated(allow_test_binaries: list[str]) -> None:
    """超过上限的输出被截断，并带中文提示。"""
    record = _record(
        config={"command": _command("--chars", str(MAX_OUTPUT_CHARS + 5000))}
    )
    result = await CliAdapter(record).run(_request(timeout=20))

    assert result.status == AgentRunStatus.COMPLETED
    assert "输出已截断" in result.output
    assert len(result.output) <= MAX_OUTPUT_CHARS + 200


async def test_cli_rejects_binary_outside_whitelist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """白名单外的可执行文件被拒绝，且不抛异常。"""
    monkeypatch.setattr(
        "agent.agents.adapters.cli.get_settings",
        lambda: _FakeSettings(["claude"]),
    )
    record = _record(config={"command": _command("--lines", "1")})
    result = await CliAdapter(record).run(_request())

    assert result.status == AgentRunStatus.FAILED
    assert "白名单" in (result.error or "")


# ---------------------------------------------------------------- claude
async def test_claude_json_parsed(
    allow_test_binaries: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """claude 的 JSON 输出被解析成 output/meta/external_run_id。"""
    _install_named_binary(tmp_path, monkeypatch, "claude")
    adapter = build_adapter(_record("claude_code"))
    assert isinstance(adapter, ClaudeCodeAdapter)

    result = await adapter.run(_request(prompt="审查代码"))

    assert result.status == AgentRunStatus.COMPLETED
    assert "claude 假结果：审查代码" in result.output
    assert result.external_run_id == "sess_fake_001"
    assert result.meta["session_id"] == "sess_fake_001"
    assert result.meta["duration_ms"] == 12
    assert result.meta["cost"] == 0.001
    assert result.meta["subtype"] == "success"


async def test_claude_error_subtype_fails(
    allow_test_binaries: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """is_error / subtype 以 error 开头 → failed，error 写 subtype。"""
    _install_named_binary(tmp_path, monkeypatch, "claude")
    monkeypatch.setenv("FAKE_AGENT_JSON_ERROR", "1")
    adapter = build_adapter(_record("claude_code"))

    result = await adapter.run(_request())

    assert result.status == AgentRunStatus.FAILED
    assert result.error == "error_max_turns"


# ---------------------------------------------------------------- codex
async def test_codex_text_parsed(
    allow_test_binaries: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """codex 纯文本输出取末段，exit_code 原样进 meta。"""
    _install_named_binary(tmp_path, monkeypatch, "codex")
    adapter = build_adapter(_record("codex"))
    assert isinstance(adapter, CodexAdapter)

    result = await adapter.run(_request())

    assert result.status == AgentRunStatus.COMPLETED
    assert result.output == "最终结果：codex 已完成任务"
    assert result.meta["result"] == "最终结果：codex 已完成任务"
    assert result.meta["exit_code"] == 0


# ---------------------------------------------------------------- 其他适配器
async def test_hermes_health_without_command() -> None:
    """Hermes 没配命令时 health 返回 offline + 原因，不抛异常。"""
    result = await HermesAdapter(_record("hermes")).health()

    assert result["ok"] is False
    assert result["status"] == "offline"
    assert "command" in result["detail"]


def test_build_adapter_routes() -> None:
    """工厂把 adapter_type + id 映射到具体适配器。"""
    assert isinstance(build_adapter(_record("claude_code")), ClaudeCodeAdapter)
    assert isinstance(build_adapter(_record("codex")), CodexAdapter)
    assert isinstance(build_adapter(_record("hermes")), HermesAdapter)
    assert isinstance(build_adapter(_record("generic")), CliAdapter)
    assert isinstance(
        build_adapter(_record("mac_host", adapter_type="host")), HostAdapter
    )
    assert isinstance(
        build_adapter(_record("remote", adapter_type="http")), CustomHttpAdapter
    )

    with pytest.raises(ValueError, match="未知"):
        build_adapter(_record("bad", adapter_type="unknown"))
