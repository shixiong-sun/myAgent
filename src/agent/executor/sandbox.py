"""沙箱：执行器侧的「最后一道门」。

即使云端被攻破、或者模型瞎规划，真正在 Mac 上动手前的检查都在这里：
    1. 路径必须在允许目录内（防 /etc/passwd、防 ~/../..）；
    2. 命令首词必须在白名单里，且**解释器/提权/写盘/网络工具永久硬禁**；
    3. 禁止 shell 元字符（; | & > < ` $()），防止「ls; rm -rf ~」这种拼接注入；
    4. 禁止「只读命令的写副作用」参数：find -delete / -exec、sed -i、--output 等；
    5. 命令里出现的绝对路径也必须落进允许目录（否则 `ls /` 就能翻整台机器）；
    6. 每条命令都有超时，防止卡死。

2026-12-01 整改原因（旧版有真洞）：
    旧白名单直接放行 `python3` 和 `git`，而 `python3 -c "__import__('shutil').rmtree(...)"`
    里没有任何被禁元字符 → 等于给了本机任意代码执行；`find . -delete`、
    `git clean -fdx`、`git reset --hard` 同样畅通。现在：
    - 解释器/提权/写盘/网络/包管理器进 HARD_DENIED，写进 .env 也不放行；
    - `git` 只允许只读子命令，`git config` 只允许读；
    - 增加参数级黑名单与绝对路径校验。

注意：这是「降低风险」，不是「绝对安全」。V1 用它挡住误操作与明显越权就够了。
"""

from __future__ import annotations  # noqa: I001

from collections.abc import Sequence
import os
from pathlib import Path
import re
import shlex

from agent.config.settings import get_settings


_SENSITIVE_PATH_PARTS = {".git", ".ssh", ".aws", ".gnupg"}
_SENSITIVE_FILE_NAMES = {
    ".env", ".netrc", ".npmrc", ".pypirc", "id_rsa", "id_ed25519",
    "id_ecdsa", "credentials", "credentials.json", "service-account.json", "secrets.json", "agents.local.yaml", "agents.local.yml",
}
_SAFE_ENV_EXAMPLES = {".env.example", ".env.sample", ".env.template"}


def _is_sensitive_path(path: Path) -> bool:
    """拒绝命令参数绕过文件工具读取凭据文件或 Git 配置。"""
    parts = {part.lower() for part in path.parts}
    name = path.name.lower()
    if parts & _SENSITIVE_PATH_PARTS:
        return True
    if name in _SAFE_ENV_EXAMPLES:
        return False
    return (
        name in _SENSITIVE_FILE_NAMES
        or name.startswith(".env.")
        or name.endswith((".pem", ".key", ".p12", ".pfx"))
    )


class SandboxError(PermissionError):
    """沙箱拒绝执行的异常。"""


# 会导致命令拼接/重定向的字符，一律拒绝
_FORBIDDEN_TOKENS = (";", "|", "&", ">", "<", "`", "$(", "&&", "||", "\n", "\r", "\x00")

# 硬禁首词：解释器、提权、写盘、网络、包管理器。
# 即使被用户写进 SHELL_ALLOWLIST 也一律拒绝 —— 它们等于把沙箱整个绕过。
HARD_DENIED_FIRST_WORDS: frozenset[str] = frozenset(
    {
        # 解释器：一条 -c 就是任意代码执行
        "python", "python2", "python3", "node", "nodejs", "deno", "bun", "perl", "ruby",
        "php", "lua", "osascript", "eval", "exec", "source", "xargs", "env", "nohup",
        # shell
        "bash", "sh", "zsh", "fish", "ksh", "csh", "dash", "tcsh",
        # 写盘 / 删改
        "rm", "rmdir", "mv", "cp", "ln", "chmod", "chown", "chgrp", "truncate", "shred",
        "touch", "tee", "dd", "mkfs", "install", "rsync", "ditto", "sips", "defaults",
        # 网络
        "curl", "wget", "nc", "ncat", "netcat", "telnet", "ssh", "scp", "sftp", "ftp",
        # 权限 / 进程 / 计划任务
        "sudo", "su", "doas", "sudoedit", "kill", "pkill", "killall", "launchctl",
        # sort -o / uniq INPUT OUTPUT 等存在写副作用，不能作为只读命令放行
        "sort", "uniq",
        "crontab", "at", "open",
        # 包管理器（能装东西 = 能改系统）
        "brew", "npm", "npx", "pnpm", "yarn", "pip", "pip3", "uv", "cargo", "rustc", "go",
    }
)

# git 只放行这些只读子命令；clean / reset --hard / push / checkout 全部拒绝
_GIT_SAFE_SUBCOMMANDS: frozenset[str] = frozenset(
    {
        "status", "log", "diff", "show", "branch", "remote", "rev-parse", "rev-list",
        "describe", "blame", "shortlog", "ls-files", "ls-tree", "cat-file", "config",
    }
)
# git config 只允许读，不允许 --global / --unset / --add
_GIT_CONFIG_WRITE_FLAGS = (
    "--global", "--system", "--unset", "--add", "--replace-all",
    "--rename-section", "--remove-section",
)

