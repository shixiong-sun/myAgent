"""Hermes 适配器：捕获 Gateway session，并通过 session-scoped /stop 取消。

Hermes 的 -z/oneshot 客户端可能只是 Gateway 的查看器；杀掉 CLI PID 不会停止
Gateway 拥有的后台进程。因此本适配器必须先取得 session_id，再调用该 session
自己的 /stop，并且只有收到明确的进程停止回执后才报告 stopped=True。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import select
import subprocess
import time
from typing import Any

from agent.agents.adapters.cli import CliAdapter, _build_child_env
from agent.agents.base import AgentRequest, AgentResult
from agent.schemas.enums import AgentStatus


# Hermes 的权限开关没有通用默认值：不配置就等于「放开也不追加参数」
DEFAULT_WRITES_ARGS: list[str] = []
DEFAULT_BASH_ARGS: list[str] = []


def _stop_gateway_session_sync(
    executable: str, session_id: str, timeout_seconds: float = 12.0
) -> bool:
    """通过真实 CLI 会话向指定 Gateway session 发送 /stop。

    必须使用 PTY：非 TTY 的 -q 会把 /stop 当普通用户提示词，而不是控制命令。
    只接受 Hermes 返回「至少停止了一个进程」的确认；无法确认时 fail-closed。
    """
    if os.name == "nt" or not session_id:
        return False

    import fcntl
    import pty
    import struct
    import termios

    master_fd, slave_fd = pty.openpty()
    fcntl.ioctl(
        slave_fd,
        termios.TIOCSWINSZ,
        struct.pack("HHHH", 24, 100, 0, 0),
    )
    process: subprocess.Popen[bytes] | None = None
    try:
        env = _build_child_env()
        env["TERM"] = env.get("TERM") or "xterm-256color"
        process = subprocess.Popen(
            [executable, "--cli", "--resume", session_id],
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            env=env,
            start_new_session=True,
            close_fds=True,
        )
        os.close(slave_fd)
        slave_fd = -1

        output = bytearray()
        command_sent = False
        command_offset = 0
        deadline = time.monotonic() + max(2.0, timeout_seconds)

        while time.monotonic() < deadline:
            if process.poll() is not None:
                break
            readable, _, _ = select.select([master_fd], [], [], 0.1)
            if not readable:
                continue
            try:
                chunk = os.read(master_fd, 8192)
            except OSError:
                break
            if not chunk:
                break
            output.extend(chunk)
            if len(output) > 128_000:
                del output[:-64_000]

            prompt_markers = ("❯".encode("utf-8"), "›".encode("utf-8"))
            if not command_sent and any(marker in output for marker in prompt_markers):
                os.write(master_fd, b"/stop\n")
                command_sent = True
                command_offset = len(output)
                continue

            if command_sent:
                response = bytes(output[command_offset:]).decode("utf-8", errors="replace")
                # Hermes classic CLI 的确认文本；本地化输出也兼容。
                if re.search(
                    r"(?:Stopped|Killed)\s+([1-9][0-9]*)\s+(?:background\s+)?process",
                    response,
                    re.IGNORECASE,
                ) or re.search(r"已停止\s*[1-9][0-9]*", response):
                    try:
                        os.write(master_fd, b"\x04")
                    except OSError:
                        pass
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        process.terminate()
                        try:
                            process.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait()
                    return True

        # 不记录 PTY 原始输出，避免把会话历史、提示词或工具结果写入执行器日志。
        import logging

        logging.getLogger(__name__).warning(
            "Hermes session /stop 未获得停止确认：session=%s command_sent=%s",
            session_id,
            command_sent,
        )
        return False
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        try:
            os.close(master_fd)
        except OSError:
            pass
        if slave_fd >= 0:
            try:
                os.close(slave_fd)
            except OSError:
                pass


class HermesAdapter(CliAdapter):
    """Hermes CLI 适配器；取消时必须停止 Gateway session 的后台进程。"""

    def __init__(self, record: Any) -> None:
        super().__init__(record)
        self._session_ids: dict[str, str] = {}
        self._session_ready: dict[str, asyncio.Event] = {}
        self._session_required: set[str] = set()
        self._cancel_requested: set[str] = set()
        self._gateway_stop_confirmed: set[str] = set()
        self._cancel_locks: dict[str, asyncio.Lock] = {}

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
        """按权限追加 config 里的 writes_args / bash_args。"""
        out: list[str] = []
        if bool(req.context.get("allow_writes")):
            out.extend(self._writes_args(DEFAULT_WRITES_ARGS))
        if bool(req.context.get("allow_bash")):
            out.extend(self._bash_args(DEFAULT_BASH_ARGS))
        return out

    def _build_args(self, req: AgentRequest) -> tuple[list[str], bool]:
        """把旧的 hermes -z 模板转换成可流式取得 session_id 的 chat JSONL 模式。"""
        args, use_stdin = super()._build_args(req)
        if not args:
            return args, use_stdin

        if "-z" in args:
            index = args.index("-z")
            args[index : index + 1] = ["chat", "-q"]
            use_stdin = False
        elif "chat" not in args or "-q" not in args:
            # 未知自定义入口无法保证 session_id 可观测；保留原命令，但取消将 fail-closed。
            return args, use_stdin

        if "--format" not in args:
            args.extend(["--format", "stream-json"])
        return args, use_stdin

    async def run(
        self,
        req: AgentRequest,
        on_event: Any = None,
    ) -> AgentResult:
        """运行 Hermes，并在进程退出后清理非取消任务的 session 元数据。"""
        self._session_ready[req.run_id] = asyncio.Event()
        self._session_required.discard(req.run_id)
        try:
            return await super().run(req, on_event)
        finally:
            event = self._session_ready.get(req.run_id)
            if event is not None:
                event.set()
            # session_id 必须保留到 HostRunner 完成停止核验；
            # run() 返回只代表 CLI viewer 结束，不代表 Gateway session 的后台进程结束。

    def release_run(self, run_id: str) -> None:
        """HostRunner 已确认本次运行可释放后，清理 session 跟踪信息。"""
        self._cleanup_session_tracking(run_id)

    async def _read_stream(
        self,
        stream: asyncio.StreamReader | None,
        collector: Any,
        on_event: Any,
        kind: str,
        progress_every: int,
        run_id: str | None = None,
    ) -> None:
        """解析 Hermes stream-json；在 init 事件到达时立刻登记 session_id。"""
        if stream is None or run_id is None or kind != "progress":
            await super()._read_stream(
                stream, collector, on_event, kind, progress_every, run_id=run_id
            )
            return

        self._session_required.add(run_id)
        while True:
            raw = await stream.readline()
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                collector.add(line + "\n")
                if on_event is not None:
                    on_event("log", line)
                continue

            event_type = event.get("type")
            session_id = event.get("session_id")
            if not session_id and isinstance(event.get("data"), dict):
                session_id = event["data"].get("session_id")
            if session_id:
                self._session_ids[run_id] = str(session_id)
                ready = self._session_ready.get(run_id)
                if ready is not None:
                    ready.set()

            if event_type == "text":
                text = str(event.get("text") or "")
                if text and on_event is not None:
                    on_event("progress", text)
            elif event_type == "tool_use":
                if on_event is not None:
                    on_event("log", f"Hermes 工具调用：{event.get('name') or 'unknown'}")
            elif event_type == "tool_result":
                if on_event is not None:
                    name = str(event.get("name") or "unknown")
                    duration = event.get("duration_ms")
                    on_event("log", f"Hermes 工具返回：{name}（{duration or 0} ms）")
            elif event_type == "result":
                final_text = str(event.get("text") or "")
                if final_text:
                    collector.add(final_text)
                if event.get("error") and not final_text:
                    collector.add(str(event["error"]))

        ready = self._session_ready.get(run_id)
        if ready is not None:
            ready.set()

    async def _stop_gateway_session(self, session_id: str) -> bool:
        """在工作线程中运行 PTY 控制客户端，不阻塞执行器事件循环。"""
        template = self._command_template()
        executable_name = template[0] if template else "hermes"
        executable, error = self._resolve_executable(executable_name)
        if error is not None or executable is None:
            return False
        return await asyncio.to_thread(
            _stop_gateway_session_sync, executable, session_id
        )

    async def cancel(self, run_id: str) -> bool:
        """先停止 Hermes Gateway session，再终止 CLI viewer，并核实两者均已结束。"""
        self._cancel_requested.add(run_id)
        lock = self._cancel_locks.setdefault(run_id, asyncio.Lock())
        try:
            async with lock:
                ready = self._session_ready.get(run_id)
                if run_id not in self._session_ids and ready is not None:
                    try:
                        await asyncio.wait_for(ready.wait(), timeout=10.0)
                    except asyncio.TimeoutError:
                        pass

                session_id = self._session_ids.get(run_id)
                if run_id in self._gateway_stop_confirmed:
                    gateway_stopped = True
                elif session_id:
                    gateway_stopped = await self._stop_gateway_session(session_id)
                    if gateway_stopped:
                        self._gateway_stop_confirmed.add(run_id)
                        if len(self._gateway_stop_confirmed) > 10_000:
                            self._gateway_stop_confirmed.pop()
                elif run_id in self._session_required:
                    gateway_stopped = False
                else:
                    # 取消发生在 Hermes 子进程启动前；基类的启动预留状态仍会阻止误报。
                    gateway_stopped = True

                local_stopped = await super().cancel(run_id)
                confirmed = gateway_stopped and local_stopped
                if confirmed:
                    self._cleanup_session_tracking(run_id, keep_confirmation=True)
                return confirmed
        finally:
            if (
                not lock.locked()
                and self._cancel_locks.get(run_id) is lock
            ):
                self._cancel_locks.pop(run_id, None)

    async def stopped(self, run_id: str) -> bool:
        """取消已发起时，CLI viewer 退出不构成 Gateway session 停止证据。"""
        if (
            run_id in self._cancel_requested
            and run_id in self._session_required
            and run_id not in self._gateway_stop_confirmed
        ):
            return False
        return await super().stopped(run_id)

    def _cleanup_session_tracking(
        self, run_id: str, *, keep_confirmation: bool = False
    ) -> None:
        self._session_ids.pop(run_id, None)
        self._session_required.discard(run_id)
        self._session_ready.pop(run_id, None)
        self._cancel_requested.discard(run_id)
        if not keep_confirmation:
            self._gateway_stop_confirmed.discard(run_id)
