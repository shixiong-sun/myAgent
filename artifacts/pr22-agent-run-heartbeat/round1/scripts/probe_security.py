"""PR #22 独立验证探针 3：核心安全语义（设备/Run 心跳分离、stale 不触发重试、取消确认边界）。"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO = Path("/Users/sunchangpeng/myAgent-pr22")
OUT = Path("/Users/sunchangpeng/.hermes/cache/scratch/pr22/round1/probes")
sys.path.insert(0, str(REPO / "src"))
logging.disable(logging.CRITICAL)

from agent.agents.adapters.host import AgentRunBroker, agent_run_broker  # noqa: E402
from agent.api.routes import ws as ws_module  # noqa: E402
from agent.schemas.enums import AgentRunStatus, MessageType  # noqa: E402
from agent.schemas.messages import WsEnvelope  # noqa: E402
from agent.services.dispatcher import TaskDispatcher  # noqa: E402

results: dict[str, Any] = {}


def check(name: str, ok: bool, detail: object = None) -> None:
    results[name] = {"pass": bool(ok), "detail": detail}


class FakeConnection:
    def __init__(self) -> None:
        self.last_seen_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.updates = 0


class FakeRegistry:
    def __init__(self) -> None:
        self.conn = FakeConnection()
        self.sent: list[tuple[str, str, dict[str, Any]]] = []

    def get(self, device_id: str) -> Any:
        return self.conn

    async def send(self, device_id: str, envelope: Any) -> None:
        self.sent.append((device_id, envelope.type, envelope.payload or {}))


async def main() -> None:
    # 1) 设备心跳 / Agent Run 心跳两套状态互不冒充
    fake_registry = FakeRegistry()
    original_registry = ws_module.registry
    ws_module.registry = fake_registry  # type: ignore[assignment]
    try:
        future = agent_run_broker.register("run_sec", "dev_sec", timeout_seconds=30)
        before = fake_registry.conn.last_seen_at
        await ws_module._handle_message(
            WsEnvelope(
                type=MessageType.AGENT_HEARTBEAT.value,
                device_id="dev_sec",
                payload={"run_id": "run_sec", "sequence": 1, "elapsed_seconds": 1.0},
            ),
            device_id="dev_sec",
        )
        check(
            "agent_heartbeat_does_not_update_device_last_seen",
            fake_registry.conn.last_seen_at == before,
        )
        check(
            "agent_heartbeat_recorded_in_broker",
            agent_run_broker.heartbeat_snapshot("run_sec")["sequence"] == 1,
        )
        # 设备心跳带 run 字段 → 只更新 last_seen_at，不推进 broker 序号
        await ws_module._handle_message(
            WsEnvelope(
                type=MessageType.DEVICE_HEARTBEAT.value,
                device_id="dev_sec",
                payload={"run_id": "run_sec", "sequence": 99, "elapsed_seconds": 99.0},
            ),
            device_id="dev_sec",
        )
        check(
            "device_heartbeat_updates_last_seen_only",
            fake_registry.conn.last_seen_at > before
            and agent_run_broker.heartbeat_snapshot("run_sec")["sequence"] == 1,
            agent_run_broker.heartbeat_snapshot("run_sec"),
        )
        agent_run_broker.forget("run_sec")
    finally:
        ws_module.registry = original_registry  # type: ignore[assignment]

    # 2) 心跳丢失/超时不得被解释为可重试（_should_retry 与心跳状态完全无关）
    from agent.agents.base import AgentResult

    timeout_unconfirmed = AgentResult(
        status=AgentRunStatus.TIMEOUT, output="", error="超时且未确认停止", cancel_confirmed=False
    )
    timeout_confirmed = AgentResult(
        status=AgentRunStatus.TIMEOUT, output="", error="已确认停止", cancel_confirmed=True
    )
    transport_failed = AgentResult(
        status=AgentRunStatus.FAILED, output="", error="connection reset", cancel_confirmed=False
    )
    check(
        "retry_forbidden_when_cancel_not_confirmed",
        TaskDispatcher._should_retry(timeout_unconfirmed, attempt=1) is False,
    )
    check(
        "retry_forbidden_for_transport_failure_without_confirmation",
        TaskDispatcher._should_retry(transport_failed, attempt=1) is False,
    )
    check(
        "retry_allowed_only_when_confirmed",
        TaskDispatcher._should_retry(timeout_confirmed, attempt=1) is True,
    )

    # 3) stale 状态只存在于快照（诊断），不参与任何结算/重试判定
    broker = AgentRunBroker(heartbeat_timeout_seconds=0.05)
    future2 = broker.register("run_stale_sec", "dev_a", timeout_seconds=5)
    await asyncio.sleep(0.08)
    snap = broker.heartbeat_snapshot("run_stale_sec")
    check(
        "stale_is_diagnostic_only",
        snap["stale"] is True and not future2.done() and broker.pending_count() == 1,
        snap,
    )
    # 迟到的 completed 仍然必须走正常结算（心跳状态不改变结算路径）
    resolved = broker.resolve(
        "run_stale_sec", {"run_id": "run_stale_sec", "status": "completed"}, "dev_a"
    )
    check(
        "stale_run_resolves_normally_by_terminal_result",
        resolved is True and future2.done() and future2.result()["status"] == "completed",
    )
    # 结算后迟到心跳被拒绝，不能覆盖终态
    check(
        "late_heartbeat_rejected_after_terminal_result",
        broker.record_heartbeat("run_stale_sec", "dev_a", 1, 1.0) is False,
    )

    # 4) 取消回执来源设备校验（取消安全边界不因心跳改动）
    broker2 = AgentRunBroker(heartbeat_timeout_seconds=5)
    f3 = broker2.register("run_cancel_sec", "dev_owner", timeout_seconds=5)
    broker2.begin_cancel("run_cancel_sec")
    check(
        "cancel_ack_from_wrong_device_ignored",
        broker2.resolve_cancel("run_cancel_sec", "dev_other", stopped=True) is False
        and broker2.pending_count() == 1
        and not f3.done(),
    )
    check(
        "cancel_ack_from_owner_settles",
        broker2.resolve_cancel("run_cancel_sec", "dev_owner", stopped=True) is True
        and f3.done()
        and f3.result()["status"] == AgentRunStatus.CANCELLED.value,
    )

    # 5) 无执行器路由时 fail closed：不得声称已停止
    from agent.executor.host_runner import AgentHostRunner

    runner = AgentHostRunner()
    confirmed = await runner.cancel("run_unknown")
    check("unknown_cancel_route_fail_closed", confirmed is False, confirmed)

    # 6) 活跃 run 的快照字段包含完整诊断信息（settle/forget 后返回精简默认值，记录为观察）
    broker3 = AgentRunBroker(heartbeat_timeout_seconds=5)
    broker3.register("run_snap", "dev_a", timeout_seconds=5)
    active_keys = sorted(broker3.heartbeat_snapshot("run_snap").keys())
    check(
        "active_snapshot_contains_diagnostics",
        {"sequence", "age_seconds", "run_age_seconds", "stale", "elapsed_seconds", "progress_message"}
        <= set(active_keys),
        active_keys,
    )
    results["observation"] = {
        "forgotten_run_snapshot_keys": sorted(broker2.heartbeat_snapshot("run_cancel_sec").keys()),
        "active_run_snapshot_keys": active_keys,
    }
    broker3.forget("run_snap")
    broker3.forget("run_snap")


if __name__ == "__main__":
    asyncio.run(main())
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "security.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    checks = {k: v for k, v in results.items() if isinstance(v, dict) and "pass" in v}
    failed = [k for k, v in checks.items() if not v["pass"]]
    for k, v in checks.items():
        print(f"{'PASS' if v['pass'] else 'FAIL'} {k} {v['detail'] if not v['pass'] else ''}")
    print("TOTAL=", len(checks), "FAILED=", failed)
    print("OBSERVATION=", json.dumps(results.get("observation"), ensure_ascii=False))
