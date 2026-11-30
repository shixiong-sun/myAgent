"""执行器能力测试：跑真机（只跑只读能力，秒级完成）。"""

from __future__ import annotations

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


def test_process_list_real() -> None:
    """真实列进程。"""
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
