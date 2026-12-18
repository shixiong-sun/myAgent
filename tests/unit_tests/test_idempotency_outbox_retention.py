"""未收到云端 ACK 的 Agent 日志/结果不能被普通缓存清理策略淘汰。"""

import sqlite3

from agent.executor.idempotency import IdempotencyStore


def test_prune_preserves_unacknowledged_agent_outbox(tmp_path) -> None:
    store = IdempotencyStore(tmp_path / "executor.sqlite")
    store.put("agent_event:run-1:evt-1", {"message": "important log"})
    store.put("agent_run:run-1", {"output": "terminal result"})
    store.put("ordinary-step-key", {"result": "cached"})

    with sqlite3.connect(store.path) as conn:
        conn.execute("UPDATE step_results SET created_at = 0")

    store.prune()

    assert store.get("agent_event:run-1:evt-1") == {"message": "important log"}
    assert store.get("agent_run:run-1") == {"output": "terminal result"}
    assert store.get("ordinary-step-key") is None
    assert len(store.list_prefix("agent_event:")) == 1
    assert len(store.list_prefix("agent_run:")) == 1
