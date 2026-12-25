"""Agent 适配器测试：全部拉起真实的 fake_agent 子进程，不 mock subprocess。

覆盖：成功、非零退出、超时（SIGTERM 后 kill）、取消、输出截断、
白名单外二进制被拒、claude JSON 解析、codex 纯文本解析、工厂路由。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from agent.agents.adapters import build_adapter
from agent.agents.adapters.claude_code import ClaudeCodeAdapter, _build_argv
from agent.agents.adapters.cli import (
    MAX_OUTPUT_CHARS,
    MAX_STDERR_META_CHARS,
    CliAdapter,
)
from agent.agents.adapters.codex import CodexAdapter
from agent.agents.adapters.custom_http import CustomHttpAdapter, _parse_exit_code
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
    run_id: str = "run_1",
    timeout: int = 10,
    prompt: str = "测试指令",
    context: dict[str, Any] | None = None,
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
        context=context or {},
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


@pytest.mark.skipif(os.name != "posix", reason="进程组隔离仅在 POSIX 平台验证")
async def test_cli_kills_orphaned_descendants_after_parent_exit(
    allow_test_binaries: list[str], tmp_path: Path
) -> None:
    """CLI 主进程退出后，后台孙进程也必须被清理，不能继续修改工作区。"""
    marker = tmp_path / "orphan-survived.txt"
    record = _record(
        config={"command": _command("--spawn-child-marker", str(marker))}
    )

    result = await CliAdapter(record).run(_request(timeout=5))
    await asyncio.sleep(1.3)

    assert result.status == AgentRunStatus.COMPLETED
    assert result.meta["process_tree_stopped"] is True
    assert not marker.exists(), "Agent CLI 退出后遗留的子进程仍在运行"



async def test_cli_emits_every_stdout_and_stderr_line_as_audit_log(
    allow_test_binaries: list[str],
) -> None:
    """stdout/stderr 的真实内容逐行上报，不能只记录进度摘要。"""
    record = _record(
        config={
            "command": _command(
                "--lines", "2", "--stderr-lines", "2", "--prompt", "{prompt}"
            )
        }
    )
    events: list[tuple[str, str]] = []

    result = await CliAdapter(record).run(
        _request(),
        lambda kind, message: events.append((kind, message)),
    )

    assert result.status is AgentRunStatus.COMPLETED
    logs = [message for kind, message in events if kind == "log"]
    assert any("[stdout] 第 1 行输出" in message for message in logs)
    assert any("[stdout] 第 2 行输出" in message for message in logs)
    assert any("[stderr] 错误第 1 行" in message for message in logs)
    assert any("[stderr] 错误第 2 行" in message for message in logs)


async def test_cli_output_truncated(allow_test_binaries: list[str]) -> None:
    """超过上限的输出被截断，并带中文提示。"""
    record = _record(
        config={"command": _command("--chars", str(MAX_OUTPUT_CHARS + 5000))}
    )
    result = await CliAdapter(record).run(_request(timeout=20))

    assert result.status == AgentRunStatus.COMPLETED
    assert "输出已截断" in result.output
    assert len(result.output) <= MAX_OUTPUT_CHARS + 200
    assert result.meta["output_truncated"] is True
    assert result.meta["output_total_chars"] > MAX_OUTPUT_CHARS


async def test_cli_stderr_meta_keeps_tail(allow_test_binaries: list[str]) -> None:
    """A1：stderr 落库只保留尾部，不撑爆 meta，且记录截断事实。

    fake_agent 每行 stderr 约 24 字节，1200 行 ≈ 2.8 万字符 > 8 KB 上限。
    错误与退出原因总在末尾，所以保留尾部而不是头部。
    """
    record = _record(
        config={"command": _command("--stderr-lines", "1200", "--exit", "1")}
    )
    result = await CliAdapter(record).run(_request(timeout=20))

    assert result.status == AgentRunStatus.FAILED
    stderr_in_meta = result.meta["stderr"]
    # 落库量受控
    assert len(stderr_in_meta) <= MAX_STDERR_META_CHARS
    assert result.meta["stderr_truncated"] is True
    assert result.meta["stderr_total_chars"] > MAX_STDERR_META_CHARS
    # 尾部（最后几行的错误）被保住
    assert "错误第 1200 行" in stderr_in_meta
    assert "错误第 1 行" not in stderr_in_meta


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


# ---------------------------------------------------------------- 写权限
def test_claude_build_argv_without_writes() -> None:
    """只读上下文：不加权限参数（claude -p 默认拒绝写入）。"""
    argv = _build_argv({"prompt": "审查代码", "allow_writes": False, "max_turns": 5})

    assert argv[:2] == ["claude", "-p"]
    assert "审查代码" in argv
    assert "--permission-mode" not in argv
    assert argv[argv.index("--max-turns") + 1] == "5"


def test_claude_build_argv_with_writes() -> None:
    """可写上下文：追加 --permission-mode acceptEdits。"""
    argv = _build_argv({"prompt": "改代码", "allow_writes": True, "max_turns": 5})

    index = argv.index("--permission-mode")
    assert argv[index + 1] == "acceptEdits"


@pytest.mark.parametrize(
    ("allow_writes", "allow_bash"),
    [(False, False), (True, False), (False, True), (True, True)],
)
def test_claude_build_argv_permission_combinations(
    allow_writes: bool, allow_bash: bool
) -> None:
    """四种组合：写文件与执行命令互不替代，也可以同时生效。"""
    argv = _build_argv(
        {
            "prompt": "任务",
            "max_turns": 5,
            "allow_writes": allow_writes,
            "allow_bash": allow_bash,
        }
    )

    assert ("--permission-mode" in argv) is allow_writes
    if allow_writes:
        assert argv[argv.index("--permission-mode") + 1] == "acceptEdits"
    assert ("--allowedTools" in argv) is allow_bash
    if allow_bash:
        assert argv[argv.index("--allowedTools") + 1] == "Bash"


def test_claude_build_args_reads_request_context() -> None:
    """适配器从 AgentRequest.context 读取 allow_writes 并交给 _build_argv。"""
    adapter = ClaudeCodeAdapter(_record("claude_code", config={"max_turns": 3}))

    args, use_stdin = adapter._build_args(_request(context={"allow_writes": True}))

    assert use_stdin is False
    assert args[-2:] == ["--permission-mode", "acceptEdits"]
    assert args[args.index("--max-turns") + 1] == "3"


def test_claude_bash_args_from_config() -> None:
    """命令权限参数取自 config.bash_args；配成空列表即按 Agent 关闭。"""
    adapter = ClaudeCodeAdapter(
        _record("claude_code", config={"bash_args": ["--allowedTools", "Bash(git:*)"]})
    )
    enabled, _ = adapter._build_args(_request(context={"allow_bash": True}))
    assert enabled[-2:] == ["--allowedTools", "Bash(git:*)"]

    disabled_adapter = ClaudeCodeAdapter(
        _record("claude_code", config={"bash_args": []})
    )
    disabled, _ = disabled_adapter._build_args(_request(context={"allow_bash": True}))
    assert "--allowedTools" not in disabled


# ---------------------------------------------------------------- B3 配置隔离
def test_claude_build_argv_includes_model() -> None:
    """显式 model 进入 argv，锁定运行时模型，不继承本机全局配置。"""
    argv = _build_argv({"prompt": "审查代码", "model": "claude-sonnet-4-5"})
    index = argv.index("--model")
    assert argv[index + 1] == "claude-sonnet-4-5"


def test_claude_model_from_agent_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """Agent 级 config.model 优先于全局 settings。"""
    from agent.config.settings import get_settings

    monkeypatch.setenv("CLAUDE_MODEL", "global-model")
    get_settings.cache_clear()
    adapter = ClaudeCodeAdapter(_record("claude_code", config={"model": "agent-model"}))
    assert adapter._model() == "agent-model"

    no_config = ClaudeCodeAdapter(_record("claude_code", config={}))
    assert no_config._model() == "global-model"
    get_settings.cache_clear()


def test_claude_process_env_isolates_config_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    """配置目录注入 CLAUDE_CONFIG_DIR，隔离本机 ~/.claude 全局配置。"""
    adapter = ClaudeCodeAdapter(
        _record("claude_code", config={"config_dir": "/tmp/myagent-claude"})
    )
    assert adapter._process_env(_request()) == {
        "CLAUDE_CONFIG_DIR": "/tmp/myagent-claude"
    }
    # 未配置时不注入（向后兼容本机 OAuth 登录场景）
    empty = ClaudeCodeAdapter(_record("claude_code", config={}))
    assert empty._process_env(_request()) == {}


async def test_claude_env_reaches_subprocess(
    allow_test_binaries: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实子进程能收到 CLAUDE_CONFIG_DIR（用 argv 回显脚本验证环境）。"""
    # 用一个临时脚本把环境变量写进 stdout，再命名为 claude
    import stat

    script = Path("/tmp/myagent_b3_env_probe.py")
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json,os,sys\n"
        "print(json.dumps({'type':'result','subtype':'success',"
        "'result':os.environ.get('CLAUDE_CONFIG_DIR','<unset>'),"
        "'session_id':'s','is_error':False,'duration_ms':1,'total_cost_usd':0}))\n",
        encoding="utf-8",
    )
    script.chmod(stat.S_IRWXU)
    monkeypatch.setenv("PATH", f"/tmp{os.pathsep}{os.environ.get('PATH', '')}")
    # 覆盖 /tmp/claude 指向探针
    probe = Path("/tmp/claude")
    if probe.exists() or probe.is_symlink():
        probe.unlink()
    probe.symlink_to(script)

    adapter = ClaudeCodeAdapter(
        _record("claude_code", config={"config_dir": "/tmp/isolated-claude"})
    )
    result = await adapter.run(_request())
    assert result.status == AgentRunStatus.COMPLETED
    assert result.output == "/tmp/isolated-claude"
    assert result.meta["config_dir"] == "/tmp/isolated-claude"
    assert result.meta["model_is_explicit"] is False
    assert "model_warning" in result.meta
    if probe.exists() or probe.is_symlink():
        probe.unlink()