# 参数级黑名单：(正则, 拒绝原因)。在拼好的整条命令上匹配。
_ARG_DENY_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"(^|\s)(-delete|-exec|-execdir|-ok|-okdir|-fprint0?|-fprintf|-fls)(=|\s|$)"),
        "find 的写/执行类参数被禁止（-delete / -exec …）",
    ),
    (re.compile(r"(^|\s)-i\b"), "原地修改类参数（-i / sed -i）被禁止"),
    (re.compile(r"(^|\s)--output(=|\s|$)"), "--output 会写文件，被禁止"),
    (re.compile(r"(^|\s)(--in-place|--remove-source-files|--delete)\b"), "写/删类参数被禁止"),
    (re.compile(r"(^|\s)-[a-zA-Z]*[dD]\s*\{\}"), "find 删除简写被禁止"),
)

_MAX_ARGS = 24
_MAX_COMMAND_CHARS = 500


def resolve_under_roots(
    raw_path: str, roots: Sequence[Path], must_exist: bool = False
) -> Path:
    """把路径解析成绝对路径，并校验落在给定的允许目录内。

    单独抽出来的原因：执行器沙箱和 Agent 适配器（agents/safety.py）必须用
    **同一套**目录规则，否则两处各写一份，迟早出现「这边放行那边拦截」的洞。

    Args:
        raw_path: 原始路径，支持 ~ 展开；空字符串默认用户主目录。
        roots: 允许的根目录列表（调用方负责解析成绝对路径）。
        must_exist: 是否要求路径必须存在。

    Raises:
        SandboxError: 路径非法、越界或不存在。
    """
    if not raw_path.strip():
        candidate = Path.home()
    else:
        candidate = Path(raw_path).expanduser()

    try:
        resolved = candidate.resolve(strict=False)
    except OSError as exc:  # 例如路径里有非法字符
        raise SandboxError(f"路径非法：{raw_path}（{exc}）") from exc

    if not any(resolved == root or root in resolved.parents for root in roots):
        raise SandboxError(
            f"路径越界：{resolved} 不在允许目录内（允许：{', '.join(str(r) for r in roots)}）"
        )
    if must_exist and not resolved.exists():
        raise SandboxError(f"路径不存在：{resolved}")
    return resolved


def resolve_path(
    raw_path: str, must_exist: bool = False, *, roots: Sequence[Path] | None = None
) -> Path:
    """把用户/模型给的路径解析成绝对路径，并校验在允许目录内。

    Args:
        raw_path: 原始路径，支持 ~ 展开；空字符串默认用户主目录。
        must_exist: 是否要求路径必须存在（读文件时要求）。
        roots: 允许根目录；不传则取 ``settings.tool_allowed_root_list``
            （文件工具的可读区，未单独配置时等同于 ``allowed_root_list``）。
            命令参数里的路径应显式传 ``get_settings().allowed_root_list``，
            因为命令跑在「工作目录」语义下。

    Raises:
        SandboxError: 越界或不存在。
    """
    effective = list(roots) if roots is not None else get_settings().tool_allowed_root_list
    return resolve_under_roots(raw_path, effective, must_exist=must_exist)


def _check_git_subcommand(parts: list[str]) -> None:
    """Git 只允许只读子命令，且禁止用户覆盖安全配置。"""
    override_flags = {"-c", "--config-env", "--git-dir", "--work-tree", "-C"}
    if any(part in {"--ext-diff", "--textconv"} for part in parts[1:]):
        raise SandboxError("Git external diff/textconv 被禁止")
    if any(
        part in override_flags
        or part.startswith(("--config-env=", "--git-dir=", "--work-tree="))
        for part in parts[1:]
    ):
        raise SandboxError("git 的配置覆盖/目录切换参数被禁止")
    sub = next((p for p in parts[1:] if not p.startswith("-")), "")
    if sub not in _GIT_SAFE_SUBCOMMANDS:
        raise SandboxError(
            f"git 子命令 {sub!r} 不在只读白名单内（允许：{', '.join(sorted(_GIT_SAFE_SUBCOMMANDS))}）"
        )
    if sub == "config":
        for flag in _GIT_CONFIG_WRITE_FLAGS:
            if flag in parts:
                raise SandboxError(f"git config 的写操作 {flag} 被禁止（只允许读取）")
        read_flags = {"--get", "--get-all", "--get-regexp", "--list", "-l", "--show-origin", "--show-scope"}
        if not any(flag in parts for flag in read_flags):
            raise SandboxError("git config 只允许显式只读查询（--get / --list 等），禁止隐式写配置")


