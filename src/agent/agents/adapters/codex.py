"""Codex 适配器：固定 ``codex exec <prompt>``，输出是纯文本。

Codex 没有结构化结果，取「最后一个非空段落」作为结论摘要，放在
``meta["conclusion"]`` / ``meta["result"]``；``AgentResult.output`` 始终保留
**完整 stdout**（A2：旧实现把全文替换成末段，多段回答会静默丢前半部分）。
exit_code 原样放进 AgentResult 与 meta，方便调度器判断传输层是否成功。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from agent.agents.adapters.cli import PROMPT_PLACEHOLDER, CliAdapter
from agent.agents.base import AgentRequest, AgentResult
from agent.schemas.enums import AgentRunStatus

# 可写子任务的默认参数：Codex 的沙箱模式（允许改工作区文件）。
# codex-cli 0.172.0 删了 `--full-auto`（`exec --help` 里只剩 `-s, --sandbox`），
# 旧默认值会让每条可写子任务 exit 2（unexpected argument '--full-auto'）。
# 只写沙箱模式、不放开网络：要联网请按机器在 config.writes_args 里加
# `-c sandbox_workspace_write.network_access=true`，别把开网变成全局默认。
DEFAULT_WRITES_ARGS = ["-s", "workspace-write"]


class CodexAdapter(CliAdapter):
    """Codex CLI 适配器。"""

    def _health_executable(self) -> str:
        """固定探测 codex 可执行文件。"""
        return "codex"

    def _builtin_template(self) -> list[str]:
        """没配 ``config.command`` 时的内置默认命令（B16 之前是写死的）。"""
        return ["codex", "exec", PROMPT_PLACEHOLDER]

    def _permission_args(self, req: AgentRequest) -> list[str]:
        """按权限追加 codex 的参数。

        ``allow_writes`` 走 config.writes_args（默认 ``-s workspace-write``）；
        ``allow_bash`` 走 config.bash_args（默认与 writes_args 相同）。
        两路参数完全相同时只追加一次，避免 ``-s workspace-write -s workspace-write``。
        """
        allow_writes = bool(req.context.get("allow_writes"))
        allow_bash = bool(req.context.get("allow_bash"))
        if not (allow_writes or allow_bash):
            return []
        writes_args = self._writes_args(DEFAULT_WRITES_ARGS)
        blocks: list[list[str]] = []
        if allow_writes:
            blocks.append(writes_args)
        if allow_bash:
            blocks.append(self._bash_args(writes_args))
        out: list[str] = []
        appended: list[list[str]] = []
        for block in blocks:
            if block and block not in appended:
                appended.append(block)
                out.extend(block)
        return out

    async def run(
        self,
        req: AgentRequest,
        on_event: Callable[[str, str], None] | None = None,
    ) -> AgentResult:
        """先走通用 CLI 执行，再补一段结构化摘要（全文仍原样保留）。"""
        base = await super().run(req, on_event)
        if base.status != AgentRunStatus.COMPLETED:
            return base

        conclusion = _last_paragraph(base.output)
        meta: dict[str, Any] = dict(base.meta)
        # result 保留历史键名（下游只读末段摘要的代码不受影响）；
        # conclusion 语义更明确，两者都指向末段。全文不进 meta，避免重复落库。
        meta["result"] = conclusion
        meta["conclusion"] = conclusion
        meta["exit_code"] = base.exit_code
        meta["output_truncated"] = bool(base.meta.get("output_truncated"))
        return AgentResult(
            status=AgentRunStatus.COMPLETED,
            output=base.output,
            error=base.error,
            exit_code=base.exit_code,
            external_run_id=base.external_run_id,
            artifacts=base.artifacts,
            meta=meta,
        )


def _last_paragraph(text: str) -> str:
    """取最后一个非空段落（按空行分段）。"""
    blocks = [block.strip() for block in text.split("\n\n") if block.strip()]
    return blocks[-1] if blocks else ""
