"""Agent 终态结果本地持久化 Outbox（Phase 1：仅执行端）。

要解决的问题：
    Agent 完成后要通过 WebSocket 发 `agent.completed` / `agent.failed`。
    如果此刻断网、连接刚断或进程崩溃，这条唯一的终态结果就丢了 —— 云端会一直等、
    子任务卡住，重试还可能把同一个任务再跑一遍。

设计（借鉴 Transactional Outbox / Inbox 的成熟做法，见 docs/architecture-reuse）：
    1. 先写本地 SQLite（一次事务），成功后才允许发送；
    2. 每条终态结果生成稳定 `result_id`（写进 payload），重试/重连永远复用同一个；
       同一 run 重复入队不会生成新 ID（run_id 唯一约束 + 事务内查重）；
    3. WebSocket 发送成功只标记 `sent_at`（记录一次尝试），不删除；
    4. 只有收到云端 `agent.result_ack`（按 result_id 匹配）才删除本地行；
    5. 未确认的记录在进程重启、断线重连后自动补传（at-least-once）。

复用现有 `AgentLogSpool` 的 SQLite 基础设施（`SqliteSpool`：WAL、busy_timeout、
短连接、事务），使用同一个执行器幂等数据库文件，但建独立表，
不影响原日志 spool 的数据与补传逻辑。
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from typing import Any

from agent.executor.log_spool import SqliteSpool

_TERMINAL_STATUSES = {"completed", "failed"}
_MESSAGE_TYPE_BY_STATUS = {
    "completed": "agent.completed",
    "failed": "agent.failed",
}

_SELECT_COLUMNS = (
    "result_id, run_id, task_id, subtask_id, agent_id, status, message_type, "
    "payload, error, created_at, retry_count, last_attempt_at, sent_at, "
    "dead_letter_at, dead_letter_reason"
)


class AgentTerminalResultOutbox(SqliteSpool):
    """本机 Agent 终态结果待确认队列（Outbox）。"""

    def _init_schema(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS agent_terminal_result_outbox (
                result_id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL UNIQUE,
                task_id TEXT NOT NULL DEFAULT '',
                subtask_id TEXT,
                agent_id TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL,
                message_type TEXT NOT NULL,
                payload TEXT NOT NULL,
                error TEXT,
                created_at REAL NOT NULL,
                retry_count INTEGER NOT NULL DEFAULT 0,
                last_attempt_at REAL,
                sent_at REAL,
                dead_letter_at REAL,
                dead_letter_reason TEXT
            )
            """
        )
        # 兼容已存在的本地 Outbox：只增列，不重建/丢弃未确认结果。
        columns = {
            str(row[1])
            for row in conn.execute(
                "PRAGMA table_info(agent_terminal_result_outbox)"
            ).fetchall()
        }
        if "dead_letter_at" not in columns:
            conn.execute(
                "ALTER TABLE agent_terminal_result_outbox ADD COLUMN dead_letter_at REAL"
            )
        if "dead_letter_reason" not in columns:
            conn.execute(
                "ALTER TABLE agent_terminal_result_outbox ADD COLUMN dead_letter_reason TEXT"
            )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_agent_terminal_result_outbox_created "
            "ON agent_terminal_result_outbox(created_at, result_id)"
        )

    @staticmethod
    def _to_record(row: tuple[Any, ...]) -> dict[str, Any]:
        """把数据库行还原成补传需要的记录（payload 解回 JSON dict）。"""
        try:
            payload = json.loads(row[7])
        except (TypeError, ValueError):
            payload = {}
        return {
            "result_id": row[0],
            "run_id": row[1],
            "task_id": row[2],
            "subtask_id": row[3],
            "agent_id": row[4],
            "status": row[5],
            "message_type": row[6],
            "payload": payload,
            "error": row[8],
            "created_at": row[9],
            "retry_count": int(row[10]),
            "last_attempt_at": row[11],
            "sent_at": row[12],
            "dead_letter_at": row[13],
            "dead_letter_reason": row[14],
        }

    def enqueue(
        self,
        *,
        run_id: str,
        task_id: str,
        agent_id: str,
        subtask_id: str | None,
        status: str,
        payload: dict[str, Any],
        error: str | None = None,
    ) -> dict[str, Any]:
        """事务内写入一条终态结果；同一 run 重复调用复用已有 result_id。

        Returns:
            记录 dict（含 `result_id`、`message_type`、完整 `payload`、`deduplicated`）。
            `deduplicated=True` 表示该 run 之前已入队，返回的是原记录而不是新 ID。

        Raises:
            ValueError: 参数不合法。
            sqlite3.Error: 本地落库失败（调用方不得假装消息已可靠保存）。
        """
        if not run_id:
            raise ValueError("终态结果必须关联 run_id")
        if status not in _TERMINAL_STATUSES:
            raise ValueError(f"不支持的终态状态：{status}")
        message_type = _MESSAGE_TYPE_BY_STATUS[status]

        conn = self._connect(autocommit=True)
        try:
            # BEGIN IMMEDIATE：先拿写锁再查重，避免两个并发写入同一 run 时都生成新 ID。
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    f"SELECT {_SELECT_COLUMNS} FROM agent_terminal_result_outbox "
                    "WHERE run_id = ?",
                    (run_id,),
                ).fetchone()
                if existing is not None:
                    conn.execute("COMMIT")
                    record = self._to_record(existing)
                    record["deduplicated"] = True
                    return record

                result_id = uuid.uuid4().hex
                stored_payload = dict(payload)
                stored_payload["result_id"] = result_id
                stored_payload.setdefault("run_id", run_id)
                conn.execute(
                    """
                    INSERT INTO agent_terminal_result_outbox
                        (result_id, run_id, task_id, subtask_id, agent_id, status,
                         message_type, payload, error, created_at, retry_count,
                         last_attempt_at, sent_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, NULL)
                    """,
                    (
                        result_id,
                        run_id,
                        task_id or "",
                        subtask_id or None,
                        agent_id or "",
                        status,
                        message_type,
                        json.dumps(stored_payload, ensure_ascii=False),
                        error,
                        time.time(),
                    ),
                )
                row = conn.execute(
                    f"SELECT {_SELECT_COLUMNS} FROM agent_terminal_result_outbox "
                    "WHERE result_id = ?",
                    (result_id,),
                ).fetchone()
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        finally:
            conn.close()

        record = self._to_record(row)
        record["deduplicated"] = False
        return record

    def pending(
        self, limit: int = 100, retry_after_seconds: float = 30.0
    ) -> list[dict[str, Any]]:
        """读取未发送或发送后超过重试间隔仍未确认的结果，按创建时间排序。"""
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT {_SELECT_COLUMNS}
                FROM agent_terminal_result_outbox
                WHERE dead_letter_at IS NULL
                  AND (sent_at IS NULL OR sent_at <= ?)
                ORDER BY created_at, rowid
                LIMIT ?
                """,
                (
                    time.time() - max(0.0, retry_after_seconds),
                    max(1, min(limit, 1000)),
                ),
            ).fetchall()
        return [self._to_record(row) for row in rows]

    def get(self, result_id: str) -> dict[str, Any] | None:
        """按 result_id 读取一条记录（诊断/测试用）。"""
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT {_SELECT_COLUMNS} FROM agent_terminal_result_outbox "
                "WHERE result_id = ?",
                (result_id,),
            ).fetchone()
        return self._to_record(row) if row is not None else None

    def record_attempt(self, result_id: str) -> int:
        """发送前记录一次尝试（retry_count+1、更新 last_attempt_at）。"""
        now = time.time()
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE agent_terminal_result_outbox "
                "SET retry_count = retry_count + 1, last_attempt_at = ? "
                "WHERE result_id = ? AND dead_letter_at IS NULL",
                (now, result_id),
            )
            if cursor.rowcount == 0:
                return 0
            row = conn.execute(
                "SELECT retry_count FROM agent_terminal_result_outbox WHERE result_id = ?",
                (result_id,),
            ).fetchone()
        return int(row[0]) if row else 0

    def mark_sent(self, result_id: str) -> bool:
        """WebSocket 发送成功：只记录 sent_at，等待云端 ACK 后才删除。"""
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE agent_terminal_result_outbox SET sent_at = ? "
                "WHERE result_id = ? AND dead_letter_at IS NULL",
                (time.time(), result_id),
            )
            return cursor.rowcount > 0

    def reset_inflight(self) -> None:
        """新连接注册成功后重置发送标记，让上次连接未确认的结果重新补传。"""
        with self._connect() as conn:
            conn.execute("UPDATE agent_terminal_result_outbox SET sent_at = NULL")

    def acknowledge(self, result_id: str) -> bool:
        """收到匹配的 agent.result_ack 才删除；未知/重复 ACK 安全返回 False。"""
        if not result_id:
            return False
        with self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM agent_terminal_result_outbox WHERE result_id = ?",
                (result_id,),
            )
            return cursor.rowcount > 0

    def reject(self, result_id: str, reason: str) -> bool:
        """永久拒绝后移入本地死信区；保留原 payload，停止自动重发。"""
        if not result_id:
            return False
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE agent_terminal_result_outbox "
                "SET dead_letter_at = ?, dead_letter_reason = ?, sent_at = NULL "
                "WHERE result_id = ? AND dead_letter_at IS NULL",
                (time.time(), str(reason)[:4000], result_id),
            )
            return cursor.rowcount > 0

    def dead_letters(self, limit: int = 100) -> list[dict[str, Any]]:
        """读取死信结果，供人工诊断/后续人工重放；不会自动重新发送。"""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT {_SELECT_COLUMNS} FROM agent_terminal_result_outbox "
                "WHERE dead_letter_at IS NOT NULL "
                "ORDER BY dead_letter_at, result_id LIMIT ?",
                (max(1, min(limit, 1000)),),
            ).fetchall()
        return [self._to_record(row) for row in rows]

    def count(self) -> int:
        """未确认且未进入死信区的终态结果数量。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM agent_terminal_result_outbox "
                "WHERE dead_letter_at IS NULL"
            ).fetchone()
        return int(row[0]) if row else 0

    def oldest_pending_age_seconds(self) -> float | None:
        """最早一条未确认结果的年龄（秒）；没有记录时为 None。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT MIN(created_at) FROM agent_terminal_result_outbox "
                "WHERE dead_letter_at IS NULL"
            ).fetchone()
        oldest = row[0] if row else None
        if oldest is None:
            return None
        return max(0.0, time.time() - float(oldest))

    def stats(self) -> dict[str, Any]:
        """观测指标：待确认数、最老待确认年龄、累计发送尝试次数。"""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*), MIN(created_at), COALESCE(SUM(retry_count), 0), "
                "SUM(CASE WHEN dead_letter_at IS NOT NULL THEN 1 ELSE 0 END) "
                "FROM agent_terminal_result_outbox "
                "WHERE dead_letter_at IS NULL"
            ).fetchone()
            dead_row = conn.execute(
                "SELECT COUNT(*) FROM agent_terminal_result_outbox "
                "WHERE dead_letter_at IS NOT NULL"
            ).fetchone()
        count = int(row[0]) if row else 0
        oldest = row[1] if row else None
        attempts = int(row[2]) if row else 0
        dead_letters = int(dead_row[0]) if dead_row else 0
        return {
            "pending_results": count,
            "dead_letter_results": dead_letters,
            "oldest_pending_age_seconds": (
                max(0.0, time.time() - float(oldest)) if oldest is not None else None
            ),
            "delivery_attempts": attempts,
        }
