"""Claude Code 适配器：固定 ``claude -p <prompt> --output-format json --max-turns N``。

Claude Code 的 JSON 结果里包含 subtype / result / session_id / is_error / duration_ms /
total_cost_usd，调度中心靠这些字段判断成败并把关键信息写进 AgentRun.meta。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from agent.agents.adapters.cli import CliAdapter
from agent.agents.base import AgentRequest, AgentResult
from agent.schemas.enums import AgentRunStatus

DEFAULT_MAX_TURNS = 60


class ClaudeCodeAdapter(CliAdapter):
    """Claude Code CLI 适配器。"""

    def _health_executable(self) -> str:
        """固定探测 claude 可执行文件。"""
        return "claude"

    def _max_turns(self) -> int:
        """从 config 读取最大轮数（默认 60）。"""
        raw = self.record.config.get("max_turns", DEFAULT_MAX_TURNS)
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return DEFAULT_MAX_TURNS
        return value if value > 0 else DEFAULT_MAX_TURNS

    def _build_args(self, req: AgentRequest) -> tuple[list[str], bool]:
        """固定命令；prompt 直接作为 -p 参数，不走 stdin。"""
        return (
            [
                "claude",
                "-p",
                req.prompt,
                "--output-format",
                "json",
                "--max-turns",
                str(self._max_turns()),
            ],
            False,
        )

    async def run(
        self,
        req: AgentRequest,
        on_event: Callable[[str, str], None] | None = None,
    ) -> AgentResult:
        """先走通用 CLI 执行，再解析 stdout 里的 JSON 结果。"""
        base = await super().run(req, on_event)
        if base.status != AgentRunStatus.COMPLETED:
            return base
        return self._parse_output(base)

    def _parse_output(self, base: AgentResult) -> AgentResult:
        """解析 claude 的 JSON 输出；解析失败按失败处理，但保留原始输出。"""
        raw = base.output.strip()
        if not raw:
            return self._parse_failed(base, "claude 未输出 JSON 结果")

        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            return self._parse_failed(base, f"claude 输出不是合法 JSON：{exc}")
        if not isinstance(data, dict):
            return self._parse_failed(base, "claude 输出 JSON 顶层不是对象")

        subtype = str(data.get("subtype") or "")
        is_error = bool(data.get("is_error"))
        session_id = data.get("session_id")

        result_text = data.get("result")
        output = result_text if isinstance(result_text, str) else base.output

        meta: dict[str, Any] = dict(base.meta)
        meta["subtype"] = subtype
        meta["session_id"] = session_id
        meta["duration_ms"] = data.get("duration_ms")
        meta["cost"] = data.get("total_cost_usd")

        status = AgentRunStatus.COMPLETED
        error: str | None = None
        if is_error or subtype.startswith("error"):
            status = AgentRunStatus.FAILED
            error = subtype or "claude 报告执行失败"

        return AgentResult(
            status=status,
            output=output,
            error=error,
            exit_code=base.exit_code,
            external_run_id=str(session_id) if session_id else None,
            artifacts=base.artifacts,
            meta=meta,
        )

    @staticmethod
    def _parse_failed(base: AgentResult, error: str) -> AgentResult:
        """JSON 解析失败：保持失败状态，输出原样带回便于排障。"""
        return AgentResult(
            status=AgentRunStatus.FAILED,
            output=base.output,
            error=error,
            exit_code=base.exit_code,
            artifacts=base.artifacts,
            meta=dict(base.meta),
        )
