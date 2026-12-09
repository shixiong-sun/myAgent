"""Agent 运行前的安全校验：工作目录。

为什么单独一个模块：
    CLI / Host / HTTP 三种适配器都要在真正动手前做同一件事 ——
    把 ``working_directory`` 限制在 ``settings.allowed_roots`` 内。
    规则必须与执行器沙箱完全一致（复用 executor/sandbox.resolve_under_roots），
    否则会出现「沙箱拦得住、Agent 适配器拦不住」的旁路。

为什么校验要分三档（mode）：
    云端和 Mac 看到的文件系统**不是同一个**。云端部署在服务器上，用户想操作的
    ``/Users/xxx/Projects/FishMind`` 在云端根本不存在；如果云端还要求「路径必须存在
    且在云端家目录内」，任务还没发到 Mac 就被判成非法路径。所以：
      - declared：云端对「要发往别的机器」的路径只做形状校验（绝对路径、无 .. 逃逸）；
      - local / strict：真正动手的那台机器做存在性 + 白名单校验。

约定：
    - strict / local：路径必须存在、必须是目录、``Path.resolve()`` 后落在允许目录内；
    - declared：只拒明显非法的形状（相对路径、``..``、控制字符、超长），不碰磁盘；
    - 空路径 = 允许目录的第一个（strict/local）；declared 模式下拒绝空路径；
    - 越界一律抛 ``UnsafeAgentRequest``（中文消息），由适配器转成 failed 结果。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

from agent.config.settings import PROJECT_ROOT, Settings, get_settings
from agent.executor.sandbox import SandboxError, resolve_under_roots

# strict/local：本机执行前校验（存在 + 白名单）；declared：跨机器下发前只校验形状
ResolveMode = Literal["strict", "declared", "local"]

# declared 模式下路径长度上限：正常项目路径远小于这个值，
# 超长只可能是构造出来的攻击串或模型瞎写。
MAX_DECLARED_PATH_LENGTH = 1024

# 全角标点集合：出现在「路径」里一定是自然语言误判，不是文件名。
# 只挡全角标点，不挡中文 —— 中文目录名（/Users/x/项目）完全合法。
_FORBIDDEN_PATH_CHARS = frozenset("（）【】《》〈〉「」『』“”‘’…—～、，。；：！？")


class UnsafeAgentRequest(ValueError):
    """Agent 请求不满足安全约束（工作目录越界等）。"""


def _allowed_roots(settings: Settings) -> list[Path]:
    """取允许目录列表。

    测试里会传入只实现了部分字段的假 Settings；这种替身没有
    ``allowed_root_list`` 时退回真实配置，避免因为测试替身缺字段把功能判死。
    """
    try:
        return list(settings.allowed_root_list)
    except AttributeError:
        return list(get_settings().allowed_root_list)


def resolve_working_directory(
    path: str | None,
    settings: Settings | None = None,
    *,
    mode: ResolveMode = "strict",
) -> str:
    """校验并解析 Agent 的工作目录。

    Args:
        path: 请求里的工作目录；strict/local 下 None / 空串表示「用默认目录」。
        settings: 配置快照（默认取全局单例，测试可注入）。
        mode: 校验强度，见模块文档。默认 strict = 老行为（本机执行）。

    Returns:
        解析后的绝对路径字符串。

    Raises:
        UnsafeAgentRequest: 路径形状非法、越界、不存在或不是目录（按 mode 决定查哪些）。
    """
    if mode == "declared":
        return _resolve_declared(path)

    effective = settings or get_settings()
    roots = _allowed_roots(effective)
    if not roots:
        # 极端情况下 ALLOWED_ROOTS 被配成空列表：退回仓库根目录作为唯一允许根，
        # 否则空路径的默认值会立刻被判成「越界」。
        roots = [Path(PROJECT_ROOT)]

    raw = (path or "").strip()
    candidate = raw if raw else str(roots[0])

    try:
        # 复用执行器沙箱的规则：resolve + 根目录包含校验 + 必须存在
        resolved = resolve_under_roots(candidate, roots, must_exist=True)
    except SandboxError as exc:
        raise UnsafeAgentRequest(f"工作目录不安全：{exc}") from exc

    if not resolved.is_dir():
        raise UnsafeAgentRequest(f"工作目录不是目录：{resolved}")
    return str(resolved)


def _resolve_declared(path: str | None) -> str:
    """只做形状校验的解析（云端把路径下发到另一台机器时用）。

    刻意**不**调用 ``Path.resolve()``：那会把符号链接展开成执行机的真实路径，
    还会把 ``~`` 展开成本机（服务器）的家目录，两者都会把用户的意图改坏。
    """
    raw = (path or "").strip()
    if not raw:
        raise UnsafeAgentRequest("工作目录不能为空")

    if len(raw) > MAX_DECLARED_PATH_LENGTH:
        raise UnsafeAgentRequest(
            f"工作目录过长（{len(raw)} 字符，上限 {MAX_DECLARED_PATH_LENGTH}）"
        )
    if any(char in raw for char in ("\x00", "\n", "\r")):
        raise UnsafeAgentRequest("工作目录包含非法控制字符")

    # 全角标点不是合法路径字符。中文目录名要支持（/Users/x/项目 是合法的），
    # 但全角括号/引号/顿号一定来自自然语言，不是路径。
    # 真实 case：用户说「检查当前工作区目录里都有哪些文件」，模型把「/目录）」
    # 当成了工作目录并下发，执行端 cd 到 /目录） 必然失败。
    forbidden = _FORBIDDEN_PATH_CHARS.intersection(raw)
    if forbidden:
        raise UnsafeAgentRequest(
            f"工作目录含全角标点（{'、'.join(sorted(forbidden))}）：{raw}"
        )

    # ~ 只允许作为开头，且保留原样：真正展开要在执行它的那台机器上做
    home_relative = raw == "~" or raw.startswith("~/")
    if not home_relative and not os.path.isabs(raw):
        raise UnsafeAgentRequest(f"工作目录必须是绝对路径（或以 ~ 开头）：{raw}")

    normalized = os.path.normpath(raw)
    # 先查原串再查规范化结果：normpath 会把 /a/../b 收成 /b，
    # 只查规范化后的 parts 等于放过一次目录穿越。
    if ".." in Path(raw).parts or ".." in Path(normalized).parts:
        raise UnsafeAgentRequest(f"工作目录不允许包含 .. 逃逸：{raw}")
    if normalized.startswith("//"):
        # 同一串斜杠在不同系统上语义不同（UNC / 网络路径），一律拒
        raise UnsafeAgentRequest(f"工作目录不能是网络路径：{raw}")

    # 单段 + 整段不含 ASCII 字母数字 = 自然语言片段，不是路径。
    # 真实 case：用户说「检查当前工作区目录里都有哪些文件」，模型两次分别给出
    # 「/目录）」和「/目录」—— 前一版只挡全角括号，模型立刻换个不带括号的写法。
    # 判据得落在形状上：真实机器上「根目录下唯一一个纯中文目录」几乎不存在，
    # 而中文目录名本身合法（/Users/x/项目 是多段，不受影响）。
    segments = [seg for seg in normalized.split("/") if seg not in ("", ".", "~")]
    if len(segments) == 1 and not any(
        ch.isascii() and ch.isalnum() for ch in segments[0]
    ):
        raise UnsafeAgentRequest(f"工作目录疑似自然语言片段（单段纯中文）：{raw}")
    return normalized
