"""通用 CLI Agent 适配器：把任意命令行 Agent 跑成一次 AgentResult。

安全与可靠性约定（ARCHITECTURE §5 / §10）：
    - 一律 ``asyncio.create_subprocess_exec``，绝不拼 shell 字符串；
    - 启动前用 ``shutil.which()`` 解析可执行文件，且必须在白名单内；
    - 超时先 SIGTERM，5 秒后 SIGKILL，返回 status=timeout；
    - stdout/stderr 各起一个 task 收集，防止管道写满把子进程卡死；
    - 输出截断到 MAX_OUTPUT_CHARS，异常一律转 AgentResult，不抛给上层。
"""

from __future__ import annotations

import asyncio
import os
import shutil
import signal
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from agent.agents.base import AgentAdapter, AgentRequest, AgentResult
from agent.agents.registry import AgentRecord
from agent.agents.safety import UnsafeAgentRequest, resolve_working_directory
from agent.config.settings import get_settings
from agent.core.logging import get_logger
from agent.executor.process_registry import ProcessRegistry
from agent.schemas.enums import AgentRunStatus, AgentStatus

logger = get_logger(__name__)

# 子进程只继承运行 CLI 所需的基础环境；不要把服务端密钥带入 Agent。
_BASE_PROCESS_ENV_KEYS = frozenset(
    {
        "PATH", "HOME", "USER", "LOGNAME", "SHELL",
        "LANG", "LC_ALL", "LC_CTYPE", "LC_MESSAGES",
        "TMPDIR", "TMP", "TEMP", "TERM",
        "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME",
        "SSL_CERT_FILE", "SSL_CERT_DIR",
        "SYSTEMROOT", "WINDIR", "USERPROFILE", "PATHEXT", "COMSPEC",
    }
)


def _build_child_env(extra_env: dict[str, str] | None = None) -> dict[str, str]:
    """为 Hermes Gateway 控制脚本构造最小化环境。"""
    child_env = {
        key: value
        for key, value in os.environ.items()
        if key in _BASE_PROCESS_ENV_KEYS or key.startswith("LC_")
    }
    if extra_env:
        child_env.update(extra_env)
    return child_env

# 单次运行保留的输出上限（字符）。超出部分丢弃，避免大输出撑爆内存/数据库。
MAX_OUTPUT_CHARS = 200_000
# stderr 写进 agent_runs.meta 的上限（字符）：模型的思考/日志可达数万字节，
# 全量落库既撑爆数据库也对排障无益。只保留尾部 —— 错误与退出原因通常在末尾。
# 完整 stderr 仍随执行日志（on_event("log")）实时推送，这里只约束结构化落库。
MAX_STDERR_META_CHARS = 8_192
# SIGTERM 之后的宽限期
TERMINATE_GRACE_SECONDS = 5.0
# 每累计多少行 stdout 报一次进度
DEFAULT_PROGRESS_EVERY_LINES = 20
PROMPT_PLACEHOLDER = "{prompt}"
# 审计用 meta 里 prompt 的最大保留长度：完整指令可能有几十 KB，不能原样落库
META_PROMPT_LIMIT = 200


class _OutputCollector:
    """按上限收集流输出，同时记录完整长度用于截断提示。"""

    def __init__(self, limit: int = MAX_OUTPUT_CHARS) -> None:
        self._limit = limit
        self._parts: list[str] = []
        self._kept = 0
        self.total = 0

    def add(self, text: str) -> None:
        """追加一段输出（超出上限的部分只计数不保存）。"""
        self.total += len(text)
        if self._kept >= self._limit:
            return
        remaining = self._limit - self._kept
        chunk = text[:remaining]
        self._parts.append(chunk)
        self._kept += len(chunk)

    @property
    def truncated(self) -> bool:
        """是否有内容被丢弃。"""
        return self.total > self._kept

    @property
    def kept(self) -> int:
        """实际保留的字符数（审计用）。"""
        return self._kept

    def text(self) -> str:
        """返回最终文本；发生截断时在末尾追加中文提示。"""
        content = "".join(self._parts)
        if not self.truncated:
            return content
        return (
            f"{content}\n...（输出已截断，原长 {self.total} 字符，"
            f"已保留前 {self._kept} 字符）"
        )


