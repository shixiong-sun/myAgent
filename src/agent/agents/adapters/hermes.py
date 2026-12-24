"""Hermes 适配器：捕获 Gateway session，并通过 session-scoped RPC 取消。

Hermes 的 -z/oneshot 客户端可能只是 Gateway 的查看器；杀掉 CLI PID 不会停止
Gateway 拥有的后台进程。因此本适配器必须先取得 session_id，再通过该 session
的 Gateway RPC 停止后台进程，并且只有复查无活动进程后才报告 stopped=True。
"""

from __future__ import annotations  # noqa: I001

import asyncio
import json
import os
import shlex
import shutil
import subprocess
from typing import Any

from agent.agents.adapters.cli import _build_child_env, CliAdapter
from agent.agents.base import AgentRequest, AgentResult
from agent.schemas.enums import AgentStatus


# Hermes 的权限开关没有通用默认值：不配置就等于「放开也不追加参数」
DEFAULT_WRITES_ARGS: list[str] = []
DEFAULT_BASH_ARGS: list[str] = []


_GATEWAY_STOP_SCRIPT = r"""
import asyncio
import json
import sys

from hermes_cli.gateway_client import connect_gateway


_TERMINAL_SUBAGENT_STATES = {"completed", "failed", "cancelled", "interrupted", "error"}


def rpc_params(session_id, profile):
    params = {"session_id": session_id}
    if profile:
        params["profile"] = profile
    return params


async def kill_attached_session_processes(client, session_id, profile):
    params = rpc_params(session_id, profile)
    snapshot = await client.rpc("process.list", **params)
    processes = snapshot.get("processes")
    if not isinstance(processes, list):
        raise RuntimeError("Gateway process.list returned no process list")

    killed = 0
    for process in processes:
        if not isinstance(process, dict) or process.get("status") == "exited":
            continue
        process_id = process.get("session_id")
        if not process_id:
            raise RuntimeError("Gateway process row has no process id")
        result = await client.rpc("process.kill",
            session_id=session_id,
            process_id=str(process_id),
            **({"profile": profile} if profile else {}),
        )
        if (
            result.get("status") == "error"
            or result.get("process_running") is True
            or result.get("scope_stop_failed")
            or result.get("survivors")
        ):
            raise RuntimeError("Gateway could not confirm process-tree shutdown")
        killed += 1

    for _ in range(24):
        snapshot = await client.rpc("process.list", **params)
        processes = snapshot.get("processes")
        if not isinstance(processes, list):
            raise RuntimeError("Gateway process.list returned an invalid snapshot")
        active = [
            item for item in processes
            if isinstance(item, dict) and item.get("status") != "exited"
        ]
        if not active:
            return killed
        await asyncio.sleep(0.25)
    raise RuntimeError("Session still owns active background processes")


async def main():
    session_id = sys.argv[1]
    profile = sys.argv[2] or None

    async with connect_gateway(sessions_only=True) as client:
        # Bind this WebSocket to the exact live session before using live_session RPCs.
        await client.rpc("session.resume", session_id=session_id)
        parent_params = rpc_params(session_id, profile)
        roster = await client.rpc("subagent.list", **parent_params)
        subagents = roster.get("subagents")
        if not isinstance(subagents, list):
            raise RuntimeError("Gateway subagent.list returned no roster")

        child_sessions = []
        for child in subagents:
            if not isinstance(child, dict):
                continue
            child_session_id = child.get("child_session_id")
            if (
                isinstance(child_session_id, str)
                and child_session_id
                and child_session_id != session_id
            ):
                child_sessions.append(child_session_id)
            subagent_id = child.get("subagent_id")
            status = str(child.get("status") or "").lower()
            if subagent_id and status not in _TERMINAL_SUBAGENT_STATES:
                await client.rpc("subagent.interrupt",
                    session_id=session_id,
                    subagent_id=str(subagent_id),
                    **({"profile": profile} if profile else {}),
                )

        # A child agent has its own stored session and process ownership namespace.
        child_killed = 0
        for child_session_id in dict.fromkeys(child_sessions):
            await client.rpc("session.resume", session_id=child_session_id)
            child_killed += await kill_attached_session_processes(
                client, child_session_id, profile
            )
            await client.rpc("session.resume", session_id=session_id)

        # process.stop on the legacy CLI surface can be registry-wide. Use process.kill,
        # whose live-session authority checks that each process belongs to this session.
        parent_killed = await kill_attached_session_processes(
            client, session_id, profile
        )

        for _ in range(24):
            roster = await client.rpc("subagent.list", **parent_params)
            subagents = roster.get("subagents")
            if not isinstance(subagents, list):
                raise RuntimeError("Gateway returned an invalid subagent snapshot")
            active_subagents = [
                item for item in subagents
                if isinstance(item, dict)
                and str(item.get("status") or "").lower() not in _TERMINAL_SUBAGENT_STATES
            ]
            processes = await client.rpc("process.list", **parent_params)
            process_rows = processes.get("processes")
            if not isinstance(process_rows, list):
                raise RuntimeError("Gateway returned an invalid process snapshot")
            active_processes = [
                item for item in process_rows
                if isinstance(item, dict) and item.get("status") != "exited"
            ]
            if not active_processes and not active_subagents:
                print(json.dumps({
                    "killed": parent_killed + child_killed,
                    "remaining_processes": 0,
                    "remaining_subagents": 0,
                }))
                return 0
            await asyncio.sleep(0.25)
    return 2


raise SystemExit(asyncio.run(main()))
"""


