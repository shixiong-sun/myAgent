"""Hermes 适配器：走通用 CLI，命令完全取自 config。

Hermes 的安装方式因机器而异，所以没有固定的 claude/codex 式命令；
config 没配 command 时 health() 返回 offline + 原因，绝不抛异常把注册表带崩。
"""

from __future__ import annotations

from typing import Any

from agent.agents.adapters.cli import CliAdapter
from agent.schemas.enums import AgentStatus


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
