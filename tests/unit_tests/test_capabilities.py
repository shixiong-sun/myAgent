"""执行器能力测试：跑真机（只跑只读能力，秒级完成）。

注意：这些用例跑的是**当前机器**的真实命令，所以只能在执行器实际支持的平台上跑。
`process.list` 用的是 BSD `ps` 参数（macOS 执行器），Linux 的 procps 不认（-r 是另一个意思），
在 CI 的 Ubuntu runner 上必然失败 —— 那是平台差异，不是能力坏了，因此按平台跳过。
"""

from __future__ import annotations

import sys

import pytest

from agent.executor.capabilities import capability_infos, execute


def test_capability_catalog_not_empty() -> None:
    """能力清单必须有内容，否则云端规划会无从下手。"""
    names = {cap["name"] for cap in capability_infos()}
    assert {"system.info", "disk.usage", "git.status", "shell.run"} <= names


def test_system_info_real() -> None:
    """真实采集本机系统信息。"""
    result = execute("system.info", {})
    assert result.ok, result.stderr
    assert "OS" in result.stdout
    assert result.evidence, "必须带证据"


def test_disk_usage_real() -> None:
    """真实读磁盘使用率。"""
    result = execute("disk.usage", {"path": "/"})
    assert result.ok, result.stderr
    assert "%" in result.stdout


@pytest.mark.skipif(
    sys.platform != "darwin",
    reason="process.list 用 BSD ps 参数，只在 macOS 执行器上有意义（见模块说明）",
)
def test_process_list_real() -> None:
    """真实列进程（仅 macOS）。"""
    result = execute("process.list", {"limit": 3})
    assert result.ok, result.stderr
    assert "PID" in result.stdout.upper() or "COMM" in result.stdout.upper()


def test_unknown_capability_rejected() -> None:
    """未知能力返回失败，不抛异常。"""
    result = execute("restart.the.world", {})
    assert not result.ok
    assert result.exit_code == 126


def test_shell_run_blocks_dangerous_command() -> None:
    """危险命令被沙箱拦下。"""
    result = execute("shell.run", {"command": "rm -rf ~/Desktop"})
    assert not result.ok
    assert "沙箱" in result.stderr


def test_shell_run_readonly_command() -> None:
    """白名单内的只读命令可以执行。"""
    result = execute("shell.run", {"command": "ls ~"})
    assert result.ok, result.stderr


def test_file_read_blocks_outside_root() -> None:
    """越界读文件被拒绝。"""
    result = execute("file.read", {"path": "/etc/passwd"})
    assert not result.ok
    assert "沙箱" in result.stderr
