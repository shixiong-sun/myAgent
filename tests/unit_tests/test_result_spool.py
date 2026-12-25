"""Agent 最终结果 spool 的重启恢复、幂等与冲突保护测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from agent.executor.result_spool import AgentResultSpool


def test_result_spool_survives_restart_until_cloud_ack(tmp_path: Path) -> None:
    path = tmp_path / "executor.sqlite3"
    first = AgentResultSpool(path)
    payload = {
        "run_id": "run_result",
        "output": "完成结果",
        "exit_code": 0,
        "artifacts": ["result.txt"],
        "meta": {"stopped": True},
    }
    first.append(
        task_id="task_result",
        run_id="run_result",
        message_type="agent.completed",
        payload=payload,
    )
    assert first.count() == 1
    assert first.mark_sent("run_result") is True
    assert first.pending() == []
    assert first.pending(retry_after_seconds=0)[0]["payload"] == payload

    restarted = AgentResultSpool(path)
    restarted.reset_inflight()
    pending = restarted.pending()
    assert len(pending) == 1
    assert pending[0]["task_id"] == "task_result"
    assert pending[0]["message_type"] == "agent.completed"
    assert pending[0]["payload"] == payload

    assert restarted.get("run_result") == pending[0]
    assert restarted.acknowledge("run_result") is True
    assert restarted.acknowledge("run_result") is False
    assert restarted.count() == 0


def test_result_spool_duplicate_is_idempotent_and_conflict_fails_closed(
    tmp_path: Path,
) -> None:
    spool = AgentResultSpool(tmp_path / "executor.sqlite3")
    payload = {"run_id": "run_duplicate", "output": "first"}
    spool.append(
        task_id="task_duplicate",
        run_id="run_duplicate",
        message_type="agent.completed",
        payload=payload,
    )
    spool.append(
        task_id="task_duplicate",
        run_id="run_duplicate",
        message_type="agent.completed",
        payload=payload,
    )
    assert spool.count() == 1

    with pytest.raises(RuntimeError, match="冲突"):
        spool.append(
            task_id="task_duplicate",
            run_id="run_duplicate",
            message_type="agent.completed",
            payload={"run_id": "run_duplicate", "output": "different"},
        )


def test_result_spool_rejects_unscoped_or_mismatched_records(
    tmp_path: Path,
) -> None:
    spool = AgentResultSpool(tmp_path / "executor.sqlite3")
    with pytest.raises(ValueError, match="task_id"):
        spool.append(
            task_id="",
            run_id="run_invalid",
            message_type="agent.completed",
            payload={"run_id": "run_invalid"},
        )
    with pytest.raises(ValueError, match="不匹配"):
        spool.append(
            task_id="task_invalid",
            run_id="run_invalid",
            message_type="agent.completed",
            payload={"run_id": "another_run"},
        )
    assert spool.count() == 0
