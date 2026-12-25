"""本地 Agent 最终结果离线暂存：云端提交数据库并 ACK 后才删除。"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any


class AgentResultSpool:
    """每个 run 只允许一份不可变终态结果；重复投递必须完全相同。"""

    def __init__(self, path: Path) -> None:
        """创建本地 SQLite 结果队列表；目录不存在时自动创建。"""
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS agent_result_spool (
                    run_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    message_type TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    sent_at REAL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_agent_result_spool_created "
                "ON agent_result_spool(created_at, run_id)"
            )

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=10)
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def append(
        self,
        *,
        task_id: str,
        run_id: str,
        message_type: str,
        payload: dict[str, Any],
    ) -> None:
        """持久化不可变终态；相同 run 的重复写入必须完全一致。"""
        if not task_id or not run_id:
            raise ValueError("最终结果必须关联 task_id 和 run_id")
        if message_type not in {"agent.completed", "agent.failed"}:
            raise ValueError("最终结果类型无效")
        if str(payload.get("run_id") or "") != run_id:
            raise ValueError("最终结果 payload 的 run_id 不匹配")
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        with self._connect() as conn:
            row = conn.execute(
                "SELECT task_id, message_type, payload FROM agent_result_spool WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            if row is not None:
                if row != (task_id, message_type, encoded):
                    raise RuntimeError(f"同一 run_id 出现冲突的最终结果：{run_id}")
                return
            conn.execute(
                """
                INSERT INTO agent_result_spool
                    (run_id, task_id, message_type, payload, created_at, sent_at)
                VALUES (?, ?, ?, ?, ?, NULL)
                """,
                (run_id, task_id, message_type, encoded, time.time()),
            )

    def pending(
        self, limit: int = 100, retry_after_seconds: float = 30.0
    ) -> list[dict[str, Any]]:
        """读取未发送或 ACK 超时的结果，按落盘顺序补传。"""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT run_id, task_id, message_type, payload
                FROM agent_result_spool
                WHERE sent_at IS NULL OR sent_at <= ?
                ORDER BY created_at, rowid
                LIMIT ?
                """,
                (time.time() - max(0.0, retry_after_seconds), max(1, min(limit, 500))),
            ).fetchall()
        return [
            {
                "run_id": row[0],
                "task_id": row[1],
                "message_type": row[2],
                "payload": json.loads(row[3]),
            }
            for row in rows
        ]

    def mark_sent(self, run_id: str) -> bool:
        """记录当前连接已发送，等待服务端确认持久化。"""
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE agent_result_spool SET sent_at = ? WHERE run_id = ?",
                (time.time(), run_id),
            )
            return cursor.rowcount > 0

    def reset_inflight(self) -> None:
        """新连接建立后重置发送标记，重新发送所有未 ACK 结果。"""
        with self._connect() as conn:
            conn.execute("UPDATE agent_result_spool SET sent_at = NULL")

    def acknowledge(self, run_id: str) -> bool:
        """收到云端持久化 ACK 后删除本地结果。"""
        with self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM agent_result_spool WHERE run_id = ?", (run_id,)
            )
            return cursor.rowcount > 0

    def get(self, run_id: str) -> dict[str, Any] | None:
        """读取指定 run 的待确认结果，不受当前发送重试窗口影响。"""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT run_id, task_id, message_type, payload
                FROM agent_result_spool WHERE run_id = ?
                """,
                (run_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "run_id": row[0],
            "task_id": row[1],
            "message_type": row[2],
            "payload": json.loads(row[3]),
        }

    def contains(self, run_id: str) -> bool:
        """判断指定 run 是否仍有待 ACK 的结果。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM agent_result_spool WHERE run_id = ?", (run_id,)
            ).fetchone()
        return row is not None

    def count(self) -> int:
        """返回待确认结果的数量。"""
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) FROM agent_result_spool").fetchone()
        return int(row[0]) if row else 0
