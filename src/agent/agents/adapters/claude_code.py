"""Claude Code 适配器：固定 ``claude -p <prompt> --output-format json --max-turns N``。

Claude Code 的 JSON 结果里包含 subtype / result / session_id / is_error / duration_ms /
total_cost_usd，调度中心靠这些字段判断成败并把关键信息写进 AgentRun.meta。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from typing import Any

from agent.agents.adapters.cli import PROMPT_PLACEHOLDER, CliAdapter
from agent.agents.base import AgentRequest, AgentResult
from agent.schemas.enums import AgentRunStatus

DEFAULT_MAX_TURNS = 60
# 命令权限的默认参数；config.bash_args 可覆盖，配成空列表即关闭命令权限。
DEFAULT_BASH_ARGS = ["--allowedTools", "Bash"]


def _build_argv(ctx: Mapping[str, Any]) -> list[str]:
    """纯函数：按上下文拼出 claude 命令参数，便于单测。

    ctx 约定键：``prompt``(str)、``max_turns``(int)、``allow_writes``(bool)、
    ``allow_bash``(bool)、``bash_args``(list[str]，可选)。
    ``allow_writes=True`` 追加 ``--permission-mode acceptEdits``（改文件）；
    ``allow_bash=True`` 追加 ``bash_args``（默认 ``--allowedTools Bash``，跑命令）。
    两者相互独立，可以同时生效；都不给时不加任何权限参数，保持非交互默认拒写/拒命令。
    """
    prompt = str(ctx.get("prompt") or "")
    raw_turns = ctx.get("max_turns", DEFAULT_MAX_TURNS)
    try:
        max_turns = int(raw_turns)
    except (TypeError, ValueError):
        max_turns = DEFAULT_MAX_TURNS
    if max_turns <= 0:
        max_turns = DEFAULT_MAX_TURNS
    raw_bash = ctx.get("bash_args")
    bash_args = (
        [str(part) for part in raw_bash if str(part)]
        if isinstance(raw_bash, list)
        else list(DEFAULT_BASH_ARGS)
    )

    argv = [
        "claude",
        "-p",
        prompt,
        "--output-format",
        "json",
        "--max-turns",
        str(max_turns),
    ]
    if bool(ctx.get("allow_writes")):
        argv.extend(["--permission-mode", "acceptEdits"])
    if bool(ctx.get("allow_bash")):
        argv.extend(bash_args)
    return argv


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

    def _builtin_template(self) -> list[str]:
        """没配 ``config.command`` 时的内置默认命令（B16 之前是写死的）。"""
        return ["claude", "-p", PROMPT_PLACEHOLDER, "--output-format", "json"]

    def _permission_args(self, req: AgentRequest) -> list[str]:
        """``--max-turns`` 恒定追加；写文件 / 跑命令权限按 context 追加。

        max_turns 放这里而不是塞进模板：用户换成自定义 command 时不该丢掉轮数上限。
        """
        out: list[str] = ["--max-turns", str(self._max_turns())]
        if bool(req.context.get("allow_writes")):
            out.extend(["--permission-mode", "acceptEdits"])
        if bool(req.context.get("allow_bash")):
            out.extend(self._bash_args(DEFAULT_BASH_ARGS))
        return out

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