class CliAdapter(AgentAdapter):
    """基于命令模板的通用 CLI 适配器。

    config.command 是字符串列表；任一项里的 ``{prompt}`` 会被替换成完整指令。
    如果没有任何占位符，则把指令从 stdin 喂给子进程。
    """

    def __init__(self, record: AgentRecord) -> None:
        """保存 Agent 注册快照，初始化运行中进程表。"""
        self.record = record
        self._active: dict[str, asyncio.subprocess.Process] = {}
        self._cancelled: set[str] = set()
        self._process_groups: dict[str, int] = {}
        # run 已进入启动流程但 subprocess 尚未登记的窗口；取消期间不能回报 stopped=True。
        self._starting: set[str] = set()
        settings = get_settings()
        # 正式 Settings 始终提供稳定的 idempotency_db_path，用于跨进程重启恢复。
        # 部分旧测试/第三方注入的轻量 settings stub 没有该派生属性；
        # 仅在这种非正式配置下退回进程专属临时库，避免 Adapter 构造阶段崩溃。
        registry_path = getattr(settings, "idempotency_db_path", None)
        if registry_path is None:
            registry_path = (
                Path(tempfile.gettempdir())
                / f"myagent-process-registry-{os.getpid()}.sqlite3"
            )
        self._process_registry = ProcessRegistry(Path(registry_path))

    def reserve(self, run_id: str) -> None:
        """在 HostRunner 首次 await 前登记启动意图，关闭取消竞态窗口。"""
        self._starting.add(run_id)

    def release_reservation(self, run_id: str) -> None:
        """释放 HostRunner 预登记；run() 自身也会在 finally 中清理。"""
        self._starting.discard(run_id)

    # ---------------------------------------------------------------- 健康
    async def health(self) -> dict[str, Any]:
        """检查命令配置、可执行文件是否存在、是否在白名单内。

        结论只有两种：online 或 error。cli 型不存在「offline」——
        命令不存在是配置/环境错误，说成 offline 会让人以为「机器暂时连不上」。
        """
        executable = self._health_executable()
        if not executable:
            return {
                "ok": False,
                "status": AgentStatus.ERROR.value,
                "detail": "缺少 config.command（CLI 命令模板）",
            }
        resolved, error = self._resolve_executable(executable)
        if error is not None or resolved is None:
            return {
                "ok": False,
                "status": AgentStatus.ERROR.value,
                "detail": error or "可执行文件不可用",
            }
        return {
            "ok": True,
            "status": AgentStatus.ONLINE.value,
            "detail": f"可执行文件可用：{resolved}",
        }

    def _health_executable(self) -> str:
        """健康检查要探测的可执行文件（子类可覆盖成固定命令）。"""
        template = self._command_template()
        return template[0] if template else ""

    # ---------------------------------------------------------------- 运行
    async def run(
        self,
        req: AgentRequest,
        on_event: Callable[[str, str], None] | None = None,
    ) -> AgentResult:
        """启动子进程并等待结果；任何异常都转成失败结果。

        第一步永远是工作目录安全校验：cwd 越界时连子进程都不拉起。
        """
        try:
            req.working_directory = resolve_working_directory(
                req.working_directory, get_settings(), mode="local"
            )
        except UnsafeAgentRequest as exc:
            logger.warning("拒绝 Agent 运行（工作目录不安全）：%s", exc)
            return self._failed(str(exc))

        if req.run_id in self._cancelled:
            self._cancelled.discard(req.run_id)
            return AgentResult(
                status=AgentRunStatus.CANCELLED, output="", error="运行已取消"
            )

        try:
            args, use_stdin = self._build_args(req)
            if not args:
                return self._failed("未配置 config.command（CLI 命令模板）")

            executable, error = self._resolve_executable(args[0])
            if error is not None or executable is None:
                return self._failed(error or "可执行文件不可用")
            args[0] = executable
            return await self._execute(req, args, use_stdin, on_event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 适配器绝不允许抛异常给调度器
            logger.exception("启动 Agent 失败：%s（run=%s）", self.record.id, req.run_id)
            return self._failed(f"启动 Agent 失败：{exc}")

    def _build_args(self, req: AgentRequest) -> tuple[list[str], bool]:
        """构造命令参数，返回 (参数列表, 是否走 stdin 传指令)。

        优先级（B16 起统一，三个专用适配器共用这一套）：
            1. ``config.command`` 配了 → 完全按它来（用户写的 flag 一定生效）；
            2. 没配 → 用子类的 ``_builtin_template()``（内置默认）。
        权限参数（写文件 / 跑命令）**不进模板**，而是由 ``_permission_args()``
        按 context 现算并插在 ``{prompt}`` 之前 —— 模板里写死 ``--full-auto``
        会让能力降级后的 Agent 仍然拿着全权，那是最危险的一种「配置生效」。
        """
        template = self._command_template() or self._builtin_template()
        if not template:
            return [], False
        argv = [part.replace(PROMPT_PLACEHOLDER, req.prompt) for part in template]
        if not any(PROMPT_PLACEHOLDER in part for part in template):
            return list(template), True
        # 权限参数追加在末尾：claude 的 `-p <prompt>` 要求 prompt 紧跟 -p，
        # 往中间插 `--max-turns` 会把 prompt 顶开（测试里的假 claude 立刻暴露）。
        argv.extend(self._permission_args(req))
        return argv, False

    def _permission_args(self, req: AgentRequest) -> list[str]:
        """按 allow_writes / allow_bash 算出的额外 CLI 参数（子类按各自 CLI 覆盖）。"""
        return []

    def _process_env(self, req: AgentRequest) -> dict[str, str]:
        """注入子进程环境变量（子类隔离全局配置时用；默认不改环境）。"""
        return {}

    def _builtin_template(self) -> list[str]:
        """``config.command`` 没配时的内置默认模板（子类覆盖）。"""
        return []

    def _command_template(self) -> list[str]:
        """从 config.command 读出命令模板；格式不对时返回空列表。"""
        raw = self.record.config.get("command")
        if not isinstance(raw, list):
            return []
        return [str(part) for part in raw if str(part)]

    def _progress_every_lines(self) -> int:
        """每累计多少行 stdout 报一次进度；非法值退回默认。"""
        raw = self.record.config.get("progress_every_lines", DEFAULT_PROGRESS_EVERY_LINES)
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return DEFAULT_PROGRESS_EVERY_LINES
        return value if value > 0 else 0

    def _args_from_config(self, key: str, default: list[str]) -> list[str]:
        """从 config 读一组命令行参数；没配或格式不对时用 default。

        配成空列表表示「即使放开权限也不追加参数」—— 这是按 Agent 收紧权限的开关。
        """
        raw = self.record.config.get(key)
        if raw is None or not isinstance(raw, list):
            return list(default)
        return [str(part) for part in raw if str(part)]

    def _writes_args(self, default: list[str]) -> list[str]:
        """可写子任务追加的本家 CLI 参数（config.writes_args）。"""
        return self._args_from_config("writes_args", default)

    def _bash_args(self, default: list[str]) -> list[str]:
        """可执行命令子任务追加的本家 CLI 参数（config.bash_args）。"""
        return self._args_from_config("bash_args", default)

    def _resolve_executable(self, name: str) -> tuple[str | None, str | None]:
        """解析并校验可执行文件，返回 (绝对路径, 错误说明)。

        四道门（缺一不可）：
            1. 能解析到绝对路径；
            2. 是普通文件（不是目录 / 设备文件）；
            3. 当前用户有执行权限；
            4. basename 在 ``AGENT_ALLOWED_BINARIES`` 白名单里。
        """
        if not name:
            return None, "未配置 config.command（CLI 命令模板）"

        resolved = shutil.which(name)
        if resolved is None:
            # 区分「路径写错」和「文件没执行权限」，否则排障只能靠猜
            candidate = Path(name).expanduser()
            looks_like_path = candidate.is_absolute() or "/" in name or "\\" in name
            if looks_like_path:
                if not candidate.exists():
                    return None, f"可执行文件不存在：{candidate}"
                if not candidate.is_file():
                    return None, f"可执行文件不是普通文件：{candidate}"
                return None, f"可执行文件不可执行：{candidate}（缺少执行权限）"
            return None, f"找不到可执行文件：{name}"

        resolved_path = Path(resolved)
        if not resolved_path.is_absolute():
            # shutil.which 对「带斜杠的相对路径」会原样返回，这里统一成绝对路径
            resolved_path = resolved_path.resolve()
        resolved_text = str(resolved_path)
        if not resolved_path.is_file():
            return None, f"可执行文件不是普通文件：{resolved_text}"
        if not os.access(resolved_text, os.X_OK):
            return None, f"可执行文件不可执行：{resolved_text}（缺少执行权限）"

        allowed = get_settings().agent_allowed_binaries_list
        # 白名单按「命令名」匹配：符号链接 claude → 真实文件也仍叫 claude
        basename = Path(resolved).name
        if basename not in allowed:
            return None, (
                f"可执行文件不在白名单：{basename}"
                f"（允许：{', '.join(allowed) or '无'}）"
            )
        return resolved_text, None

    async def _execute(
        self,
        req: AgentRequest,
        args: list[str],
        use_stdin: bool,
        on_event: Callable[[str, str], None] | None,
    ) -> AgentResult:
        """真正拉起子进程、收集输出、处理超时与取消。"""
        logger.info("启动 Agent %s：run=%s，可执行文件=%s", self.record.id, req.run_id, args[0])
        child_env: dict[str, str] = {}
        extra_env = self._process_env(req)
        if extra_env:
            child_env.update(os.environ)
            child_env.update(extra_env)
        self._starting.add(req.run_id)
        try:
            process = await asyncio.create_subprocess_exec(
                *args,
                stdin=asyncio.subprocess.PIPE if use_stdin else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=req.working_directory or None,
                env=child_env or None,
                # 每个 Agent 独立进程组；Agent CLI 拉起的子进程也必须属于同一生命周期。
                start_new_session=(os.name == "posix"),
            )
            # 必须先登记进程和进程组，再释放 starting 标记，避免 cancel 看见空窗期。
            self._active[req.run_id] = process
            if os.name == "posix":
                self._process_groups[req.run_id] = process.pid
                try:
                    self._process_registry.register(req.run_id, process.pid, process.pid)
                except Exception as exc:  # noqa: BLE001 - 不允许运行未持久化登记的 Agent
                    logger.exception("Agent 进程身份无法持久化，拒绝继续执行：run=%s", req.run_id)
                    stopped = await asyncio.shield(self._terminate(process))
                    if stopped:
                        self._active.pop(req.run_id, None)
                        self._process_groups.pop(req.run_id, None)
                    return AgentResult(
                        status=AgentRunStatus.FAILED,
                        output="",
                        error=f"无法安全登记 Agent 进程，已拒绝执行：{type(exc).__name__}",
                        exit_code=process.returncode,
                        meta={"process_tree_stopped": stopped},
                    )
        finally:
            self._starting.discard(req.run_id)
        # cancel 可能恰好发生在 create_subprocess_exec 期间；进程一登记就补做终止。
        if req.run_id in self._cancelled:
            await self._terminate(process)

        stdout = _OutputCollector()
        stderr = _OutputCollector()
        progress_every = self._progress_every_lines()
        stdout_task = asyncio.create_task(
            self._read_stream(process.stdout, stdout, on_event, "progress", progress_every, run_id=req.run_id)
        )
        stderr_task = asyncio.create_task(
            self._read_stream(process.stderr, stderr, on_event, "log", 0, run_id=req.run_id)
        )

        timed_out = False
        process_tree_stopped = False
        try:
            if use_stdin and process.stdin is not None:
                await self._write_prompt(process.stdin, req.prompt)
            try:
                await asyncio.wait_for(
                    process.wait(), timeout=max(1, req.timeout_seconds)
                )
            except asyncio.TimeoutError:
                timed_out = True
                logger.warning(
                    "Agent 运行超时，开始终止进程组：run=%s（%s 秒）",
                    req.run_id,
                    req.timeout_seconds,
                )
        finally:
            # 不只检查 CLI 主进程：它可能已经退出，但后台子进程仍在修改工作区。
            # 先清理整个独立进程组，再等 stdout/stderr EOF，避免遗留进程或管道挂住。
            process_tree_stopped = await asyncio.shield(self._terminate(process))
            try:
                await asyncio.wait_for(
                    asyncio.gather(stdout_task, stderr_task, return_exceptions=True),
                    timeout=5.0,
                )
            except asyncio.TimeoutError:
                # 进程组无法停止时，不能让仍未关闭的 pipe 永久卡住 HostRunner。
                stdout_task.cancel()
                stderr_task.cancel()
                await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
                logger.error("Agent 输出流未能关闭，已停止等待：run=%s", req.run_id)
            if process_tree_stopped:
                self._active.pop(req.run_id, None)
                self._process_groups.pop(req.run_id, None)
                self._process_registry.mark_stopped(req.run_id)

        exit_code = process.returncode
        cancelled = req.run_id in self._cancelled
        self._cancelled.discard(req.run_id)

        # 审计四件套：实际跑的是哪个可执行文件、是否可写、是否可执行命令、最终 argv
        allow_writes = bool(req.context.get("allow_writes"))
        allow_bash = bool(req.context.get("allow_bash"))
        meta: dict[str, Any] = {
            "binary": args[0],
            "allow_writes": allow_writes,
            "allow_bash": allow_bash,
            "argv": audit_argv(args, req.prompt),
            "process_tree_stopped": process_tree_stopped,
        }
        # stdout：完整保留到 MAX_OUTPUT_CHARS，并记录是否截断（A1/A2 审计口径）
        stdout_text = stdout.text()
        meta["output_truncated"] = stdout.truncated
        if stdout.truncated:
            meta["output_total_chars"] = stdout.total
            meta["output_kept_chars"] = stdout.kept

        # stderr：只取尾部 MAX_STDERR_META_CHARS 落库，记录原始长度与截断事实。
        # 完整 stderr 已通过 on_event("log") 实时推送，不在 meta 复制全量。
        stderr_text = stderr.text()
        if stderr_text:
            # 落库总量 = collector 上限与 meta 上限中更严的那个
            meta_limit = MAX_STDERR_META_CHARS
            kept_tail = _tail(stderr_text, meta_limit)
            truncated_for_meta = len(stderr_text) > meta_limit
            meta["stderr"] = kept_tail
            meta["stderr_truncated"] = stderr.truncated or truncated_for_meta
            if truncated_for_meta or stderr.truncated:
                meta["stderr_total_chars"] = stderr.total
        if not process_tree_stopped:
            return AgentResult(
                status=AgentRunStatus.FAILED,
                output=stdout_text,
                error="Agent 主进程已结束，但其子进程组未能确认停止；禁止将本次运行视为安全完成或重试",
                exit_code=exit_code,
                meta=meta,
            )
        if cancelled:
            return AgentResult(
                status=AgentRunStatus.CANCELLED,
                output=stdout_text,
                error="运行已取消",
                exit_code=exit_code,
                meta=meta,
            )
        if timed_out:
            return AgentResult(
                status=AgentRunStatus.TIMEOUT,
                output=stdout_text,
                error=f"执行超时（{req.timeout_seconds} 秒），已终止进程",
                exit_code=exit_code,
                meta=meta,
            )
        if exit_code == 0:
            return AgentResult(
                status=AgentRunStatus.COMPLETED,
                output=stdout_text,
                exit_code=exit_code,
                meta=meta,
            )

        error = f"进程退出码非 0：{exit_code}"
        if stderr_text:
            error = f"{error}；stderr：{_tail(stderr_text, 1000)}"
        return AgentResult(
            status=AgentRunStatus.FAILED,
            output=stdout_text,
            error=error,
            exit_code=exit_code,
            meta=meta,
        )

    async def _write_prompt(
        self, stdin: asyncio.StreamWriter, prompt: str
    ) -> None:
        """把完整指令写进子进程 stdin 并关闭，避免子进程等待输入。"""
        try:
            stdin.write(prompt.encode("utf-8"))
            await stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            logger.warning("Agent 子进程提前关闭了 stdin：%s", self.record.id)
        finally:
            if not stdin.is_closing():
                stdin.close()

    async def _read_stream(
        self,
        stream: asyncio.StreamReader | None,
        collector: _OutputCollector,
        on_event: Callable[[str, str], None] | None,
        kind: str,
        progress_every: int,
        run_id: str | None = None,
    ) -> None:
        """逐行读取输出；按约定上报日志/进度。"""
        if stream is None:
            return
        line_count = 0
        while True:
            raw = await stream.readline()
            if not raw:
                break
            text = raw.decode("utf-8", errors="replace")
            collector.add(text)
            line_count += 1
            if on_event is None:
                continue
            stripped = text.rstrip("\r\n")
            if stripped:
                # stdout 既是最终 AgentResult.output，也逐行进入审计日志；
                # stderr 原始诊断信息同样逐行落库，便于成功/失败后复盘。
                stream_name = "stderr" if kind == "log" else "stdout"
                on_event("log", f"[{stream_name}] {stripped}")
            if kind == "progress" and progress_every > 0 and line_count % progress_every == 0:
                on_event("progress", f"已输出 {line_count} 行")

    async def _terminate(self, process: asyncio.subprocess.Process) -> bool:
        """终止 Agent 进程树，并确认独立进程组已经消失。

        Temporal 的取消语义是协作式的：取消请求本身不等于外部工作已停止。
        这里沿用 POSIX session/process-group 隔离，覆盖 CLI 拉起的孙进程。
        """
        if os.name == "posix":
            pgid = process.pid
            self._signal_process_group(pgid, signal.SIGTERM)
            if process.returncode is None:
                try:
                    await asyncio.wait_for(
                        process.wait(), timeout=TERMINATE_GRACE_SECONDS
                    )
                except asyncio.TimeoutError:
                    pass

            if await self._wait_process_group_exit(pgid, 0.5):
                return True

            logger.warning("Agent 进程组未响应 SIGTERM，强制杀死：pgid=%s", pgid)
            self._signal_process_group(pgid, signal.SIGKILL)
            if process.returncode is None:
                try:
                    await asyncio.wait_for(process.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    logger.error("Agent 主进程 SIGKILL 后仍未退出：pid=%s", process.pid)
                    return False
            return await self._wait_process_group_exit(pgid, 2.0)

        # 非 POSIX 平台暂时只能确认直接子进程；不把它伪装成进程树保证。
        if process.returncode is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(
                    process.wait(), timeout=TERMINATE_GRACE_SECONDS
                )
            except asyncio.TimeoutError:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(process.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    return False
        return process.returncode is not None

    @staticmethod
    def _signal_process_group(pgid: int, sig: signal.Signals) -> None:
        """向独立进程组发信号；组已消失属于正常竞态。"""
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            pass
        except PermissionError:
            logger.exception("无权终止 Agent 进程组：pgid=%s", pgid)

    @staticmethod
    def _process_group_exists(pgid: int) -> bool:
        """检查进程组是否仍存在；权限错误按仍存在处理，避免假报停止。"""
        try:
            os.killpg(pgid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    async def _wait_process_group_exit(self, pgid: int, timeout: float) -> bool:
        """轮询等待进程组消失；超时返回 False，不把主进程退出当作全树退出。"""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while self._process_group_exists(pgid):
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(0.05)
        return True

    async def cancel(self, run_id: str) -> bool:
        """请求取消并等待进程树退出；启动窗口未关闭时返回 False。"""
        self._cancelled.add(run_id)
        process = self._active.get(run_id)
        if process is None:
            # 执行器重启后内存路由不存在，使用 SQLite 中经过 PID/PGID 身份校验的记录恢复取消。
            return await self._process_registry.cancel(run_id)
        logger.info("收到取消请求：run=%s", run_id)
        stopped = await self._terminate(process)
        if stopped:
            self._active.pop(run_id, None)
            self._process_groups.pop(run_id, None)
            self._process_registry.remove(run_id)
        return stopped and await self.stopped(run_id)

    async def stopped(self, run_id: str) -> bool:
        """只有启动窗口关闭且独立进程组消失后，才确认本机运行已停止。"""
        process = self._active.get(run_id)
        process_group = self._process_groups.get(run_id)
        if process is None:
            if run_id in self._starting:
                return False
            if run_id in self._process_registry.active_run_ids():
                return False
            if process_group is None:
                return True
            stopped = not self._process_group_exists(process_group)
            if stopped:
                self._process_groups.pop(run_id, None)
            return stopped
        if os.name == "posix":
            return not self._process_group_exists(process_group or process.pid)
        return process.returncode is not None

    @staticmethod
    def _failed(error: str) -> AgentResult:
        """构造失败结果。"""
        return AgentResult(status=AgentRunStatus.FAILED, output="", error=error)


def audit_argv(
    args: list[str], prompt: str, limit: int = META_PROMPT_LIMIT
) -> list[str]:
    """生成写进 meta 的 argv：prompt 截断到 limit 字符，其余参数原样保留。

    完整指令可能很长，原样写进 agent_runs.meta 既占空间也没有额外价值；
    截断只影响审计记录，真正传给子进程的 argv 不受影响。
    """
    if not prompt:
        return list(args)
    short = prompt if len(prompt) <= limit else f"{prompt[:limit]}…"
    return [part.replace(prompt, short) for part in args]


def _tail(text: str, limit: int) -> str:
    """取文本末尾若干字符（错误信息里只放摘要）。"""
    return text if len(text) <= limit else text[-limit:]
