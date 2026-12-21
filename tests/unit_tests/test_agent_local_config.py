"""云端 / 本机 Agent 配置拆分 + 工作目录分层校验 + 取消回执的边界测试。

覆盖三件事（都属于「云端调度 Mac」这条链路的前提）：
    1. 本机配置（agents.local.yaml）优先，主配置（云端视角）只做兜底；
    2. 工作目录：云端只校验形状，本机校验存在性与白名单；
    3. Host 侧取消要真的杀掉进程并回 stopped。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from agent.agents.adapters.cli import CliAdapter
from agent.agents.base import AgentRequest
from agent.agents.registry import AgentRecord
from agent.agents.safety import UnsafeAgentRequest, resolve_working_directory
from agent.config.settings import get_settings
from agent.executor.host_runner import (
    AgentHostRunner,
    load_local_agent,
    local_agent_ids,
)
from agent.schemas.enums import AgentRunStatus, MessageType

pytestmark = pytest.mark.anyio


def _write(path: Path, agents: list[dict[str, Any]]) -> Path:
    """把 agents 列表写成 yaml 配置。"""
    path.write_text(yaml.safe_dump({"agents": agents}, allow_unicode=True), encoding="utf-8")
    return path


def _entry(
    agent_id: str,
    adapter_type: str,
    capabilities: list[str],
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构造一条最小 Agent 配置。"""
    return {
        "id": agent_id,
        "name": agent_id,
        "adapter_type": adapter_type,
        "capabilities": capabilities,
        "config": config or {},
        "max_concurrency": 1,
        "timeout_seconds": 30,
    }


# ------------------------------------------------------------ 配置拆分
def test_local_config_wins_and_main_fills_gaps(tmp_path: Path) -> None:
    """同名 id 以本机配置为准；本机没写的条目回退主配置。"""
    local = _write(
        tmp_path / "agents.local.yaml",
        [_entry("claude_code", "cli", ["code_edit"], {"command": ["/bin/echo", "{prompt}"]})],
    )
    # 云端视角的同名条目即使存在也不该被本机侧读到
    _write(
        tmp_path / "agents.yaml",
        [
            _entry("claude_code", "host", ["code_edit"]),
            _entry("mac_host", "host", ["system_info"]),
        ],
    )
    # 显式传本机配置路径，仓库根目录的 config/ 不参与
    record = load_local_agent("claude_code", local)
    assert record is not None
    assert record.adapter_type == "cli"
    assert record.config["command"][0] == "/bin/echo"

    # 本机文件里没有 mac_host：显式指定本机文件时不会去读主配置（云端视角的 host）
    assert load_local_agent("mac_host", local) is None


def test_repo_config_split_resolves_to_cli_on_host() -> None:
    """仓库默认配置：云端视角是 host，本机视角解析出来必须是能拉起命令的 cli。"""
    record = load_local_agent("claude_code")
    assert record is not None
    assert record.adapter_type == "cli"
    command = record.config["command"]
    assert isinstance(command, list) and command[0].endswith("claude")

    assert "claude_code" in local_agent_ids()


def test_local_agent_ids_only_lists_runnable_agents(tmp_path: Path) -> None:
    """上报给云端的 agent_ids 只包含真正配了 command 的条目。"""
    config = _write(
        tmp_path / "agents.local.yaml",
        [
            _entry("claude_code", "cli", ["code_edit"], {"command": ["/bin/echo"]}),
            _entry("hermes", "cli", ["general_task"], {}),
            _entry("mac_host", "host", ["system_info"]),
        ],
    )
    assert local_agent_ids(config) == ["claude_code"]


def test_settings_local_config_path_default() -> None:
    """默认指向 config/agents.local.yaml（仓库内文件确实存在）。"""
    path = get_settings().agent_config_local_file
    assert path.name == "agents.local.yaml"
    assert path.exists(), "仓库里应自带一份本机 Agent 配置模板"


# ------------------------------------------------------------ 工作目录分层
def test_declared_mode_accepts_path_missing_locally() -> None:
    """declared：本机不存在的绝对路径也放行（云端没有 Mac 的目录）。"""
    target = "/Users/someone/Projects/FishMind"
    assert resolve_working_directory(target, mode="declared") == target


@pytest.mark.parametrize(
    "bad",
    [
        "relative/path",
        "../escape",
        "/tmp/../etc",
        "/tmp/bad\x00dir",
        "//server/share",
        # 真实 case：用户说「检查当前工作区目录里都有哪些文件」，真实模型把
        # 「目录）」这段中文连同全角右括号当成了工作目录，下发成 /目录）。
        # 执行端 cd 到 /目录） 必然失败，还看不出哪里错了。
        "/目录）",
        "/tmp/项目（旧）",
        "/tmp/a、b",
        # 模型去掉全角括号后再来一次：仍是自然语言碎片（单段纯中文、无 ASCII）
        "/目录",
        "/项目",
    ],
)
def test_declared_mode_rejects_bad_shapes(bad: str) -> None:
    """declared：相对路径 / .. 逃逸 / 控制字符 / 网络路径 / 全角标点 / 单段纯中文一律拒。"""
    with pytest.raises(UnsafeAgentRequest):
        resolve_working_directory(bad, mode="declared")


@pytest.mark.parametrize(
    "good",
    [
        "/tmp",
        "/Users/someone/Projects/FishMind",
        "/Users/someone/Projects/项目",  # 多段中文目录：合法，不能误杀
        "~/Projects/项目",
    ],
)
def test_declared_mode_keeps_real_paths(good: str) -> None:
    """declared：真实路径形状（含多段中文）必须放行 —— 修 bug 不能把合法用法一起挡掉。"""
    assert resolve_working_directory(good, mode="declared")


