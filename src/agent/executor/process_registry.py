"""Agent 子进程组的本地持久化登记与执行器重启恢复。

保存进程组身份和独立的停止证明，不保存 Agent 输出或任务结果。结果仍由云端 AgentRun / execution_logs 管理。

安全原则：
- 进程启动后立即把 run_id、PID、PGID 和 leader 启动时间写入 SQLite；
- 执行器重启后，先检查进程组是否仍存在；
- 只有进程组身份可核验时才发送信号；身份不匹配或系统查询失败时 fail closed；
- 进程组已不存在时清理登记；未确认停止时保留登记，阻止云端误判为没有活动运行。
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import NamedTuple

from agent.core.logging import get_logger

logger = get_logger(__name__)


class ProcessRecord(NamedTuple):
    """一次 Agent 运行对应的本地进程组身份。"""

    run_id: str
    pid: int
    pgid: int
    leader_started_at: str
    member_identities: str
    registered_at: float


class ProcessRegistry:
    """使用 SQLite 保存 Agent 进程组身份与停止墓碑，供执行器重启后恢复取消路由。"""

    def __init__(self, path: Path) -> None:
        """打开本机登记库；与幂等缓存共用文件，但使用独立表。"""
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS active_agent_processes (
                    run_id TEXT PRIMARY KEY,
                    pid INTEGER NOT NULL,
                    pgid INTEGER NOT NULL,
                    leader_started_at TEXT NOT NULL,
                    member_identities TEXT NOT NULL DEFAULT '[]',
                    registered_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS stopped_agent_runs (
                    run_id TEXT PRIMARY KEY,
                    stopped_at REAL NOT NULL
                )
                """
            )
            columns = {
                str(row[1]) for row in conn.execute(
                    "PRAGMA table_info(active_agent_processes)"
                )
            }
            if "member_identities" not in columns:
                conn.execute(
                    "ALTER TABLE active_agent_processes "
                    "ADD COLUMN member_identities TEXT NOT NULL DEFAULT '[]'"
                )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_active_agent_processes_pgid "
                "ON active_agent_processes(pgid)"
            )

    def _connect(self) -> sqlite3.Connection:
        """创建带 WAL 与 busy timeout 的短连接。"""
        conn = sqlite3.connect(self.path, timeout=10)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    @staticmethod
    def _leader_start_token(pid: int) -> str | None:
        """读取进程启动时间，防止把已复用的 PID 当成原 Agent。"""
        if os.name != "posix":
            return None
        try:
            result = subprocess.run(
                ["ps", "-o", "lstart=", "-p", str(pid)],
                capture_output=True,
                check=False,
                text=True,
                timeout=2,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        token = result.stdout.strip()
        return token if result.returncode == 0 and token else None

    @staticmethod
    def _group_members(pgid: int) -> list[tuple[int, str]]:
        """列出进程组成员，忽略僵尸进程（它们不会继续执行 Agent 代码）。"""
        if os.name != "posix":
            raise RuntimeError("当前平台不支持 POSIX 进程组恢复")
        result = subprocess.run(
            ["ps", "-axo", "pid=,pgid=,stat="],
            capture_output=True,
            check=True,
            text=True,
            timeout=3,
        )
        members: list[tuple[int, str]] = []
        for line in result.stdout.splitlines():
            parts = line.split()
            if len(parts) < 3:
                continue
            try:
                pid, member_pgid = int(parts[0]), int(parts[1])
            except ValueError:
                continue
            state = parts[2]
            if member_pgid == pgid and not state.startswith("Z"):
                members.append((pid, state))
        return members

    def register(self, run_id: str, pid: int, pgid: int) -> None:
        """持久化刚启动的进程组；无法取得身份时抛错，调用方必须终止 Agent。"""
        if not run_id or pid <= 0 or pgid <= 0:
            raise ValueError("run_id、pid、pgid 必须有效")
        # run_id 正常情况下全局唯一；若调用方复用旧 ID，必须先清除旧停止墓碑。
        with self._connect() as conn:
            conn.execute("DELETE FROM stopped_agent_runs WHERE run_id = ?", (run_id,))
        if os.name != "posix":
            raise RuntimeError("当前平台暂不支持进程组持久化恢复")
        leader_gone = False
        try:
            actual_pgid = os.getpgid(pid)
        except ProcessLookupError:
            # 主进程可能在登记前退出，但其子进程仍留在原进程组。
            leader_gone = True
            actual_pgid = pgid
        if actual_pgid != pgid:
            raise RuntimeError(
                f"Agent 进程组不匹配：期望 {pgid}，实际 {actual_pgid}"
            )
        token = None if leader_gone else self._leader_start_token(pid)
        if token is None:
            # 极短命令可能在 ps 读取启动时间前已经退出。若整个进程组也已消失，
            # 无需登记；若仍有子进程存活但 leader 已退出，则登记空 token，
            # 后续只能按仍存在的 PGID 恢复，不能声称验证过 leader 身份。
            try:
                members = self._group_members(pgid)
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                raise RuntimeError("无法核验 Agent 进程组，拒绝启动未登记的任务") from exc
            if not members:
                self.mark_stopped(run_id)
                return
            if any(member_pid == pid for member_pid, _ in members):
                raise RuntimeError("无法读取仍在运行的 Agent 主进程启动身份")
            token = ""
        try:
            members = self._group_members(pgid)
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            raise RuntimeError("无法核验 Agent 进程组成员身份") from exc
        if not members:
            self.mark_stopped(run_id)
            return
        identities: list[list[int | str]] = []
        for member_pid, _state in members:
            member_token = self._leader_start_token(member_pid)
            if member_token:
                identities.append([member_pid, member_token])
        if not identities:
            # 极短命令可能恰好在 ps 列出成员后退出。重新检查一次：
            # 整组已消失属于正常完成，不应把成功命令误判成无法登记。
            try:
                remaining = self._group_members(pgid)
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                raise RuntimeError("无法复核 Agent 进程组成员身份") from exc
            if not remaining:
                self.mark_stopped(run_id)
                return
            for member_pid, _state in remaining:
                member_token = self._leader_start_token(member_pid)
                if member_token:
                    identities.append([member_pid, member_token])
            if not identities:
                raise RuntimeError("无法读取任何仍存活的 Agent 进程组成员启动身份")

        existing = self.get(run_id)
        if existing is not None:
            try:
                existing_members = self._group_members(existing.pgid)
            except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                raise RuntimeError("已有 run 的进程组状态无法核验，拒绝覆盖登记") from exc
            if existing_members:
                raise RuntimeError(f"run_id 已有活动进程组，拒绝重复启动：{run_id}")
            self.remove(run_id)

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO active_agent_processes
                    (run_id, pid, pgid, leader_started_at, member_identities, registered_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (run_id, pid, pgid, token, json.dumps(identities), time.time()),
            )

    def get(self, run_id: str) -> ProcessRecord | None:
        """读取某次运行的进程组身份。"""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT run_id, pid, pgid, leader_started_at, member_identities, registered_at
                FROM active_agent_processes WHERE run_id = ?
                """,
                (run_id,),
            ).fetchone()
        return ProcessRecord(*row) if row else None

    def remove(self, run_id: str) -> None:
        """删除活动进程身份登记；不代表已持久化停止证明。"""
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM active_agent_processes WHERE run_id = ?", (run_id,)
            )

    def mark_stopped(self, run_id: str) -> None:
        """持久化停止墓碑，覆盖尚未启动/无进程登记的运行，供重启后重复确认。"""
        if not run_id:
            return
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO stopped_agent_runs (run_id, stopped_at)
                VALUES (?, ?)
                ON CONFLICT(run_id) DO UPDATE SET stopped_at = excluded.stopped_at
                """,
                (run_id, time.time()),
            )
            conn.execute(
                "DELETE FROM active_agent_processes WHERE run_id = ?", (run_id,)
            )

    def is_stopped(self, run_id: str) -> bool:
        """查询跨执行器重启保留的停止证明。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM stopped_agent_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
        return row is not None

    def active_run_ids(self) -> list[str]:
        """返回仍有进程组成员或状态无法确认的 run；查询失败不会静默清空。"""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT run_id, pgid FROM active_agent_processes ORDER BY registered_at"
            ).fetchall()
        active: list[str] = []
        for run_id, pgid in rows:
            try:
                members = self._group_members(int(pgid))
            except (OSError, RuntimeError, subprocess.SubprocessError):
                logger.exception("检查 Agent 进程组失败，保留登记：run=%s", run_id)
                active.append(str(run_id))
                continue
            if members:
                active.append(str(run_id))
            else:
                self.mark_stopped(str(run_id))
        return active

    async def cancel(self, run_id: str, *, grace_seconds: float = 5.0) -> bool:
        """执行器重启后按持久化进程组身份取消；无法核验时返回 False。"""
        if self.is_stopped(run_id):
            return True
        record = self.get(run_id)
        if record is None:
            return False
        if os.name != "posix":
            return False

        try:
            members = self._group_members(record.pgid)
        except (OSError, RuntimeError, subprocess.SubprocessError):
            logger.exception("无法核验 Agent 进程组，拒绝发送信号：run=%s", run_id)
            return False
        if not members:
            self.mark_stopped(run_id)
            return True

        # PID/PGID 都可能被系统复用。leader 仍在时校验 leader 启动时间；
        # leader 已退出时，至少要匹配一个登记时见过的组成员身份，才能证明
        # 当前 PGID 仍属于这次 Agent。没有匹配证据就 fail closed，绝不误杀新进程组。
        leader_present = any(pid == record.pid for pid, _ in members)
        if leader_present:
            current_token = self._leader_start_token(record.pid)
            if not record.leader_started_at or current_token != record.leader_started_at:
                logger.error("Agent PID 身份无法匹配，拒绝终止：run=%s pid=%s", run_id, record.pid)
                return False
        else:
            try:
                saved_identities = {
                    (int(item[0]), str(item[1]))
                    for item in json.loads(record.member_identities)
                    if isinstance(item, list) and len(item) == 2
                }
            except (TypeError, ValueError, json.JSONDecodeError):
                logger.exception("Agent 进程组身份快照损坏，拒绝终止：run=%s", run_id)
                return False
            current_identities = {
                (member_pid, token)
                for member_pid, _state in members
                if (token := self._leader_start_token(member_pid)) is not None
            }
            if not saved_identities.intersection(current_identities):
                logger.error(
                    "Agent leader 已退出且没有匹配的原成员身份，拒绝终止可能复用的 PGID：run=%s pgid=%s",
                    run_id,
                    record.pgid,
                )
                return False
        try:
            os.killpg(record.pgid, signal.SIGTERM)
        except ProcessLookupError:
            self.mark_stopped(run_id)
            return True
        except PermissionError:
            logger.exception("无权终止 Agent 进程组：run=%s pgid=%s", run_id, record.pgid)
            return False

        if await self._wait_group_exit(record.pgid, grace_seconds):
            self.mark_stopped(run_id)
            return True

        logger.warning("Agent 进程组未响应 SIGTERM，升级 SIGKILL：run=%s", run_id)
        try:
            os.killpg(record.pgid, signal.SIGKILL)
        except ProcessLookupError:
            self.mark_stopped(run_id)
            return True
        except PermissionError:
            logger.exception("无权强制终止 Agent 进程组：run=%s pgid=%s", run_id, record.pgid)
            return False

        stopped = await self._wait_group_exit(record.pgid, 2.0)
        if stopped:
            self.mark_stopped(run_id)
        return stopped

    async def _wait_group_exit(self, pgid: int, timeout: float) -> bool:
        """等待进程组中所有非僵尸成员退出；查询异常按未停止处理。"""
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            try:
                if not self._group_members(pgid):
                    return True
            except (OSError, RuntimeError, subprocess.SubprocessError):
                logger.exception("轮询 Agent 进程组失败：pgid=%s", pgid)
                return False
            if asyncio.get_running_loop().time() >= deadline:
                return False
            await asyncio.sleep(0.05)