async def test_claude_model_mismatch_in_usage_fails_task(
    allow_test_binaries: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B3：modelUsage 与请求模型不符时，即使 exit 0 也判失败。

    判据是 JSON 的 ``modelUsage``，不是 stderr marker——marker 只会是告警
    （本机 deepseek-flash[1m] 每次调用都命中，见 test_claude_model_usage.py）。
    """
    import stat

    script = tmp_path / "claude_fallback"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json,sys\n"
        "sys.stderr.write('[claude-code:unrecognized_model] model not available\\n')\n"
        "print(json.dumps({'type':'result','subtype':'success',"
        "'result':'看似完成','session_id':'s','is_error':False,"
        "'duration_ms':1,'total_cost_usd':0,"
        "'modelUsage':{'haiku':{'inputTokens':1}}}))\n",
        encoding="utf-8",
    )
    script.chmod(stat.S_IRWXU)
    link = tmp_path / "claude"
    if link.exists() or link.is_symlink():
        link.unlink()
    link.symlink_to(script)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ.get('PATH', '')}")

    adapter = ClaudeCodeAdapter(_record("claude_code", config={"model": "claude-sonnet-4-5"}))
    result = await adapter.run(_request())

    assert result.status == AgentRunStatus.FAILED
    assert "claude-sonnet-4-5" in (result.error or "")
    assert "haiku" in (result.error or "")
    assert result.meta["model_mismatch"]["actual"] == "haiku"
    assert result.meta["model_fallback_marker"] == "unrecognized_model"
    assert result.meta["model"] == "claude-sonnet-4-5"


async def test_codex_writes_args_default_sandbox_flag(
    allow_test_binaries: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """codex 可写子任务默认追加 -s workspace-write，真实子进程能收到。

    回归 `--full-auto`：codex-cli 0.172.0 删了该参数，残留会让每条可写子任务
    exit 2（`error: unexpected argument '--full-auto' found`）。
    """
    _install_named_binary(tmp_path, monkeypatch, "codex")
    monkeypatch.setenv("FAKE_AGENT_ECHO_ARGS", "1")
    adapter = build_adapter(_record("codex"))

    result = await adapter.run(_request(context={"allow_writes": True}))

    assert result.status == AgentRunStatus.COMPLETED
    argv = json.loads(result.output)["argv"]
    assert argv[0] == "exec"
    assert "-s" in argv
    assert argv[argv.index("-s") + 1] == "workspace-write"
    assert "--full-auto" not in argv


async def test_codex_writes_args_from_config(
    allow_test_binaries: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """codex 的 config.writes_args 覆盖默认参数。"""
    _install_named_binary(tmp_path, monkeypatch, "codex")
    monkeypatch.setenv("FAKE_AGENT_ECHO_ARGS", "1")
    adapter = build_adapter(
        _record(
            "codex",
            config={"writes_args": ["--sandbox", "workspace-write"]},
        )
    )

    result = await adapter.run(_request(context={"allow_writes": True}))

    argv = json.loads(result.output)["argv"]
    assert "--sandbox" in argv
    assert "workspace-write" in argv
    assert "--full-auto" not in argv
    assert "-s" not in argv  # 配置覆盖默认值，两套不并存


async def test_codex_readonly_omits_writes_args(
    allow_test_binaries: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """只读子任务：即使配了 writes_args 也不能追加。"""
    _install_named_binary(tmp_path, monkeypatch, "codex")
    monkeypatch.setenv("FAKE_AGENT_ECHO_ARGS", "1")
    adapter = build_adapter(_record("codex"))

    result = await adapter.run(_request(context={"allow_writes": False}))

    argv = json.loads(result.output)["argv"]
    assert "--full-auto" not in argv
    assert "-s" not in argv  # 只读子任务一个沙箱旗标都不给


async def test_codex_bash_only_uses_default_sandbox_flag(
    allow_test_binaries: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """只给命令权限（如 code_testing）：bash_args 默认同 writes_args。"""
    _install_named_binary(tmp_path, monkeypatch, "codex")
    monkeypatch.setenv("FAKE_AGENT_ECHO_ARGS", "1")
    adapter = build_adapter(_record("codex"))

    result = await adapter.run(
        _request(context={"allow_writes": False, "allow_bash": True})
    )

    argv = json.loads(result.output)["argv"]
    assert argv[argv.index("-s") + 1] == "workspace-write"
    assert "--full-auto" not in argv


async def test_codex_bash_args_from_config(
    allow_test_binaries: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """codex 的 config.bash_args 覆盖默认命令权限参数。"""
    _install_named_binary(tmp_path, monkeypatch, "codex")
    monkeypatch.setenv("FAKE_AGENT_ECHO_ARGS", "1")
    adapter = build_adapter(
        _record(
            "codex",
            config={
                "writes_args": ["--sandbox", "workspace-write"],
                "bash_args": ["--skip-git-repo-check"],
            },
        )
    )

    result = await adapter.run(
        _request(context={"allow_writes": False, "allow_bash": True})
    )

    argv = json.loads(result.output)["argv"]
    assert "--skip-git-repo-check" in argv
    assert "--sandbox" not in argv
    assert "workspace-write" not in argv


async def test_codex_both_permissions_no_duplicate_default(
    allow_test_binaries: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """两路权限默认都是 -s workspace-write：同时放开也只追加一次。"""
    _install_named_binary(tmp_path, monkeypatch, "codex")
    monkeypatch.setenv("FAKE_AGENT_ECHO_ARGS", "1")
    adapter = build_adapter(_record("codex"))

    result = await adapter.run(
        _request(context={"allow_writes": True, "allow_bash": True})
    )

    argv = json.loads(result.output)["argv"]
    assert argv.count("-s") == 1
    assert argv.count("workspace-write") == 1
    assert "--full-auto" not in argv


async def test_hermes_writes_args_applied(
    allow_test_binaries: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """hermes 可写子任务追加 config.writes_args，真实子进程能收到。"""
    monkeypatch.setenv("FAKE_AGENT_ECHO_ARGS", "1")
    adapter = build_adapter(
        _record(
            "hermes",
            config={
                "command": _command("-p", "{prompt}"),
                "writes_args": ["--allow-write"],
            },
        )
    )

    result = await adapter.run(_request(context={"allow_writes": True}))

    assert result.status == AgentRunStatus.COMPLETED
    argv = json.loads(result.output)["argv"]
    assert argv[-1] == "--allow-write"


async def test_hermes_writes_args_default_empty(
    allow_test_binaries: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """hermes 没配 writes_args 时，可写子任务也不改变现有命令。"""
    monkeypatch.setenv("FAKE_AGENT_ECHO_ARGS", "1")
    adapter = build_adapter(
        _record("hermes", config={"command": _command("-p", "{prompt}")})
    )

    result = await adapter.run(_request(context={"allow_writes": True}))

    # fake_agent 回显的是 sys.argv[1:]（argv[0] 是解释器/脚本自身）
    argv = json.loads(result.output)["argv"]
    assert argv == ["-p", "测试指令"]


async def test_hermes_bash_args_applied(
    allow_test_binaries: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """hermes 只给命令权限时追加 config.bash_args，不追加 writes_args。"""
    monkeypatch.setenv("FAKE_AGENT_ECHO_ARGS", "1")
    adapter = build_adapter(
        _record(
            "hermes",
            config={
                "command": _command("-p", "{prompt}"),
                "writes_args": ["--allow-write"],
                "bash_args": ["--allow-bash"],
            },
        )
    )

    result = await adapter.run(
        _request(context={"allow_writes": False, "allow_bash": True})
    )

    assert result.status == AgentRunStatus.COMPLETED
    argv = json.loads(result.output)["argv"]
    assert argv == ["-p", "测试指令", "--allow-bash"]


async def test_hermes_bash_args_default_empty(
    allow_test_binaries: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """hermes 没配 bash_args 时默认不授予命令权限。"""
    monkeypatch.setenv("FAKE_AGENT_ECHO_ARGS", "1")
    adapter = build_adapter(
        _record("hermes", config={"command": _command("-p", "{prompt}")})
    )

    result = await adapter.run(_request(context={"allow_bash": True}))

    argv = json.loads(result.output)["argv"]
    assert argv == ["-p", "测试指令"]


async def test_cli_meta_records_allow_writes_and_truncated_argv(
    allow_test_binaries: list[str],
) -> None:
    """meta 记录 allow_writes / allow_bash 与截断后的 argv，完整 prompt 不落库。"""
    long_prompt = "长" * 300
    record = _record(
        config={"command": _command("--lines", "1", "--prompt", "{prompt}")}
    )

    result = await CliAdapter(record).run(
        _request(
            prompt=long_prompt,
            context={"allow_writes": True, "allow_bash": True},
        )
    )

    assert result.meta["allow_writes"] is True
    assert result.meta["allow_bash"] is True
    argv = result.meta["argv"]
    prompt_parts = [part for part in argv if "长" in part]
    assert prompt_parts, "argv 里应该保留截断后的 prompt"
    assert all(len(part) <= 201 for part in prompt_parts)
    assert prompt_parts[0].endswith("…")
    assert long_prompt not in json.dumps(argv, ensure_ascii=False)


# ---------------------------------------------------------------- codex
async def test_codex_text_parsed(
    allow_test_binaries: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """codex 纯文本输出：全文保留，末段摘要入 meta，exit_code 原样进 meta。

    A2 旧实现把 output 替换成末段，多段回答前半段被静默丢弃（真链路缺陷）。
    现在 output 必须是完整 stdout，摘要只放在 meta。
    """
    _install_named_binary(tmp_path, monkeypatch, "codex")
    adapter = build_adapter(_record("codex"))
    assert isinstance(adapter, CodexAdapter)

    result = await adapter.run(_request())

    assert result.status == AgentRunStatus.COMPLETED
    # 全文：fake_agent 输出「第一段…\n\n最终结果…」两段，都不能丢
    assert "第一段：准备完毕" in result.output
    assert "最终结果：codex 已完成任务" in result.output
    assert result.output.count("\n\n") >= 1
    # 摘要：result / conclusion 都指向末段
    assert result.meta["result"] == "最终结果：codex 已完成任务"
    assert result.meta["conclusion"] == "最终结果：codex 已完成任务"
    assert result.meta["exit_code"] == 0
    assert result.meta["output_truncated"] is False


# ---------------------------------------------------------------- 其他适配器
async def test_hermes_health_without_command() -> None:
    """Hermes 没配命令时 health 返回 offline + 原因，不抛异常。"""
    result = await HermesAdapter(_record("hermes")).health()

    assert result["ok"] is False
    assert result["status"] == "offline"
    assert "command" in result["detail"]


@pytest.mark.parametrize(
    ("raw_value", "expected"),
    [
        (0, 0),
        (1, 1),
        (None, None),
        (False, None),
        (True, None),
        (0.0, None),
        ("0", None),
    ],
)
def test_custom_http_exit_code_requires_json_integer(
    raw_value: Any, expected: int | None
) -> None:
    """HTTP JSON bool/float/string 不能被误当成整数退出码。"""
    assert _parse_exit_code(raw_value) == expected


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


def test_config_command_flags_reach_argv_for_builtin_agents() -> None:
    """config.command 里写的 flag 必须真的进 argv（三个专用适配器都要遵守）。

    这条守的是一次真实事故：``CodexAdapter`` 曾经写死 ``["codex", "exec"]``，
    自己在 ``_build_args`` 里拼参数、完全不读 ``config.command``。结果是
    config 里加的 ``--skip-git-repo-check`` 永远传不进去，codex 在任何非 git
    工作目录下都会秒失败（``Not inside a trusted directory``），而配置文件看着没问题。

    改动适配器参数构造时，这三条断言必须继续绿：配置写了就要生效。
    """
    cases: list[tuple[type[CliAdapter], str, dict[str, Any], str]] = [
        (
            CodexAdapter,
            "codex",
            {"command": ["codex", "exec", "--skip-git-repo-check", "{prompt}"]},
            "--skip-git-repo-check",
        ),
        (
            ClaudeCodeAdapter,
            "claude_code",
            {
                "command": ["claude", "-p", "{prompt}", "--output-format", "json"],
                "bash_args": [],
                "max_turns": 7,
            },
            "--max-turns",
        ),
        (
            HermesAdapter,
            "hermes",
            {"command": ["hermes", "-z", "--verbose", "{prompt}"]},
            "--verbose",
        ),
    ]
    for adapter_cls, agent_id, config, flag in cases:
        adapter = adapter_cls(_record(agent_id, config=config))
        args, use_stdin = adapter._build_args(_request(context={}))
        assert not use_stdin, f"{agent_id} 有 {{prompt}} 占位符时不该走 stdin"
        assert flag in args, f"{agent_id} 丢了 config.command 里的 {flag}：{args}"
        assert "测试指令" in args, f"{agent_id} 的 prompt 没进 argv：{args}"


def test_builtin_template_used_when_command_missing() -> None:
    """没配 config.command 时回退内置默认（codex / claude 必须有，hermes 允许为空）。"""
    codex_args, _ = CodexAdapter(_record("codex", config={}))._build_args(_request())
    assert codex_args[:2] == ["codex", "exec"]
    assert "测试指令" in codex_args

    claude_args, _ = ClaudeCodeAdapter(_record("claude_code", config={}))._build_args(
        _request()
    )
    assert claude_args[:2] == ["claude", "-p"]
    assert "测试指令" in claude_args
    assert "--permission-mode" not in claude_args  # 默认不给写权限

    hermes_args, _ = HermesAdapter(_record("hermes", config={}))._build_args(_request())
    assert hermes_args == [], "hermes 没有内置默认命令，缺配置就该是空"


def test_permission_args_follow_context_not_template() -> None:
    """权限参数由 context 现算：同一份 config，放开 bash 才出现权限 flag。"""
    config = {"command": ["codex", "exec", "--skip-git-repo-check", "{prompt}"]}
    adapter = CodexAdapter(_record("codex", config=config))

    plain, _ = adapter._build_args(_request(context={}))
    assert "--full-auto" not in plain
    assert "-s" not in plain

    with_bash, _ = adapter._build_args(_request(context={"allow_bash": True}))
    assert with_bash[with_bash.index("-s") + 1] == "workspace-write"
    assert with_bash.index("--skip-git-repo-check") < len(with_bash)

async def test_custom_http_cancel_waits_for_terminal_response_before_confirming_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP 请求不可中断；收到合法终态响应后才能确认停止。"""
    class _Response:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {"status": "completed", "output": "done"}

    class _DelayedClient:
        def __init__(self) -> None:
            self.started = asyncio.Event()
            self.release = asyncio.Event()

        async def __aenter__(self) -> _DelayedClient:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def post(self, _url: str, *, json: dict[str, Any]) -> _Response:
            del json
            self.started.set()
            await self.release.wait()
            return _Response()

    client = _DelayedClient()
    monkeypatch.setattr(
        "agent.agents.adapters.custom_http.httpx.AsyncClient",
        lambda **_kwargs: client,
    )

    class _HttpSettings:
        agent_allowed_hosts_list = ["127.0.0.1"]

    monkeypatch.setattr(
        "agent.agents.adapters.custom_http.get_settings", lambda: _HttpSettings()
    )
    monkeypatch.setattr(
        "agent.agents.adapters.custom_http.resolve_working_directory",
        lambda path, _settings: path or "/",
    )
    adapter = CustomHttpAdapter(
        _record(
            "remote",
            adapter_type="http",
            config={"endpoint": "http://127.0.0.1:8080"},
        )
    )
    request = _request(run_id="run_http_wait")
    run_task = asyncio.create_task(adapter.run(request))

    await asyncio.wait_for(client.started.wait(), timeout=1)
    assert await adapter.cancel(request.run_id) is False
    client.release.set()

    result = await asyncio.wait_for(run_task, timeout=1)
    assert result.status is AgentRunStatus.COMPLETED
    assert result.meta["stopped"] is True
    assert result.cancel_confirmed is True
    assert await adapter.stopped(request.run_id) is True

