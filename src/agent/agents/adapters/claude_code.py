"""Claude Code 适配器：固定 ``claude -p <prompt> --output-format json --max-turns N``。

Claude Code 的 JSON 结果里包含 subtype / result / session_id / is_error / duration_ms /
total_cost_usd，调度中心靠这些字段判断成败并把关键信息写进 AgentRun.meta。
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping
from typing import Any

from agent.agents.adapters.cli import PROMPT_PLACEHOLDER, CliAdapter
from agent.agents.base import AgentRequest, AgentResult
from agent.config.settings import get_settings
from agent.core.logging import get_logger
from agent.schemas.enums import AgentRunStatus

logger = get_logger(__name__)

DEFAULT_MAX_TURNS = 60
# 命令权限的默认参数；config.bash_args 可覆盖，配成空列表即关闭命令权限。
DEFAULT_BASH_ARGS = ["--allowedTools", "Bash"]
# stderr 里出现这些字样说明模型回退了（B3）：claude 遇到 unrecognized_model 时
# 会静默改用默认模型，任务看着成功但跑的不是指定模型，必须显式报错。
MODEL_FALLBACK_MARKERS = ("unrecognized_model", "model not found", "unknown model")


def _build_argv(ctx: Mapping[str, Any]) -> list[str]:
    """纯函数：按上下文拼出 claude 命令参数，便于单测。

    ctx 约定键：``prompt``(str)、``max_turns``(int)、``allow_writes``(bool)、
    ``allow_bash``(bool)、``bash_args``(list[str]，可选)、``model``(str，可选)。
    ``allow_writes=True`` 追加 ``--permission-mode acceptEdits``（改文件）；
    ``allow_bash=True`` 追加 ``bash_args``（默认 ``--allowedTools Bash``，跑命令）；
    ``model`` 非空时追加 ``--model <model>``，显式锁定运行时模型（B3）。
    三者相互独立，可以同时生效；都不给时不加任何权限参数，保持非交互默认拒写/拒命令。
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
    model = str(ctx.get("model") or "").strip()
    if model:
        argv.extend(["--model", model])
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

    def _model(self) -> str:
        """运行时模型：优先 Agent 级 config.model，其次全局 settings.claude_model。

        显式配置是 B3 的核心 —— 不给模型时 claude 会读本机 ~/.claude 的全局配置，
        实测出现 `unrecognized_model` 后静默回落到默认模型，任务看着成功却跑错模型。
        """
        raw = self.record.config.get("model", "")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
        return str(get_settings().claude_model or "").strip()

    def _config_dir(self) -> str:
        """返回要隔离的 CLAUDE_CONFIG_DIR（Agent 级优先，其次全局）。"""
        raw = self.record.config.get("config_dir", "")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
        return str(get_settings().claude_config_dir or "").strip()

    def _process_env(self, req: AgentRequest) -> dict[str, str]:
        """B3：注入 CLAUDE_CONFIG_DIR 隔离本机全局 ~/.claude 配置。"""
        config_dir = self._config_dir()
        return {"CLAUDE_CONFIG_DIR": os.path.expanduser(config_dir)} if config_dir else {}

    def _permission_args(self, req: AgentRequest) -> list[str]:
        """``--max-turns`` 恒定追加；模型 / 写文件 / 跑命令权限按 context 追加。

        max_turns 放这里而不是塞进模板：用户换成自定义 command 时不该丢掉轮数上限。
        """
        out: list[str] = ["--max-turns", str(self._max_turns())]
        model = self._model()
        if model:
            out.extend(["--model", model])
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
        """先走通用 CLI 执行，再解析 stdout 里的 JSON 结果。

        B3：即使退出码为 0，也要检查 stderr 是否出现「模型未识别 / 静默回落」，
        出现即判失败 —— 任务成功但跑错模型，比直接失败更有害。
        """
        base = await super().run(req, on_event)
        model = self._model()
        config_dir = self._config_dir()

        # stderr 里的模型回落信号优先于解析：回落了就别再报告「成功」。
        stderr = str(base.meta.get("stderr") or "")
        fallback = next((m for m in MODEL_FALLBACK_MARKERS if m.lower() in stderr.lower()), "")
        if fallback and base.status == AgentRunStatus.COMPLETED:
            logger.warning("claude 模型被静默回落（%s），判失败：run=%s", fallback, req.run_id)
            meta = dict(base.meta)
            meta["model"] = model
            meta["model_fallback_detected"] = fallback
            meta["config_dir"] = config_dir
            return AgentResult(
                status=AgentRunStatus.FAILED,
                output=base.output,
                error=f"claude 未使用指定模型（stderr 命中：{fallback}）；拒绝静默回落",
                exit_code=base.exit_code,
                artifacts=base.artifacts,
                meta=meta,
            )

        if base.status != AgentRunStatus.COMPLETED:
            return base
        result = self._parse_output(base)
        self._attach_model_meta(result, model, config_dir)
        return result

    def _attach_model_meta(self, result: AgentResult, model: str, config_dir: str) -> None:
        """把实际模型参数与隔离目录写进 meta，供审计（B3）。"""
        result.meta["model"] = model
        result.meta["config_dir"] = config_dir
        result.meta["model_is_explicit"] = bool(model)
        if not model:
            result.meta["model_warning"] = (
                "未指定运行时模型，claude 可能继承本机 ~/.claude 全局配置；"
                "请配置 settings.claude_model 或 Agent config.model"
            )
            logger.warning("claude 运行未显式指定模型，存在全局配置污染风险")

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
