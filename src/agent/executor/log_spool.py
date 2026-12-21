"""本地 Agent 日志离线暂存：收到云端持久化 ACK 后才删除。

日志先落本机 SQLite，再经 WebSocket 发送。连接中断或执行器重启后，未确认的记录
会在重新注册成功后补传。该表与执行器幂等数据库共用文件，但使用独立表。

`SqliteSpool` 是日志 spool 与终态结果 outbox 共用的 SQLite 基础设施（短连接、
WAL、busy_timeout、自动建目录），避免维护两套重复的连接管理。
"""

from __future__ import annotations

import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any


class SqliteSpool:
    """执行器本地 SQLite spool 的公共连接/初始化设施。

    连接策略（日志 spool 与终态 outbox 共用）：
        - 每次操作创建短连接，允许 Host 协程与 ACK 处理并发访问；
        - WAL 模式 + busy_timeout，写冲突最多等 5 秒而不是立即失败；
        - `with conn` 自动提交/回滚，避免写入不完整记录。
    """

    def __init__(self, path: Path) -> None:
        """创建数据库目录并初始化表结构。"""
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            self._init_schema(conn)

    def _init_schema(self, conn: sqlite3.Connection) -> None:
        """子类在这里建表/迁移。"""
        raise NotImplementedError

    def _connect(self, autocommit: bool = False) -> sqlite3.Connection:
        """创建短连接；autocommit=True 时由调用方显式 BEGIN IMMEDIATE / COMMIT。"""
        conn = sqlite3.connect(self.path, timeout=10)
        if autocommit:
            conn.isolation_level = None
        conn.execute("PRAGMA busy_timeout=5000")
        return conn


class AgentLogSpool(SqliteSpool):
    """本机 Agent 日志待确认队列。"""

    def _init_schema(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS agent_log_spool (
                log_id TEXT PRIMARY KEY,
                task_id TEXT NOT NULL,
                run_id TEXT NOT NULL,
                subtask_id TEXT,
                agent_id TEXT,
                kind TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at REAL NOT NULL,
                sent_at REAL
            )
            """
        )
        columns = {
            str(row[1]) for row in conn.execute("PRAGMA table_info(agent_log_spool)")
        }
        if "sent_at" not in columns:
            conn.execute("ALTER TABLE agent_log_spool ADD COLUMN sent_at REAL")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_agent_log_spool_created "
            "ON agent_log_spool(created_at, log_id)"
        )

    def append(
        self,
        *,
        task_id: str,
        run_id: str,
        subtask_id: str | None,
        agent_id: str | None,
        kind: str,
        message: str,
    ) -> str:
        """先提交到本地 SQLite，再返回稳定 log_id 供云端去重和 ACK。"""
        if not task_id or not run_id:
            raise ValueError("离线日志必须关联 task_id 和 run_id")
        log_id = uuid.uuid4().hex
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO agent_log_spool
                    (log_id, task_id, run_id, subtask_id, agent_id, kind, message, created_at, sent_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    log_id,
                    task_id,
                    run_id,
                    subtask_id,
                    agent_id,
                    kind,
                    message,
                    time.time(),
                ),
            )
        return log_id

    def pending(
        self, limit: int = 500, retry_after_seconds: float = 30.0
    ) -> list[dict[str, Any]]:
        """读取未发送或 ACK 超时的日志，按原始写入顺序补传。"""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT log_id, task_id, run_id, subtask_id, agent_id, kind, message
                FROM agent_log_spool
                WHERE sent_at IS NULL OR sent_at <= ?
                ORDER BY created_at, rowid
                LIMIT ?
                """,
                (
                    time.time() - max(0.0, retry_after_seconds),
                    max(1, min(limit, 2000)),
                ),
            ).fetchall()
        return [
            {
                "log_id": row[0],
                "task_id": row[1],
                "run_id": row[2],
                "subtask_id": row[3],
                "agent_id": row[4],
                "kind": row[5],
                "message": row[6],
            }
            for row in rows
        ]

    def mark_sent(self, log_id: str) -> bool:
        """记录本连接已发送；未 ACK 前不在同一连接重复发送。"""
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE agent_log_spool SET sent_at = ? WHERE log_id = ?",
                (time.time(), log_id),
            )
            return cursor.rowcount > 0

    def reset_inflight(self) -> None:
        """新连接注册成功后重置发送标记，补传上次连接未收到 ACK 的日志。"""
        with self._connect() as conn:
            conn.execute("UPDATE agent_log_spool SET sent_at = NULL")

    def acknowledge(self, log_id: str) -> bool:
        """只在云端确认落库后删除本地日志。"""
        with self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM agent_log_spool WHERE log_id = ?", (log_id,)
            )
            return cursor.rowcount > 0

    def count(self) -> int:
        """返回待补传日志数量，供诊断与健康检查使用。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM agent_log_spool"
            ).fetchone()
        return int(row[0]) if row else 0
