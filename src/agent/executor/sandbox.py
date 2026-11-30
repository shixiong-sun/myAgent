"""沙箱：执行器侧的「最后一道门」。

即使云端被攻破、或者模型瞎规划，真正在 Mac 上动手前的检查都在这里：
    1. 路径必须在允许目录内（防 /etc/passwd、防 ~/../..）；
    2. shell.run 的命令首词必须在白名单里；
    3. 禁止 shell 元字符（; | & > < ` $()），防止「ls; rm -rf ~」这种拼接注入；
    4. 每条命令都有超时，防止卡死。

注意：这是「降低风险」，不是「绝对安全」。V1 用它挡住 99% 的误操作就够了。
"""

from __future__ import annotations

import shlex
from pathlib import Path

from agent.config.settings import get_settings


class SandboxError(PermissionError):
    """沙箱拒绝执行的异常。"""


# 会导致命令拼接/重定向的字符，一律拒绝
_FORBIDDEN_TOKENS = (";", "|", "&", ">", "<", "`", "$(", "&&", "||", "\n")


def resolve_path(raw_path: str, must_exist: bool = False) -> Path:
    """把用户/模型给的路径解析成绝对路径，并校验在允许目录内。

    Args:
        raw_path: 原始路径，支持 ~ 展开；空字符串默认用户主目录。
        must_exist: 是否要求路径必须存在（读文件时要求）。

    Raises:
        SandboxError: 越界或不存在。
    """
    settings = get_settings()
    if not raw_path.strip():
        candidate = Path.home()
    else:
        candidate = Path(raw_path).expanduser()

    try:
        resolved = candidate.resolve(strict=False)
    except OSError as exc:  # 例如路径里有非法字符
        raise SandboxError(f"路径非法：{raw_path}（{exc}）") from exc

    roots = settings.allowed_root_list
    if not any(resolved == root or root in resolved.parents for root in roots):
        raise SandboxError(
            f"路径越界：{resolved} 不在允许目录内（允许：{', '.join(str(r) for r in roots)}）"
        )
    if must_exist and not resolved.exists():
        raise SandboxError(f"路径不存在：{resolved}")
    return resolved


def check_command(command: str) -> list[str]:
    """校验并切分 shell 命令。

    Returns:
        切分好的参数列表（给 subprocess 用，永远不设 shell=True）。

    Raises:
        SandboxError: 命令为空、含禁用字符、或首词不在白名单。
    """
    settings = get_settings()
    command = command.strip()
    if not command:
        raise SandboxError("命令为空")
    if len(command) > 500:
        raise SandboxError("命令过长（>500 字符）")

    for token in _FORBIDDEN_TOKENS:
        if token in command:
            raise SandboxError(f"命令里包含被禁止的字符：{token!r}")

    try:
        parts = shlex.split(command)
    except ValueError as exc:
        raise SandboxError(f"命令无法解析：{exc}") from exc
    if not parts:
        raise SandboxError("命令为空")

    allowlist = settings.shell_allowlist_list
    if parts[0] not in allowlist:
        raise SandboxError(
            f"命令 {parts[0]!r} 不在白名单内（允许：{', '.join(allowlist)}）"
        )
    return parts


def clamp_text(text: str, limit: int = 20000) -> str:
    """截断超长输出，防止一个 cat 大文件把内存/数据库打爆。"""
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n...（输出已截断，原长 {len(text)}）"