def _check_arg_paths(parts: list[str], cwd: str | Path | None = None) -> None:
    """检查命令参数中的绝对、相对及 --option=/path 形式路径。"""
    roots = get_settings().allowed_root_list
    base = Path(cwd).expanduser().resolve() if cwd else Path.cwd().resolve()
    for part in parts[1:]:
        if not part:
            continue
        value = part
        option_name = ""
        if part.startswith("-"):
            if "=" not in part:
                continue
            option_name, value = part.split("=", 1)
        if not value or value.startswith("-"):
            continue
        candidate = Path(value).expanduser()
        if not candidate.is_absolute():
            candidate = base / candidate
        if _is_sensitive_path(candidate):
            raise SandboxError(f"命令参数访问敏感路径被禁止：{value}")
        if Path(parts[0]).name == "git" and ":" in value:
            git_path = value.split(":", 1)[1]
            if _is_sensitive_path(Path(git_path)):
                raise SandboxError(f"Git 历史中的敏感路径访问被禁止：{value}")
        # 既检查显式路径，也检查当前工作目录中确实存在的普通文件名，
        # 防止 cat secret.txt 这种没有斜杠的参数绕过白名单。
        explicit_path = (
            value.startswith(("/", "~", ".", "\\\\"))
            or "/" in value
            or "\\\\" in value
            or option_name in {"--file", "--output", "--input", "--config", "--path"}
        )
        if not explicit_path and not (candidate.exists() or candidate.is_symlink()):
            continue
        resolve_path(str(candidate), roots=roots)


def check_command(command: str, cwd: str | Path | None = None) -> list[str]:
    """校验并切分 shell 命令。

    Returns:
        切分好的参数列表（给 subprocess 用，永远不设 shell=True）。

    Raises:
        SandboxError: 命令为空、含禁用字符/参数、首词不在白名单、或路径越界。
    """
    settings = get_settings()
    command = command.strip()
    if not command:
        raise SandboxError("命令为空")
    if len(command) > _MAX_COMMAND_CHARS:
        raise SandboxError(f"命令过长（>{_MAX_COMMAND_CHARS} 字符）")

    for token in _FORBIDDEN_TOKENS:
        if token in command:
            raise SandboxError(f"命令里包含被禁止的字符：{token!r}")

    for pattern, reason in _ARG_DENY_PATTERNS:
        if pattern.search(command):
            raise SandboxError(reason)

    try:
        parts = shlex.split(command)
    except ValueError as exc:
        raise SandboxError(f"命令无法解析：{exc}") from exc
    if not parts:
        raise SandboxError("命令为空")
    if len(parts) > _MAX_ARGS:
        raise SandboxError(f"参数过多（>{_MAX_ARGS} 个）")

    first = Path(parts[0]).name  # /usr/bin/python3 这种写法也要能拦住
    if first in HARD_DENIED_FIRST_WORDS:
        raise SandboxError(f"命令 {first!r} 属于永久禁止的类别（解释器/提权/写盘/网络）")

    allowlist = settings.shell_allowlist_list
    if first not in allowlist:
        raise SandboxError(
            f"命令 {first!r} 不在白名单内（允许：{', '.join(allowlist)}）"
        )

    if first == "git":
        _check_git_subcommand(parts)

    _check_arg_paths(parts, cwd=cwd)
    if first == "git":
        sub = next((part for part in parts[1:] if not part.startswith("-")), "")
        if sub != "config":
            # 仓库本地配置也可能执行 fsmonitor / external diff；命令行配置优先级最高。
            parts = [
                parts[0],
                "-c",
                "core.fsmonitor=false",
                "-c",
                f"core.hooksPath={os.devnull}",
                "-c",
                "core.pager=",
                "-c",
                "diff.external=",
                *parts[1:],
            ]
            if sub in {"diff", "diff-tree", "log", "show"}:
                parts.insert(parts.index(sub) + 1, "--no-ext-diff")
                parts.insert(parts.index(sub) + 2, "--no-textconv")
    return parts


def policy_text() -> str:
    """把当前沙箱策略压成一段人话（给 README / 排障用）。"""
    settings = get_settings()
    tool_roots = ", ".join(str(p) for p in settings.tool_allowed_root_list) or "（空：拒绝一切）"
    work_roots = ", ".join(str(p) for p in settings.allowed_root_list) or "（空：拒绝一切）"
    return (
        f"文件工具可读写区：{tool_roots}\n"
        f"命令工作目录：{work_roots}\n"
        f"允许命令：{', '.join(settings.shell_allowlist_list)}\n"
        "永久禁止：解释器（python/node/…）、提权（sudo/su）、写盘（rm/mv/cp/dd/…）、"
        "网络（curl/ssh/scp/…）、包管理器（brew/pip/npm/…）\n"
        "参数级禁止：find -delete/-exec、sed -i、--output、--in-place 等"
    )


def clamp_text(text: str, limit: int = 20000) -> str:
    """截断超长输出，防止一个 cat 大文件把内存/数据库打爆。"""
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n...（输出已截断，原长 {len(text)}）"
