"""Agent 运行前的安全校验：工作目录。

为什么单独一个模块：
    CLI / Host / HTTP 三种适配器都要在真正动手前做同一件事 ——
    把 ``working_directory`` 限制在 ``settings.allowed_roots`` 内。
    规则必须与执行器沙箱完全一致（复用 executor/sandbox.resolve_under_roots），
    否则会出现「沙箱拦得住、Agent 适配器拦不住」的旁路。

约定：
    - 路径必须存在、必须是目录（``create_subprocess_exec(cwd=...)`` 否则直接崩）；
    - ``Path.resolve()`` 之后必须落在允许目录内（防 ../ 与符号链接逃逸）；
    - 空路径 = 允许目录的第一个，没有配置则退回仓库根目录；
    - 越界一律抛 ``UnsafeAgentRequest``（中文消息），由适配器转成 failed 结果。
"""

from __future__ import annotations

from pathlib import Path

from agent.config.settings import PROJECT_ROOT, Settings, get_settings
from agent.executor.sandbox import SandboxError, resolve_under_roots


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
    path: str | None, settings: Settings | None = None
) -> str:
    """校验并解析 Agent 的工作目录。

    Args:
        path: 请求里的工作目录；None / 空串表示「用默认目录」。
        settings: 配置快照（默认取全局单例，测试可注入）。

    Returns:
        解析后的绝对路径字符串。

    Raises:
        UnsafeAgentRequest: 路径越界、不存在或不是目录。
    """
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
