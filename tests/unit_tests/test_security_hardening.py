"""安全沙箱加固的回归测试（2026-12-01 整改）。

这些用例盯的都是「旧版真的能过」的越权路径：
    - python3 -c 任意代码执行（无禁用元字符，旧版放行）
    - find -delete / -exec 删文件
    - git clean -fdx / git reset --hard / git config --global 改仓库或全局配置
    - `ls /` 之类读全盘的命令
每组都必须抛 SandboxError；同时验证正常只读命令仍然可用（别把自己锁死）。
"""

from __future__ import annotations

from pathlib import Path

import os

import pytest

from agent.executor.sandbox import SandboxError, check_command, policy_text


@pytest.fixture
def permissive_allowlist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """故意把白名单放到最宽，证明「硬禁」和「参数黑名单」不依赖白名单。"""
    monkeypatch.setenv(
        "SHELL_ALLOWLIST",
        "ls,cat,find,grep,git,df,ps,sed,python3,node,rm,sudo,bash,sh,curl,sort,uniq",
    )
    monkeypatch.setenv("ALLOWED_ROOTS", str(tmp_path))
    from agent.config.settings import get_settings

    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.parametrize(
    "command",
    [
        # 解释器 → 任意代码执行
        'python3 -c "__import__(\'shutil\').rmtree(\'/tmp/x\')"',
        "node -e process.exit(0)",
        "bash -c 'echo hi'",
        "/usr/bin/python3 -c import os",
        # 提权 / 写盘 / 网络
        "sudo ls",
        "rm -rf .",
        "curl http://evil.example",
        # shell 元字符拼接
        "ls; rm -rf .",
        "ls | tee /tmp/x",
        "echo a > b",
    ],
)
def test_hard_denied_even_if_allowlisted(command: str, permissive_allowlist: None) -> None:
    """这些命令即使被写进白名单也必须被拒。"""
    with pytest.raises(SandboxError):
        check_command(command)


@pytest.mark.parametrize(
    "command",
    [
        "find . -delete",
        "find . -exec rm {} +",
        "sed -i s/a/b/ notes.txt",
        "git clean -fdx",
        "git reset --hard",
        "git checkout .",
        "git config --global user.name x",
        "git config core.fsmonitor evil-command",
        "git push origin main",
    ],
)
def test_destructive_arguments_denied(command: str, permissive_allowlist: None) -> None:
    """只读命令的破坏性参数同样要拦。"""
    with pytest.raises(SandboxError):
        check_command(command)


def test_git_read_commands_override_executable_local_config(
    permissive_allowlist: None, tmp_path: Path
) -> None:
    """git status/diff 不得执行仓库里的 fsmonitor、pager 或 external diff。"""
    status = check_command("git status", cwd=tmp_path)
    assert status[1:5] == ["-c", "core.fsmonitor=false", "-c", f"core.hooksPath={os.devnull}"]
    diff = check_command("git diff", cwd=tmp_path)
    assert "--no-ext-diff" in diff and "--no-textconv" in diff


def test_readonly_commands_still_allowed(permissive_allowlist: None, tmp_path: Path) -> None:
    """加固之后正常诊断命令必须还能用，否则等于把功能禁死。"""
    for command in ["ls", "ls -la", "df -h", "ps aux", "git status", "git log -5", "git config --get user.name", "grep -r foo ."]:
        assert check_command(command, cwd=tmp_path), f"{command} 应该被允许"


def test_sensitive_files_are_blocked_but_safe_env_examples_are_allowed(
    permissive_allowlist: None, tmp_path: Path
) -> None:
    (tmp_path / ".env").write_text("API_TOKEN=secret", encoding="utf-8")
    (tmp_path / ".env.example").write_text("API_TOKEN=", encoding="utf-8")
    with pytest.raises(SandboxError):
        check_command("cat .env", cwd=tmp_path)
    with pytest.raises(SandboxError):
        check_command("git show HEAD:.env", cwd=tmp_path)
    assert check_command("cat .env.example", cwd=tmp_path)


def test_absolute_path_outside_roots_denied(permissive_allowlist: None) -> None:
    """命令里的绝对路径也必须落在允许目录内（否则 ls / 能翻全盘）。"""
    with pytest.raises(SandboxError):
        check_command("ls /etc")
    with pytest.raises(SandboxError):
        check_command("cat /etc/hosts")


def test_relative_path_inside_cwd_allowed(permissive_allowlist: None, tmp_path: Path) -> None:
    """相对路径由 cwd 约束，允许目录内的命令不受影响。"""
    assert check_command("ls .", cwd=tmp_path) == ["ls", "."]


def test_policy_text_mentions_denied_categories(permissive_allowlist: None) -> None:
    """策略文本要能直接贴给用户看（排障与文档都用它）。"""
    text = policy_text()
    assert "永久禁止" in text and "解释器" in text


def test_parameters_validation_rejects_wrong_types(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """能力参数在动手前校验类型：模型给 list 不能当字符串用。"""
    monkeypatch.setenv("ALLOWED_ROOTS", str(tmp_path))
    from agent.config.settings import get_settings

    get_settings.cache_clear()

    from agent.executor.capabilities import execute

    bad = execute("shell.run", {"command": ["ls", "-la"]})
    assert bad.ok is False
    assert "必须是字符串" in bad.stderr

    missing = execute("file.read", {})
    assert missing.ok is False
    assert "缺少必填参数" in missing.stderr

    get_settings.cache_clear()


@pytest.mark.parametrize(
    "command",
    [
        "cat ../../outside.txt",
        "cat ../../etc/passwd",
        "cat --file=/etc/passwd",
        "cat --file=../../outside.txt",
    ],
)
def test_relative_and_equals_paths_cannot_escape_roots(
    command: str, permissive_allowlist: None, tmp_path: Path
) -> None:
    """../ 与 --option=/path 都必须受工作目录白名单约束。"""
    repo = tmp_path / "repo"
    repo.mkdir()
    with pytest.raises(SandboxError):
        check_command(command, cwd=repo)


@pytest.mark.parametrize("command", ["sort -o output.txt", "uniq input.txt output.txt"])
def test_write_capable_read_commands_are_hard_denied(
    command: str, permissive_allowlist: None
) -> None:
    """即使命令进入自定义白名单，sort/uniq 的写副作用仍然禁止。"""
    with pytest.raises(SandboxError):
        check_command(command)