def _stop_gateway_session_sync(
    executable: str, session_id: str, profile: str | None = None
) -> bool:
    """调用 Hermes Gateway 的 session-scoped process.kill/subagent.interrupt，并复查该 session 无活动进程。

    不使用 CLI /stop：classic CLI 的旧路径可能执行进程注册表全局 kill_all，
    会误伤其他 Hermes 会话。Gateway RPC 会按 session_id 限定进程归属。
    """
    if os.name == "nt" or not session_id:
        return False

    try:
        with open(executable, "rb") as script_file:
            shebang = script_file.readline(512).decode("utf-8", errors="replace").strip()
        if not shebang.startswith("#!"):
            return False
        parts = shlex.split(shebang[2:].strip())
        if not parts:
            return False
        if os.path.basename(parts[0]) == "env":
            interpreter_index = 2 if len(parts) > 1 and parts[1] == "-S" else 1
            if len(parts) <= interpreter_index:
                return False
            python_executable = shutil.which(parts[interpreter_index])
        else:
            python_executable = parts[0]
        if (
            not python_executable
            or "python" not in os.path.basename(python_executable).lower()
        ):
            return False

        extra_env = {"HERMES_SINGLE_QUERY_SESSION": "1"}
        hermes_home = os.environ.get("HERMES_HOME")
        if hermes_home:
            extra_env["HERMES_HOME"] = hermes_home
        selected_profile = profile or os.environ.get("HERMES_PROFILE")
        if selected_profile:
            extra_env["HERMES_PROFILE"] = selected_profile
        env = _build_child_env(extra_env)
        completed = subprocess.run(
            [python_executable, "-c", _GATEWAY_STOP_SCRIPT, session_id, profile or ""],
            env=env,
            capture_output=True,
            text=True,
            timeout=25,
            check=False,
        )
        if completed.returncode != 0:
            return False
        for line in reversed(completed.stdout.splitlines()):
            try:
                result = json.loads(line)
            except json.JSONDecodeError:
                continue
            return (
                isinstance(result, dict)
                and result.get("remaining_processes") == 0
                and result.get("remaining_subagents") == 0
                and isinstance(result.get("killed"), int)
            )
        return False
    except (OSError, subprocess.SubprocessError, ValueError):
        return False

class HermesAdapter(CliAdapter):
    """Hermes CLI 适配器；取消时必须停止 Gateway session 的后台进程。"""

    def __init__(self, record: Any) -> None:
        """初始化会话跟踪与 Gateway 停止确认状态。"""
        super().__init__(record)
        self._session_ids: dict[str, str] = {}
        self._run_profiles: dict[str, str | None] = {}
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

        profile: str | None = None
        for index, value in enumerate(args):
            if value in {"--profile", "-p"} and index + 1 < len(args):
                profile = args[index + 1]
            elif value.startswith("--profile="):
                profile = value.split("=", 1)[1]
        self._run_profiles[req.run_id] = profile

        if "-z" in args:
            index = args.index("-z")
            args[index : index + 1] = ["chat", "-q"]
            use_stdin = False
        elif "chat" not in args or "-q" not in args:
            # 普通 CLI 命令不创建 Gateway session，保持基类原始 stdout 处理。
            self._session_required.discard(req.run_id)
            return args, use_stdin

        self._session_required.add(req.run_id)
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
        """从 stderr 的 Session 通知提前捕获 session_id，并解析 Hermes stream-json。"""
        if stream is None or run_id is None or run_id not in self._session_required:
            await super()._read_stream(
                stream, collector, on_event, kind, progress_every, run_id=run_id
            )
            return
        if kind == "log":
            # gateway_chat prints the stored session id to stderr immediately after session.create.
            # The stream-json init event itself intentionally has an empty session_id.
            while True:
                raw = await stream.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", errors="replace").rstrip()
                for prefix in ("Session: ", "session_id: "):
                    if line.startswith(prefix):
                        session_id = line[len(prefix) :].strip()
                        if session_id:
                            self._session_ids[run_id] = session_id
                            ready = self._session_ready.get(run_id)
                            if ready is not None:
                                ready.set()
                        break
                collector.add(line + "\n")
                if on_event is not None and line:
                    on_event("log", line)
            ready = self._session_ready.get(run_id)
            if ready is not None:
                ready.set()
            return
        if kind != "progress":
            await super()._read_stream(
                stream, collector, on_event, kind, progress_every, run_id=run_id
            )
            return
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

    async def _stop_gateway_session(self, run_id: str, session_id: str) -> bool:
        """在 Hermes 自身 Python 环境中调用 session-scoped Gateway RPC。"""
        template = self._command_template()
        executable_name = template[0] if template else "hermes"
        executable, error = self._resolve_executable(executable_name)
        if error is not None or executable is None:
            return False
        return await asyncio.to_thread(
            _stop_gateway_session_sync,
            executable,
            session_id,
            self._run_profiles.get(run_id),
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
                    gateway_stopped = await self._stop_gateway_session(run_id, session_id)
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
        self._run_profiles.pop(run_id, None)
        self._session_required.discard(run_id)
        self._session_ready.pop(run_id, None)
        self._cancel_requested.discard(run_id)
        if not keep_confirmation:
            self._gateway_stop_confirmed.discard(run_id)
