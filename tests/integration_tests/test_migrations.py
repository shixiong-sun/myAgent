"""B11：用真实 alembic 命令验证迁移链（不 import 迁移函数）。

为什么必须起子进程：
    env.py 会重新读 Settings / 建引擎，直接 import upgrade() 测不到
    「命令行入口 + 配置读取 + 真实 SQLite 文件」这一整条路径。
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
from pathlib import Path

from tests.integration_tests.real_process_helpers import PROJECT_ROOT


def _run_alembic(database_url: str, *args: str) -> subprocess.CompletedProcess[str]:
    """执行真实的 `uv run alembic ...`，失败时把 stdout/stderr 一起贴出来。"""
    env = dict(os.environ)
    env["DATABASE_URL"] = database_url
    env["PYTHONUNBUFFERED"] = "1"
    # 迁移本身不调模型，但把 key 清空可避免 .env 被任何间接路径读到
    env["DEEPSEEK_API_KEY"] = ""
    result = subprocess.run(
        ["uv", "run", "alembic", *args],
        cwd=str(PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, (
        f"alembic {' '.join(args)} 失败（exit={result.returncode}）\n"
        f"--- stdout ---\n{result.stdout}\n"
        f"--- stderr ---\n{result.stderr}"
    )
    return result


def _table_names(conn: sqlite3.Connection) -> set[str]:
    """库里的所有表名。"""
    return {
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    """表的所有列名。"""
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}


def _unique_column_sets(conn: sqlite3.Connection, table: str) -> set[tuple[str, ...]]:
    """表上所有唯一约束/唯一索引覆盖的列集合。"""
    result: set[tuple[str, ...]] = set()
    for row in conn.execute(f"PRAGMA index_list({table})"):
        unique = int(row[2])
        index_name = str(row[1])
        if not unique:
            continue
        columns = tuple(
            str(info[2]) for info in conn.execute(f"PRAGMA index_info({index_name})")
        )
        result.add(columns)
    return result


def test_alembic_upgrade_downgrade_upgrade(tmp_path: Path) -> None:
    """空库 upgrade head → 结构正确；downgrade -1 再 upgrade 不炸。"""
    db_path = tmp_path / "migrate.db"
    database_url = f"sqlite+aiosqlite:///{db_path}"

    # ---- 1. 空文件库升级到 head ----
    _run_alembic(database_url, "upgrade", "head")
    assert db_path.exists(), "alembic 必须真的建出 SQLite 文件"

    conn = sqlite3.connect(db_path)
    try:
        tables = _table_names(conn)
        assert {
            "tasks",
            "subtasks",
            "agent_runs",
            "agents",
            "execution_logs",
        } <= tables
        assert "run_id" in _columns(conn, "execution_logs")
        assert "source_event_id" in _columns(conn, "execution_logs")

        task_columns = _columns(conn, "tasks")
        assert {
            "orchestrator_mode",
            "aggregate",
            "result_summary",
            "working_directory",
        } <= task_columns

        # agent_runs.idempotency_key 必须是唯一约束（幂等靠它仲裁）
        assert ("idempotency_key",) in _unique_column_sets(conn, "agent_runs")

        # 批次 2 新增：权限上限 + 并发名额计数
        agent_columns = _columns(conn, "agents")
        assert {"permission_ceiling", "active_runs"} <= agent_columns

        # Phase 2 终态结果回执 + Phase 3 恢复重试意图表（都必须在 head 里）
        assert "agent_result_receipts" in tables
        assert "device_id" in _columns(conn, "agent_runs")
        assert "agent_retry_intents" in tables
        assert {
            "id",
            "task_id",
            "subtask_id",
            "result_id",
            "source_run_id",
            "previous_agent_id",
            "attempt",
            "status",
            "new_run_id",
            "not_before",
            "budget_remaining",
        } <= _columns(conn, "agent_retry_intents")
        assert ("result_id",) in _unique_column_sets(conn, "agent_retry_intents")

        # R1-T2 新增：多副本选主租约
        assert "instance_locks" in tables
        assert {
            "name",
            "holder",
            "acquired_at",
            "heartbeat_at",
            "expires_at",
            "fence",
        } <= _columns(conn, "instance_locks")
        # 抢主语句每轮都按 expires_at 过滤，索引不能漏
        assert "ix_instance_locks_expires_at" in {
            str(row[1]) for row in conn.execute("PRAGMA index_list(instance_locks)")
        }
    finally:
        conn.close()

    # ---- 2. 回退到「批次 2 迁移之前」：本批新增的列全部消失，更早的列保留 ----
    _run_alembic(database_url, "downgrade", "d7e8f9a0b1c2")
    conn = sqlite3.connect(db_path)
    try:
        agent_columns = _columns(conn, "agents")
        assert "permission_ceiling" not in agent_columns
        assert "active_runs" not in agent_columns
        assert "subtask_id" not in _columns(conn, "execution_logs")
        assert "run_id" not in _columns(conn, "execution_logs")
        assert "source_event_id" not in _columns(conn, "execution_logs")
        # 租约表跟着这一批一起回退
        assert "instance_locks" not in _table_names(conn)
        # 只退了一个版本：上一批的 working_directory 还在
        assert "working_directory" in _columns(conn, "tasks")
        # Phase 3 的重试意图表跟着一起回退（Phase 2 回执表更早，也一起回退）
        assert "agent_retry_intents" not in _table_names(conn)
        assert "agent_result_receipts" not in _table_names(conn)
    finally:
        conn.close()

    # ---- 3. 再升级回来：结构恢复，迁移链可重复执行 ----
    _run_alembic(database_url, "upgrade", "head")
    conn = sqlite3.connect(db_path)
    try:
        assert {"permission_ceiling", "active_runs"} <= _columns(conn, "agents")
        assert "subtask_id" in _columns(conn, "execution_logs")
        assert "run_id" in _columns(conn, "execution_logs")
        assert "working_directory" in _columns(conn, "tasks")
        assert ("idempotency_key",) in _unique_column_sets(conn, "agent_runs")
        assert "instance_locks" in _table_names(conn)
        assert "agent_retry_intents" in _table_names(conn)
        assert "device_id" in _columns(conn, "agent_runs")
    finally:
        conn.close()


def test_phase3_retry_intent_migration_preserves_phase2_data(tmp_path: Path) -> None:
    """upgrade head → downgrade 1 → upgrade head：回执数据不丢，意图表可回滚重来。"""
    db_path = tmp_path / "phase3.db"
    database_url = f"sqlite+aiosqlite:///{db_path}"

    _run_alembic(database_url, "upgrade", "c9d0e1f2a3b4")  # Phase 2 head（无意图表）
    conn = sqlite3.connect(db_path)
    try:
        assert "agent_retry_intents" not in _table_names(conn)
        conn.execute(
            "INSERT INTO agent_result_receipts "
            "(result_id, run_id, task_id, device_id, status, message_type, payload, "
            "received_at, duplicate_count) VALUES "
            "('rid_keep', 'run_keep', 'task_keep', 'mac_1', 'failed', 'agent.failed', "
            "'{}', '2026-12-22 00:00:00', 0)"
        )
        conn.commit()
    finally:
        conn.close()

    _run_alembic(database_url, "upgrade", "head")
    conn = sqlite3.connect(db_path)
    try:
        assert "agent_retry_intents" in _table_names(conn)
        assert conn.execute("SELECT COUNT(*) FROM agent_result_receipts").fetchone()[0] == 1
        conn.execute(
            "INSERT INTO agent_retry_intents "
            "(id, task_id, subtask_id, result_id, source_run_id, attempt, status, "
            "created_at, updated_at) VALUES "
            "('rtry_1', 'task_keep', 'sub_keep', 'rid_keep', 'run_keep', 2, 'pending', "
            "'2026-12-22 00:00:00', '2026-12-22 00:00:00')"
        )
        conn.commit()
    finally:
        conn.close()

    _run_alembic(database_url, "downgrade", "-1")
    conn = sqlite3.connect(db_path)
    try:
        assert "agent_retry_intents" not in _table_names(conn)
        assert conn.execute("SELECT COUNT(*) FROM agent_result_receipts").fetchone()[0] == 1
    finally:
        conn.close()

    _run_alembic(database_url, "upgrade", "head")
    conn = sqlite3.connect(db_path)
    try:
        assert "agent_retry_intents" in _table_names(conn)
        assert conn.execute("SELECT COUNT(*) FROM agent_result_receipts").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM agent_retry_intents").fetchone()[0] == 0
    finally:
        conn.close()
