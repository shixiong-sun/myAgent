"""Hermes 适配器：走通用 CLI，命令完全取自 config。

Hermes 的安装方式因机器而异，所以没有固定的 claude/codex 式命令；
config 没配 command 时 health() 返回 offline + 原因，绝不抛异常把注册表带崩。
"""

from __future__ import annotations

from typing import Any

from agent.agents.adapters.cli import CliAdapter
from agent.agents.base import AgentRequest
from agent.schemas.enums import AgentStatus

# Hermes 的权限开关没有通用默认值：不配置就等于「放开也不追加参数」，保持现有行为
DEFAULT_WRITES_ARGS: list[str] = []
DEFAULT_BASH_ARGS: list[str] = []


class HermesAdapter(CliAdapter):
    """Hermes CLI 适配器（通用 CLI 的薄封装）。"""

    async def health(self) -> dict[str, Any]:
        """没配命令直接报 offline，配了才去探测可执行文件。"""
        if not self._command_template():
            return {
                "ok": False,
                "status": AgentStatus.OFFLINE.value,
                "detail": "Hermes 未配置 config.command，无法启动",
            }
        return await super().health()

    def _permission_args(self, req: AgentRequest) -> list[str]:
        """按权限追加 config 里的 writes_args / bash_args（默认都为空）。

        两个参数默认空：不配置就不改变 Hermes 自身的权限行为；
        需要授予命令权限时显式配 ``bash_args``（例如 ``["--allow-bash"]``）。
        由基类统一插在 ``{prompt}`` **之前** —— 拼在 prompt 后面时，
        部分 CLI 会把它当成 prompt 正文的一部分。
        """
        out: list[str] = []
        if bool(req.context.get("allow_writes")):
            out.extend(self._writes_args(DEFAULT_WRITES_ARGS))
        if bool(req.context.get("allow_bash")):
            out.extend(self._bash_args(DEFAULT_BASH_ARGS))
        return out
