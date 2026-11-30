"""沙箱单元测试：这是执行器侧的安全底线，必须逐条钉死。"""

from __future__ import annotations

from pathlib import Path

import pytest

from agent.executor.sandbox import SandboxError, check_command, clamp_text, resolve_path


def test_home_path_allowed() -> None:
    """用户主目录内的路径允许。"""
    resolved = resolve_path("~/")
    assert resolved == Path.home().resolve()


def test_etc_passwd_denied() -> None:
    """系统目录必须拒绝。"""
    with pytest.raises(SandboxError):
        resolve_path("/etc/passwd")


def test_path_traversal_denied() -> None:
    """用 .. 跳出白名单也要拒绝（resolve 会把 .. 展开）。"""
    with pytest.raises(SandboxError):
        resolve_path("~/../../etc/passwd")


def test_missing_path_rejected_when_required() -> None:
    """要求存在时必须报错。"""
    with pytest.raises(SandboxError):
        resolve_path("~/绝对不存在的文件_12345.txt", must_exist=True)


def test_command_allowlisted() -> None:
    """白名单内的命令正常切分。"""
    assert check_command("ls -la") == ["ls", "-la"]


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf ~",          # 首词不在白名单
        "sudo ls",           # 首词不在白名单
        "ls; rm -rf ~",      # 命令注入
        "ls | grep x",       # 管道拼接
        "cat /etc/passwd > ~/out",  # 重定向
        "echo `whoami`",     # 反引号
        "",                  # 空命令
    ],
)
def test_dangerous_commands_rejected(command: str) -> None:
    """危险命令一律拒绝。"""
    with pytest.raises(SandboxError):
        check_command(command)


def test_clamp_text() -> None:
    """超长输出被截断并留下说明。"""
    text = clamp_text("a" * 100, limit=10)
    assert text.startswith("a" * 10)
    assert "截断" in text
