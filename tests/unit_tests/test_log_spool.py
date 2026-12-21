"""本地 Agent 日志 spool 的持久化、重连与 ACK 测试。"""

from __future__ import annotations

from pathlib import Path

from agent.executor.log_spool import AgentLogSpool


def test_log_spool_survives_restart_until_cloud_ack(tmp_path: Path) -> None:
    """重建 Spool 对象后未确认日志仍在；只有 ACK 才会删除。"""
    path = tmp_path / "executor.sqlite3"
    first = AgentLogSpool(path)
    log_id = first.append(
        task_id="task_spool",
        run_id="run_spool",
        subtask_id="sub_spool",
        agent_id="hermes",
        kind="agent_log",
        message="[stderr] transient network error",
    )

    assert first.count() == 1
    assert first.mark_sent(log_id) is True
    assert first.pending() == []

    restarted = AgentLogSpool(path)
    restarted.reset_inflight()
    pending = restarted.pending()

    assert len(pending) == 1
    assert pending[0]["log_id"] == log_id
    assert pending[0]["task_id"] == "task_spool"
    assert pending[0]["run_id"] == "run_spool"
    assert pending[0]["message"] == "[stderr] transient network error"

    assert restarted.acknowledge(log_id) is True
    assert restarted.acknowledge(log_id) is False
    assert restarted.count() == 0


def test_log_spool_rejects_unscoped_records(tmp_path: Path) -> None:
    """没有 task_id/run_id 的日志不能进入补传队列。"""
    spool = AgentLogSpool(tmp_path / "executor.sqlite3")

    try:
        spool.append(
            task_id="",
            run_id="run_spool",
            subtask_id=None,
            agent_id=None,
            kind="agent_log",
            message="unscoped",
        )
    except ValueError as exc:
        assert "task_id" in str(exc)
    else:
        raise AssertionError("缺少 task_id 的日志不应被接受")
