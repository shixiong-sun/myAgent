"""B5 安全：工作目录、可执行文件白名单、HTTP Agent endpoint。

这些用例盯的都是「配置/请求写错就能把 Agent 派到允许目录之外」的路径：
    - working_directory 用 ../ 或绝对路径逃出 ALLOWED_ROOTS；
    - config.command 指向不存在 / 不可执行 / 不在白名单的二进制；
    - custom_http 的 endpoint 不是 http(s) 或主机不在 AGENT_ALLOWED_HOSTS。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import pytest

from agent.agents.adapters.cli import CliAdapter
from agent.agents.adapters.custom_http import CustomHttpAdapter
from agent.agents.base import AgentRequest
from agent.agents.registry import AgentRecord
from agent.agents.safety import UnsafeAgentRequest, resolve_working_directory
from agent.config.settings import Settings, get_settings
from agent.schemas.enums import AgentRunStatus

pytestmark = pytest.mark.anyio


class _FakeSettings:
    """只实现适配器需要字段的假配置（与旧测试里的替身保持一致）。"""

    def __init__(self, binaries: list[str]) -> None:
        self.agent_allowed_binaries_list = binaries


class _FakeHttpSettings:
    """HTTP 适配器需要的两个字段：host 白名单 + 工作目录白名单。"""

    def __init__(self, hosts: list[str]) -> None:
        self.agent_allowed_hosts_list = hosts
        self.allowed_root_list = [Path.home()]


def _record(
    adapter_type: str = "cli",
    config: dict[str, Any] | None = None,
) -> AgentRecord:
    """构造一个测试用 AgentRecord。"""
    return AgentRecord(
        id="fake_agent",
        name="fake_agent",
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


def _request(working_directory: str | None = None) -> AgentRequest:
    """构造一次测试用运行请求。"""
    return AgentRequest(
        run_id="run_1",
        agent_id="fake_agent",
        task_id="task_1",
        subtask_id="sub_1",
        prompt="测试指令",
        capability="general_task",
        working_directory=working_directory,
        timeout_seconds=10,
        context={},
    )


# ---------------------------------------------------------------- 工作目录
def test_working_directory_inside_roots(tmp_path: Path) -> None:
    """允许目录内的子目录：返回解析后的绝对路径。"""
    root = tmp_path / "root"
    sub = root / "sub"
    sub.mkdir(parents=True)
    settings = Settings(allowed_roots=str(root))

    assert resolve_working_directory(str(sub), settings) == str(sub.resolve())


def test_working_directory_empty_uses_first_root(tmp_path: Path) -> None:
    """空工作目录：落到允许目录的第一个（不是主目录）。"""
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings(allowed_roots=str(root))

    assert resolve_working_directory(None, settings) == str(root.resolve())
    assert resolve_working_directory("", settings) == str(root.resolve())


def test_working_directory_rejects_relative_escape(tmp_path: Path) -> None:
    """`../../` 逃出允许目录必须被拒。"""
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings(allowed_roots=str(root))

    with pytest.raises(UnsafeAgentRequest, match="越界"):
        resolve_working_directory(str(root / ".." / ".."), settings)


def test_working_directory_rejects_absolute_outside(tmp_path: Path) -> None:
    """绝对路径在允许目录外必须被拒。"""
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings(allowed_roots=str(root))

    with pytest.raises(UnsafeAgentRequest, match="越界"):
        resolve_working_directory("/etc", settings)


def test_working_directory_must_exist_and_be_dir(tmp_path: Path) -> None:
    """不存在 / 不是目录都要拒绝（否则 create_subprocess_exec 直接崩）。"""
    root = tmp_path / "root"
    root.mkdir()
    settings = Settings(allowed_roots=str(root))

    with pytest.raises(UnsafeAgentRequest, match="不存在"):
        resolve_working_directory(str(root / "missing"), settings)

    file_path = root / "a.txt"
    file_path.write_text("x", encoding="utf-8")
    with pytest.raises(UnsafeAgentRequest, match="不是目录"):
        resolve_working_directory(str(file_path), settings)


async def test_cli_adapter_rejects_unsafe_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """适配器第一道门：cwd 越界时连子进程都不拉起。"""
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    monkeypatch.setenv("ALLOWED_ROOTS", str(allowed))
    get_settings.cache_clear()
    monkeypatch.setattr(
        "agent.agents.adapters.cli.get_settings",
        lambda: _FakeSettings([Path(sys.executable).name]),
    )

    record = _record(config={"command": [sys.executable, "-c", "print('不该执行')"]})
    result = await CliAdapter(record).run(
        _request(working_directory=str(outside))
    )

    assert result.status == AgentRunStatus.FAILED
    assert "工作目录不安全" in (result.error or "")
    assert "越界" in (result.error or "")
    get_settings.cache_clear()


# ---------------------------------------------------------------- 可执行文件
async def test_cli_rejects_missing_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """命令指向不存在的路径：failed，错误里说清楚「不存在」。"""
    missing = tmp_path / "definitely_missing_bin"
    monkeypatch.setattr(
        "agent.agents.adapters.cli.get_settings",
        lambda: _FakeSettings([missing.name]),
    )
    record = _record(config={"command": [str(missing), "--version"]})

    result = await CliAdapter(record).run(_request())

    assert result.status == AgentRunStatus.FAILED
    assert "不存在" in (result.error or "")


async def test_cli_rejects_non_executable_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """文件存在但没有执行权限：failed，错误里说清楚「不可执行」。"""
    script = tmp_path / "noexec_bin"
    script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    script.chmod(0o644)
    monkeypatch.setattr(
        "agent.agents.adapters.cli.get_settings",
        lambda: _FakeSettings([script.name]),
    )
    record = _record(config={"command": [str(script)]})

    result = await CliAdapter(record).run(_request())

    assert result.status == AgentRunStatus.FAILED
    assert "不可执行" in (result.error or "")


async def test_cli_rejects_binary_outside_whitelist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """能解析、能执行，但 basename 不在白名单：仍然拒绝。"""
    monkeypatch.setattr(
        "agent.agents.adapters.cli.get_settings",
        lambda: _FakeSettings(["claude"]),
    )
    record = _record(
        config={"command": [sys.executable, "-c", "print('不该执行')"]}
    )

    result = await CliAdapter(record).run(_request())

    assert result.status == AgentRunStatus.FAILED
    assert "白名单" in (result.error or "")


async def test_cli_records_resolved_binary_in_meta(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """成功运行后 meta["binary"] 是实际解析到的绝对路径（审计要能追溯）。"""
    monkeypatch.setattr(
        "agent.agents.adapters.cli.get_settings",
        lambda: _FakeSettings([Path(sys.executable).name]),
    )
    record = _record(
        config={"command": [sys.executable, "-c", "print('ok')"]}
    )

    result = await CliAdapter(record).run(_request())

    assert result.status == AgentRunStatus.COMPLETED
    binary = str(result.meta["binary"])
    assert os.path.isabs(binary)
    assert Path(binary).samefile(sys.executable)


# ---------------------------------------------------------------- HTTP endpoint
async def test_http_agent_rejects_non_http_scheme(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """endpoint 只允许 http/https，ftp/file 等一律拒绝。"""
    monkeypatch.setattr(
        "agent.agents.adapters.custom_http.get_settings",
        lambda: _FakeHttpSettings(["127.0.0.1"]),
    )
    record = _record(
        adapter_type="http", config={"endpoint": "ftp://127.0.0.1/run"}
    )

    result = await CustomHttpAdapter(record).run(_request())

    assert result.status == AgentRunStatus.FAILED
    assert "协议" in (result.error or "")


async def test_http_agent_rejects_host_outside_allowlist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """endpoint 主机不在 AGENT_ALLOWED_HOSTS：不出网，直接 failed。"""
    monkeypatch.setattr(
        "agent.agents.adapters.custom_http.get_settings",
        lambda: _FakeHttpSettings(["127.0.0.1", "localhost"]),
    )
    record = _record(
        adapter_type="http", config={"endpoint": "http://evil.example/run"}
    )

    result = await CustomHttpAdapter(record).run(_request())

    assert result.status == AgentRunStatus.FAILED
    assert "主机不在允许列表" in (result.error or "")


def test_agent_allowed_hosts_default_is_loopback_only() -> None:
    """AGENT_ALLOWED_HOSTS 留空时默认只允许本机回环地址。"""
    settings = Settings(agent_allowed_hosts="")
    assert settings.agent_allowed_hosts_list == ["127.0.0.1", "localhost"]

    custom = Settings(agent_allowed_hosts="Agent.Example, 10.0.0.5")
    assert custom.agent_allowed_hosts_list == ["agent.example", "10.0.0.5"]
