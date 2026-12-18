"""幂等结果落盘：执行器重启之后，仍然认得出「这一步已经做过」。

为什么必须落盘（V1 的洞）：
    旧版只把「幂等键 → 结果」放在进程内存里。云端超时重发、或者执行器自己重启，
    缓存就空了，同一份 idempotency_key 会被当成新任务再跑一遍 ——
    对只读命令影响不大，对 shell.run 这种就是「同一个操作跑了两遍」。

设计：
    - 用 SQLite（标准库 sqlite3，不引入新依赖），WAL 模式 + busy_timeout，能多线程访问；
    - 每个进程一个 IdempotencyStore 实例，写入加锁；
    - 结果按 JSON 原样存，读出来直接回给云端；
    - 普通幂等缓存保留 7 天、最多 5000 行；未 ACK 的 Agent 日志/结果 outbox 不自动淘汰。

注意：这里存的是「执行结果」，不是授权。授权永远以云端 task_approvals 表为准。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from agent.core.logging import get_logger

logger = get_logger(__name__)

TTL_SECONDS = 7 * 24 * 3600
MAX_ROWS = 5000
MAX_PENDING_OUTBOX_ROWS = 20_000
OUTBOX_PREFIXES = ("agent_event:", "agent_run:")


class IdempotencyStore:
    """幂等键 → 执行结果的持久化存储。"""

    def __init__(self, path: Path) -> None:
        """打开（必要时创建）存储文件。"""
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_schema()

    # ------------------------------------------------------------ 内部
    def _connect(self) -> sqlite3.Connection:
        """开一个连接（调用方负责关）。"""
        conn = sqlite3.connect(self.path, timeout=10)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _init_schema(self) -> None:
        """建表；顺手清一遍过期数据。"""
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS step_results (
                    key        TEXT PRIMARY KEY,
                    payload    TEXT NOT NULL,
                    created_at REAL NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_step_results_created ON step_results(created_at)")
        self.prune()

    # ------------------------------------------------------------ 对外
    def get(self, key: str) -> dict[str, Any] | None:
        """取某个幂等键的结果；没有或已过期返回 None。"""
        if not key:
            return None
        try:
            with self._lock, self._connect() as conn:
                row = conn.execute(
                    "SELECT payload, created_at FROM step_results WHERE key = ?", (key,)
                ).fetchone()
        except sqlite3.Error as exc:  # pragma: no cover - 盘坏了也不能让执行器崩
            logger.warning("读取幂等缓存失败：%s", exc)
            return None
        if row is None:
            return None
        payload, created_at = row
        if not key.startswith(OUTBOX_PREFIXES) and time.time() - float(created_at) > TTL_SECONDS:
            return None
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            return None
        return data if isinstance(data, dict) else None

    def put(self, key: str, payload: dict[str, Any]) -> bool:
        """写入/覆盖一条记录；返回 False 表示本地持久化失败。"""
        if not key:
            return False
        try:
            with self._lock, self._connect() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO step_results (key, payload, created_at) VALUES (?, ?, ?)",
                    (key, json.dumps(payload, ensure_ascii=False), time.time()),
                )
        except (sqlite3.Error, TypeError) as exc:  # pragma: no cover
            logger.error("写入幂等缓存失败：%s", exc)
            return False
        return True

    def list_prefix(self, prefix: str) -> list[tuple[str, dict[str, Any]]]:
        """按键前缀列出持久化结果（用于断线后的 Agent 结果补发）。"""
        if not prefix:
            return []
        try:
            with self._lock, self._connect() as conn:
                rows = conn.execute(
                    "SELECT key, payload, created_at FROM step_results "
                    "WHERE substr(key, 1, ?) = ? ORDER BY created_at ASC, rowid ASC",
                    (len(prefix), prefix),
                ).fetchall()
        except sqlite3.Error as exc:  # pragma: no cover
            logger.warning("列出幂等结果失败：%s", exc)
            return []
        results: list[tuple[str, dict[str, Any]]] = []
        for key, payload, created_at in rows:
            if not key.startswith(OUTBOX_PREFIXES) and time.time() - float(created_at) > TTL_SECONDS:
                continue
            try:
                data = json.loads(payload)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict):
                results.append((str(key), data))
        return results

    def delete(self, key: str) -> bool:
        """删除一条已被云端确认接收的结果。"""
        if not key:
            return False
        try:
            with self._lock, self._connect() as conn:
                cursor = conn.execute("DELETE FROM step_results WHERE key = ?", (key,))
                return cursor.rowcount > 0
        except sqlite3.Error as exc:  # pragma: no cover
            logger.warning("删除幂等结果失败：%s", exc)
            return False

    def prune(self) -> int:
        """清掉过期行 + 超过上限的旧行，返回删除条数。"""
        cutoff = time.time() - TTL_SECONDS
        outbox_filter = (
            "substr(key, 1, 12) <> 'agent_event:' "
            "AND substr(key, 1, 10) <> 'agent_run:'"
        )
        try:
            with self._lock, self._connect() as conn:
                deleted = conn.execute(
                    f"DELETE FROM step_results WHERE created_at < ? AND {outbox_filter}",
                    (cutoff,),
                ).rowcount
                conn.execute(
                    f"""
                    DELETE FROM step_results WHERE key IN (
                        SELECT key FROM step_results
                        WHERE {outbox_filter}
                        ORDER BY created_at DESC LIMIT -1 OFFSET ?
                    )
                    """,
                    (MAX_ROWS,),
                )
                pending = conn.execute(
                    "SELECT COUNT(*) FROM step_results WHERE substr(key, 1, 12) = 'agent_event:' OR substr(key, 1, 10) = 'agent_run:'"
                ).fetchone()
                if pending and int(pending[0]) > MAX_PENDING_OUTBOX_ROWS:
                    logger.error(
                        "Agent outbox 积压超过安全告警阈值：%s 条；未 ACK 日志不会被自动删除",
                        pending[0],
                    )
        except sqlite3.Error as exc:  # pragma: no cover
            logger.warning("清理幂等缓存失败：%s", exc)
            return 0
        return max(deleted or 0, 0)

    def count(self) -> int:
        """当前有多少条记录（排障/测试用）。"""
        try:
            with self._lock, self._connect() as conn:
                row = conn.execute("SELECT COUNT(*) FROM step_results").fetchone()
        except sqlite3.Error:  # pragma: no cover
            return 0
        return int(row[0]) if row else 0
