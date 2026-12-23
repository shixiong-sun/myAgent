"""PR #22 独立验证探针 1：协议 payload + Broker 心跳 + 安全边界（设备/ Run 心跳分离）。"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from pathlib import Path

REPO = Path("/Users/sunchangpeng/myAgent-pr22")
OUT = Path("/Users/sunchangpeng/.hermes/cache/scratch/pr22/round1/probes")
sys.path.insert(0, str(REPO / "src"))

logging.disable(logging.CRITICAL)

from pydantic import ValidationError  # noqa: E402

from agent.agents.adapters.host import AgentRunBroker, agent_run_broker  # noqa: E402
from agent.api.routes.ws import _handle_message  # noqa: E402
from agent.schemas.enums import MessageType  # noqa: E402
from agent.schemas.messages import AgentHeartbeatPayload, WsEnvelope  # noqa: E402

results: dict[str, object] = {}


def check(name: str, ok: bool, detail: object = None) -> None:
    results[name] = {"pass": bool(ok), "detail": detail}


def protocol_checks() -> None:
    valid = AgentHeartbeatPayload(
        run_id="run_1", sequence=1, elapsed_seconds=0.0, progress_message="x"
    )
    check("protocol_valid_minimum", valid.sequence == 1 and valid.elapsed_seconds == 0.0)

    invalid_cases = {
        "missing_run_id": {"sequence": 1, "elapsed_seconds": 1.0},
        "empty_run_id": {"run_id": "", "sequence": 1, "elapsed_seconds": 1.0},
        "sequence_zero": {"run_id": "r", "sequence": 0, "elapsed_seconds": 1.0},
        "sequence_negative": {"run_id": "r", "sequence": -3, "elapsed_seconds": 1.0},
        "elapsed_negative": {"run_id": "r", "sequence": 1, "elapsed_seconds": -0.1},
        "unknown_field": {
            "run_id": "r",
            "sequence": 1,
            "elapsed_seconds": 1.0,
            "extra_field": True,
        },
        "progress_too_long": {
            "run_id": "r",
            "sequence": 1,
            "elapsed_seconds": 1.0,
            "progress_message": "a" * 501,
        },
        "strict_type_str_sequence": {
            "run_id": "r",
            "sequence": "1",
            "elapsed_seconds": 1.0,
        },
        "strict_type_bool_elapsed": {
            "run_id": "r",
            "sequence": 1,
            "elapsed_seconds": True,
        },
    }
    for label, payload in invalid_cases.items():
        try:
            AgentHeartbeatPayload.model_validate(payload)
            check(f"protocol_rejects_{label}", False, "accepted")
        except ValidationError as exc:
            check(f"protocol_rejects_{label}", True, exc.errors()[0]["type"])

    ok500 = AgentHeartbeatPayload.model_validate(
        {
            "run_id": "r",
            "sequence": 1,
            "elapsed_seconds": 1.0,
            "progress_message": "a" * 500,
        }
    )
    check("protocol_allows_progress_500", len(ok500.progress_message or "") == 500)


async def broker_checks() -> None:
    broker = AgentRunBroker(heartbeat_timeout_seconds=0.05)
    loop = asyncio.get_running_loop()
    future = broker.register("run_hb", "mac_a", timeout_seconds=5)

    def timer_count() -> int:
        # 统计当前 loop 上由 broker 创建的定时器（TimerHandle 未取消数量）
        return sum(
            1
            for handle in getattr(loop, "_scheduled", [])
            if not handle.cancelled()
        )

    # 1 正确设备递增心跳接受
    check(
        "broker_accepts_correct_device",
        broker.record_heartbeat("run_hb", "mac_a", 1, 1.0, "s1") is True,
    )
    # 2 错误设备拒绝
    check(
        "broker_rejects_wrong_device",
        broker.record_heartbeat("run_hb", "mac_b", 2, 2.0, "wrong") is False,
    )
    # 3 重复序号拒绝
    check(
        "broker_rejects_duplicate_sequence",
        broker.record_heartbeat("run_hb", "mac_a", 1, 1.5, "dup") is False,
    )
    # 4 乱序（更小）序号拒绝
    broker.record_heartbeat("run_hb", "mac_a", 3, 3.0, "s3")
    check(
        "broker_rejects_out_of_order_sequence",
        broker.record_heartbeat("run_hb", "mac_a", 2, 3.5, "late") is False,
    )
    # 5 elapsed 倒退拒绝（序号更大但 elapsed 更小）
    check(
        "broker_rejects_elapsed_regression",
        broker.record_heartbeat("run_hb", "mac_a", 4, 2.0, "backwards") is False,
    )
    # 6 心跳不结算 Future
    check("broker_heartbeat_does_not_settle_future", not future.done(), broker.pending_count())
    snap = broker.heartbeat_snapshot("run_hb")
    check(
        "broker_snapshot_tracks_state",
        snap["sequence"] == 3
        and snap["elapsed_seconds"] == 3.0
        and snap["progress_message"] == "s3"
        and snap["stale"] is False,
        snap,
    )

    # 7 心跳超时只标记 stale，不结算、不改终态、不上报取消
    await asyncio.sleep(0.08)
    snap_stale = broker.heartbeat_snapshot("run_hb")
    check(
        "broker_stale_marks_only",
        snap_stale["stale"] is True and not future.done(),
        snap_stale,
    )
    pending = broker._pending.get("run_hb")
    check(
        "broker_stale_keeps_waiting_state",
        pending is not None and pending.state == "waiting" and pending.cancel_future is None,
        {"state": getattr(pending, "state", None)},
    )
    # 8 恢复心跳清除 stale
    check(
        "broker_recovery_clears_stale",
        broker.record_heartbeat("run_hb", "mac_a", 5, 5.0, "recovered") is True
        and broker.heartbeat_snapshot("run_hb")["stale"] is False
        and not future.done(),
    )
    # 9 心跳超时不产生重试/新 run：pending 仍只有原 run，无新注册
    check(
        "broker_stale_no_new_attempt",
        set(broker._pending) == {"run_hb"} and not future.done(),
        sorted(broker._pending),
    )
    # 10 清理时取消计时器
    handles_before = {
        "timeout": pending.timeout_handle.cancelled() if pending and pending.timeout_handle else None,
        "heartbeat": pending.heartbeat_timeout_handle.cancelled()
        if pending and pending.heartbeat_timeout_handle
        else None,
    }
    broker.forget("run_hb")
    handles_after = {
        "timeout_cancelled": pending.timeout_handle.cancelled() if pending and pending.timeout_handle else None,
        "heartbeat_cancelled": pending.heartbeat_timeout_handle.cancelled()
        if pending and pending.heartbeat_timeout_handle
        else None,
    }
    check(
        "broker_cleanup_cancels_heartbeat_timer",
        handles_before["heartbeat"] is False and handles_after["heartbeat_cancelled"] is True,
        {"before": handles_before, "after": handles_after},
    )
    check("broker_cleanup_removes_pending", broker.pending_count() == 0)

    # 超时结算路径也取消心跳计时器（settle）
    broker2 = AgentRunBroker(heartbeat_timeout_seconds=5)
    f2 = broker2.register("run_settle", "mac_a", timeout_seconds=5)
    p2 = broker2._pending["run_settle"]
    hb_handle = p2.heartbeat_timeout_handle
    resolved = broker2.resolve("run_settle", {"run_id": "run_settle", "status": "completed"}, "mac_a")
    check(
        "broker_settle_cancels_heartbeat_timer",
        resolved is True and hb_handle is not None and hb_handle.cancelled() is True,
    )
    check("broker_settle_completes_future", f2.done() and not f2.cancelled())

    # 迟到心跳不能覆盖已结算终态（结算后 pending 移除 -> 拒绝）
    check(
        "broker_late_heartbeat_after_settle_rejected",
        broker2.record_heartbeat("run_settle", "mac_a", 100, 100.0, "late") is False,
    )
    check(
        "broker_late_heartbeat_snapshot_default",
        broker2.heartbeat_snapshot("run_settle")["sequence"] == 0,
    )

    # cancel / forget 路径取消计时器
    broker3 = AgentRunBroker(heartbeat_timeout_seconds=5)
    broker3.register("run_cancel", "mac_a", timeout_seconds=5)
    p3 = broker3._pending["run_cancel"]
    hb3 = p3.heartbeat_timeout_handle
    broker3.cancel_local("run_cancel")
    check(
        "broker_cancel_cancels_heartbeat_timer",
        hb3 is not None and hb3.cancelled() is True,
    )
    # 运行期总超时（_on_timeout）后：future 已结算为 TimeoutError；此时迟到心跳只更新快照字段，
    # 不得覆盖终态/不得把状态改回 waiting（记录行为供报告）。
    broker3.register("run_cancel2", "mac_a", timeout_seconds=0.01)
    f3 = broker3._pending["run_cancel2"].future
    await asyncio.sleep(0.05)
    p3b = broker3._pending.get("run_cancel2")
    timeout_state_before = getattr(p3b, "state", None)
    late_hb_accepted = broker3.record_heartbeat("run_cancel2", "mac_a", 1, 1.0, "late after timeout")
    results["observation"] = {
        "pending_after_timeout": p3b is not None,
        "state_after_timeout": timeout_state_before,
        "future_done_after_timeout": f3.done(),
        "future_exception_after_timeout": type(f3.exception()).__name__ if f3.done() and not f3.cancelled() else None,
        "late_heartbeat_accepted_after_timeout": late_hb_accepted,
        "state_after_late_heartbeat": getattr(broker3._pending.get("run_cancel2"), "state", None),
    }
    check(
        "broker_late_heartbeat_after_timeout_does_not_overwrite_terminal",
        f3.done()
        and type(f3.exception()).__name__ == "TimeoutError"
        and getattr(broker3._pending.get("run_cancel2"), "state", None) == timeout_state_before,
        results["observation"],
    )
    broker3.forget("run_cancel2")
    broker.forget("run_hb")

    # 设备心跳 / Agent Run 心跳两套状态分离（WS 路由层）
    global_future = agent_run_broker.register("run_ws", "dev_sep", timeout_seconds=5)
    before_snapshot = agent_run_broker.heartbeat_snapshot("run_ws")
    # 设备心跳携带伪造 run 字段：应只走设备心跳分支，不更新 broker
    await _handle_message(
        WsEnvelope(
            type=MessageType.DEVICE_HEARTBEAT.value,
            device_id="dev_sep",
            payload={"run_id": "run_ws", "sequence": 9, "elapsed_seconds": 9.0},
        ),
        device_id="dev_sep",
    )
    after_device_hb = agent_run_broker.heartbeat_snapshot("run_ws")
    check(
        "ws_device_heartbeat_does_not_touch_run_state",
        after_device_hb["sequence"] == before_snapshot["sequence"] == 0
        and after_device_hb["elapsed_seconds"] == 0.0,
        {"before": before_snapshot, "after": after_device_hb},
    )
    # 正确设备 Run 心跳被记录
    await _handle_message(
        WsEnvelope(
            type=MessageType.AGENT_HEARTBEAT.value,
            device_id="dev_sep",
            payload={
                "run_id": "run_ws",
                "sequence": 1,
                "elapsed_seconds": 2.0,
                "progress_message": "ws progress",
            },
        ),
        device_id="dev_sep",
    )
    ws_snapshot = agent_run_broker.heartbeat_snapshot("run_ws")
    check(
        "ws_agent_heartbeat_recorded_for_owning_device",
        ws_snapshot["sequence"] == 1 and ws_snapshot["progress_message"] == "ws progress",
        ws_snapshot,
    )
    # 跨设备 WS 心跳被拒（envelope device_id 与连接身份不一致时如何？此处 device_id 参数为连接身份）
    await _handle_message(
        WsEnvelope(
            type=MessageType.AGENT_HEARTBEAT.value,
            device_id="dev_other",
            payload={"run_id": "run_ws", "sequence": 2, "elapsed_seconds": 3.0},
        ),
        device_id="dev_other",
    )
    ws_snapshot2 = agent_run_broker.heartbeat_snapshot("run_ws")
    check(
        "ws_agent_heartbeat_from_other_device_rejected",
        ws_snapshot2["sequence"] == 1,
        ws_snapshot2,
    )
    # 非法 payload 心跳被拒且不崩溃、不改状态
    await _handle_message(
        WsEnvelope(
            type=MessageType.AGENT_HEARTBEAT.value,
            device_id="dev_sep",
            payload={"run_id": "run_ws", "sequence": 0, "elapsed_seconds": 4.0},
        ),
        device_id="dev_sep",
    )
    ws_snapshot3 = agent_run_broker.heartbeat_snapshot("run_ws")
    check(
        "ws_invalid_heartbeat_payload_ignored",
        ws_snapshot3["sequence"] == 1,
        ws_snapshot3,
    )
    # 心跳不结算 Future
    check("ws_heartbeat_does_not_settle_future", not global_future.done())
    agent_run_broker.forget("run_ws")


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    protocol_checks()
    asyncio.run(broker_checks())
    (OUT / "protocol_broker.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    checks = {k: v for k, v in results.items() if isinstance(v, dict) and "pass" in v}
    failed = [k for k, v in checks.items() if v.get("pass") is False]
    for k, v in checks.items():
        print(f"{'PASS' if v['pass'] else 'FAIL'} {k}")
    print("TOTAL=", len(checks), "FAILED=", failed)
    print("ALL_PASS=", not failed)
    print("OBSERVATION=", json.dumps(results.get("observation"), ensure_ascii=False))


if __name__ == "__main__":
    main()
