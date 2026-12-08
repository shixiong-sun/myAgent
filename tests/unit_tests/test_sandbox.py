"""沙箱单元测试：这是执行器侧的安全底线，必须逐条钉死。

2026-12-09 起白名单是 **fail-closed**：`ALLOWED_ROOTS` 留空 = 拒绝一切（生产直接报错）。
所以这里每个用例都自己钉住环境变量，不再依赖机器上的 `.env`，也不再依赖
「空配置回落 `$HOME`」那个已经作废的旧默认值。
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from agent.config.settings import get_settings
from agent.executor.sandbox import SandboxError, check_command, clamp_text, resolve_path


@pytest.fixture
def home_roots(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """把工作目录白名单显式设成 `$HOME`（旧的「家目录内允许」语义，但现在是显式配置）。"""
    monkeypatch.setenv("ALLOWED_ROOTS", str(Path.home()))
    monkeypatch.delenv("TOOL_ALLOWED_ROOTS", raising=False)
    get_settings.cache_clear()
    yield Path.home()
    get_settings.cache_clear()


def test_path_inside_allowed_root_allowed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """白名单内的路径允许（不再默认 `$HOME`，由配置决定）。"""
    monkeypatch.setenv("ALLOWED_ROOTS", str(tmp_path))
    monkeypatch.delenv("TOOL_ALLOWED_ROOTS", raising=False)
    get_settings.cache_clear()
    try:
        resolved = resolve_path(str(tmp_path / "x.txt"))
        assert resolved == (tmp_path / "x.txt").resolve()
    finally:
        get_settings.cache_clear()


def test_empty_allowed_roots_denies_everything(monkeypatch: pytest.MonkeyPatch) -> None:
    """A1：空配置必须**拒绝一切**，不许回落 `$HOME`（原来的 fail-open 就是这个洞）。"""
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("ALLOWED_ROOTS", "")
    monkeypatch.delenv("TOOL_ALLOWED_ROOTS", raising=False)
    get_settings.cache_clear()
    try:
        assert get_settings().allowed_root_list == []
        with pytest.raises(SandboxError):
            resolve_path("~/")
        with pytest.raises(SandboxError):
            resolve_path(str(Path.home() / "Desktop" / "anything.txt"))
    finally:
        get_settings.cache_clear()


def test_empty_allowed_roots_raises_in_production(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """生产环境空配置必须启动即报错，而不是悄悄全放行。"""
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("ALLOWED_ROOTS", "")
    get_settings.cache_clear()
    try:
        with pytest.raises(RuntimeError, match="ALLOWED_ROOTS"):
            _ = get_settings().allowed_root_list
    finally:
        get_settings.cache_clear()


def test_tool_roots_take_precedence_for_file_tools(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`TOOL_ALLOWED_ROOTS` 只影响文件工具；工作目录白名单独立。"""
    work = tmp_path / "work"
    tools = tmp_path / "tools"
    work.mkdir()
    tools.mkdir()
    (tools / "a.txt").write_text("x", encoding="utf-8")
    monkeypatch.setenv("ALLOWED_ROOTS", str(work))
    monkeypatch.setenv("TOOL_ALLOWED_ROOTS", str(tools))
    get_settings.cache_clear()
    try:
        assert resolve_path(str(tools / "a.txt")) == (tools / "a.txt").resolve()
        # 工作目录在 work 里，但它不是「文件工具可读区」，所以文件读被拒
        with pytest.raises(SandboxError):
            resolve_path(str(work / "anything.txt"))
        # 命令参数走工作目录白名单：work 内可以，tools 内不行
        assert check_command(f"ls {work}") == ["ls", str(work)]
        with pytest.raises(SandboxError):
            check_command(f"ls {tools}")
    finally:
        get_settings.cache_clear()


def test_etc_passwd_denied(home_roots: Path) -> None:
    """系统目录必须拒绝。"""
    with pytest.raises(SandboxError):
        resolve_path("/etc/passwd")


def test_path_traversal_denied(home_roots: Path) -> None:
    """用 .. 跳出白名单也要拒绝（resolve 会把 .. 展开）。"""
    with pytest.raises(SandboxError):
        resolve_path("~/../../etc/passwd")


def test_missing_path_rejected_when_required(home_roots: Path) -> None:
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