def test_declared_mode_rejects_empty() -> None:
    """declared：空路径没有意义（调用方应先判空）。"""
    with pytest.raises(UnsafeAgentRequest):
        resolve_working_directory("", mode="declared")


def test_local_mode_still_requires_existence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """local：真正的执行机仍然要求路径存在且在 allowed_roots 内。"""
    monkeypatch.setenv("ALLOWED_ROOTS", str(tmp_path))
    get_settings.cache_clear()
    try:
        inside = tmp_path / "proj"
        inside.mkdir()
        assert resolve_working_directory(str(inside), mode="local") == str(inside)

        with pytest.raises(UnsafeAgentRequest):
            resolve_working_directory(str(tmp_path / "missing"), mode="local")

        outside = Path("/etc")
        with pytest.raises(UnsafeAgentRequest):
            resolve_working_directory(str(outside), mode="local")
    finally:
        get_settings.cache_clear()


# ------------------------------------------------------------ 取消要真停
async def test_cli_adapter_cancel_kills_process_and_confirms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """cancel 必须等到进程真的退出，stopped() 才能回报 True。"""
    import os
    import stat

    monkeypatch.setenv("ALLOWED_ROOTS", str(tmp_path))
    get_settings.cache_clear()

    # 可执行文件必须在白名单内（claude/codex/hermes），所以造一个假 claude
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "claude"
    script.write_text(
        f"#!{sys.executable}\nimport time\ntime.sleep(60)\n", encoding="utf-8"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    record = AgentRecord(
        id="claude_code",
        name="Claude Code",
        adapter_type="cli",
        capabilities=["code_edit"],
        config={"command": ["claude", "{prompt}"]},
        enabled=True,
        status="online",
        max_concurrency=1,
        timeout_seconds=60,
        last_health_at=None,
        last_error=None,
    )
    adapter = CliAdapter(record)
    request = AgentRequest(
        run_id="run_kill",
        agent_id="claude_code",
        task_id="task_1",
        subtask_id="sub_1",
        prompt="x",
        capability="code_edit",
        working_directory=str(tmp_path),
        timeout_seconds=60,
        context={},
    )

    import asyncio

    run_task = asyncio.create_task(adapter.run(request))
    # 等子进程真正注册进 _active（轮询而不是 sleep）
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 5
    while "run_kill" not in adapter._active:
        assert loop.time() < deadline, "子进程没有启动"
        await asyncio.sleep(0.01)

    await adapter.cancel("run_kill")
    assert await adapter.stopped("run_kill") is True

    result = await asyncio.wait_for(run_task, timeout=10)
    assert result.status is AgentRunStatus.CANCELLED


async def test_host_runner_does_not_confirm_unknown_run_stopped(tmp_path: Path) -> None:
    """没有本地运行记录时不能伪造停止确认，避免云端基于未知状态重试。"""
    runner = AgentHostRunner()
    assert await runner.cancel("run_unknown") is False


async def test_host_runner_degrades_on_missing_local_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Host 侧工作目录不存在：降级到默认目录继续跑，并在日志与 meta 里留下痕迹。

    为什么不直接失败：
        工作目录只是「让 Agent 少猜路径」的增强信息。模型偶尔把中文里的词当目录名
        （真实案例：「查看磁盘分区」→ working_directory="/分区"），本机当然没有这个目录。
        为此把整个子任务判死，用户只会看到一句「路径越界」而不知道发生了什么；
        正确做法是丢掉这个目录、按默认目录跑，并把「降级了」写进日志和结果 meta。
    """
    monkeypatch.setenv("ALLOWED_ROOTS", str(tmp_path))
    # 可执行文件白名单默认只有 claude/codex/hermes，echo 要显式放进来
    monkeypatch.setenv("AGENT_ALLOWED_BINARIES", "echo")
    get_settings.cache_clear()
    config = _write(
        tmp_path / "agents.local.yaml",
        [
            # 用中性的 id：claude_code 会走专用适配器（它自己解析 claude 可执行文件），
            # 这里要验证的是「宿主侧工作目录降级」，不是专用适配器行为
            _entry(
                "echo_agent",
                "cli",
                ["code_edit"],
                {"command": ["/bin/echo", "ran anyway"]},
            )
        ],
    )
    sent: list[tuple[MessageType, str | None, dict[str, Any]]] = []

    async def send(kind: MessageType, task_id: str | None, payload: dict[str, Any]) -> None:
        sent.append((kind, task_id, payload))

    runner = AgentHostRunner()
    try:
        await runner.handle_run(
            send,
            {
                "run_id": "run_missing_dir",
                "agent_id": "echo_agent",
                "task_id": "task_1",
                "prompt": "x",
                "working_directory": str(tmp_path / "nope"),
                "timeout_seconds": 20,
            },
            config_path=config,
        )
    finally:
        get_settings.cache_clear()

    kinds = [item[0] for item in sent]
    # 降级而不是判死：Agent 真的被拉起来了
    assert MessageType.AGENT_STARTED in kinds
    assert MessageType.AGENT_COMPLETED in kinds
    assert MessageType.AGENT_FAILED not in kinds
    # 日志里必须有降级说明（用户在 App 的「运行记录 / 日志」里能看到）
    warnings = [item for item in sent if item[0] is MessageType.AGENT_LOG]
    assert any("在本机不可用" in str(item[2].get("message", "")) for item in warnings)
    # 结果 meta 里也要留痕，便于事后审计
    completed = next(item for item in sent if item[0] is MessageType.AGENT_COMPLETED)
    meta = completed[2].get("meta") or {}
    assert "working_directory_fallback" in meta
