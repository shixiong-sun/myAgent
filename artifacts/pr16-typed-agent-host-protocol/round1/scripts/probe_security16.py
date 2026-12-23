"""PR #16 安全审查探针：Broker Future 结束性 / 终态不可覆盖 / 错误日志敏感信息 / 大载荷边界。"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO = Path("/Users/sunchangpeng/myAgent-pr16")
OUT = Path("/Users/sunchangpeng/.hermes/cache/scratch/pr16/round1/probes")
sys.path.insert(0, str(REPO / "src"))
logging.getLogger().setLevel(logging.CRITICAL)

RESULTS: dict[str, Any] = {}


def rec(name: str, ok: bool, detail: object = None) -> None:
    RESULTS[name] = {"pass": bool(ok), "detail": detail}


class Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


async def main() -> None:
    from agent.agents.adapters.host import AgentRunBroker  # noqa: F401  (类型参考)
    from agent.agents.adapters.host import agent_run_broker
    from agent.api.routes import ws as ws_module
    from agent.executor import host_runner as hr
    from agent.schemas.enums import AgentRunStatus, MessageType
    from agent.schemas.messages import WsEnvelope

    # 1) Broker Future 超时一定会结束（不会永久悬挂）
    broker = AgentRunBroker()
    future = broker.register("run_hang", "dev", timeout_seconds=0.1)
    await asyncio.sleep(0.25)
    exc_type = type(future.exception()).__name__ if future.done() and not future.cancelled() else None
    rec("broker_future_ends_on_timeout", future.done() and exc_type == "TimeoutError", exc_type)
    broker.forget("run_hang")
    rec("broker_forget_cleans_pending", broker.pending_count() == 0)

    # 2) 收到畸形 completed 后仍可在超时/合法终态下结束，不永久悬挂
    f2 = broker.register("run_after_bad", "dev", timeout_seconds=0.3)

    async def send_malformed() -> None:
        await ws_module._handle_message(
            WsEnvelope.parse({"type": "agent.completed", "device_id": "dev", "payload": {}}),
            device_id="dev",
        )

    await send_malformed()
    rec("malformed_completed_leaves_future_pending", not f2.done())
    await asyncio.sleep(0.4)
    rec(
        "future_still_ends_after_malformed",
        f2.done() and type(f2.exception()).__name__ == "TimeoutError",
    )
    broker.forget("run_after_bad")

    # 3) 终态不可被后续消息覆盖
    broker3 = AgentRunBroker()
    f3 = broker3.register("run_term", "dev", timeout_seconds=5)
    ok_first = broker3.resolve("run_term", {"run_id": "run_term", "status": "completed", "output": "first"}, "dev")
    late_fail = broker3.fail("run_term", {"run_id": "run_term", "error": "late fail"}, "dev")
    late_done = broker3.resolve("run_term", {"run_id": "run_term", "status": "failed", "output": "second"}, "dev")
    rec(
        "terminal_result_not_overwritten",
        ok_first is True and late_fail is False and late_done is False and f3.result().get("output") == "first",
        {"first": ok_first, "late_fail": late_fail, "late_done": late_done},
    )

    # 4) 取消回执错误 run / 错误设备 / 非 bool 均不能提前成功；正确回执才成功
    f4 = broker3.register("run_c", "dev", timeout_seconds=5)
    cf = broker3.begin_cancel("run_c")
    rec("wrong_run_cancel_rejected", broker3.resolve_cancel("run_other", "dev", True) is False and not cf.done())
    rec("wrong_device_cancel_rejected", broker3.resolve_cancel("run_c", "dev2", True) is False and not cf.done())
    rec(
        "right_cancel_resolves",
        broker3.resolve_cancel("run_c", "dev", False) is True and cf.done() and cf.result() is False and f4.done(),
    )

    # 5) 错误日志是否包含被拒绝字段的原值（敏感信息风险观察）
    from agent.agents.base import AgentResult

    tmp = Path(tempfile.mkdtemp(prefix="pr16-sec-"))
    cfg = tmp / "agents.yaml"
    cfg.write_text(
        "agents:\n  - id: fake_sec\n    name: f\n    adapter_type: cli\n"
        "    capabilities: [general_task]\n    config: {command: [/bin/echo]}\n",
        encoding="utf-8",
    )
    runner = hr.AgentHostRunner(spool_path=tmp / "spool.sqlite3")
    sent: list[tuple[str, dict[str, Any]]] = []

    async def send(mt: MessageType, task_id: str | None, body: dict[str, Any]) -> None:
        sent.append((mt.value, dict(body)))

    handler = Capture()
    hr_logger = logging.getLogger("agent.executor.host_runner")
    prev_level, prev_prop = hr_logger.level, hr_logger.propagate
    hr_logger.addHandler(handler)
    hr_logger.setLevel(logging.WARNING)
    hr_logger.propagate = False
    try:
        await runner.handle_run(
            send,
            {
                "run_id": "run_secret",
                "agent_id": "fake_sec",
                "task_id": "task_sec",
                "context": "SECRET_CONTEXT_VALUE_ABC123",  # 类型错误（应为 dict）
            },
            config_path=cfg,
        )
    finally:
        hr_logger.removeHandler(handler)
        hr_logger.setLevel(prev_level)
        hr_logger.propagate = prev_prop
    logged_secret = any("SECRET_CONTEXT_VALUE_ABC123" in line for line in handler.lines)
    RESULTS["observation_validation_error_log_leak"] = {
        "pass": None,
        "status": "OBSERVATION",
        "rejected_field_value_logged": logged_secret,
        "sample_log": handler.lines[0][:300] if handler.lines else None,
        "note": "pydantic ValidationError 文本包含被拒绝字段的 input_value；host_runner 以 WARNING 记录整段错误，若坏载荷含敏感文本会进本地日志（仅本地日志，未外发）",
    }
    rec(
        "invalid_run_replied_protocol_error_without_spawn",
        sent and sent[-1][0] == "agent.failed" and sent[-1][1].get("meta", {}).get("protocol_error") is True,
        [t for t, _ in sent],
    )

    # 6) 大载荷边界：协议层无长度上限（Observation）
    from agent.schemas.messages import AgentEventPayload, AgentCompletedPayload

    big_event = AgentEventPayload(run_id="r", message="x" * 500_000)
    big_completed = AgentCompletedPayload(run_id="r", output="y" * 500_000, meta={"blob": "z" * 100_000})
    RESULTS["observation_payload_size_limits"] = {
        "pass": None,
        "status": "OBSERVATION",
        "event_500k_accepted": len(big_event.message) == 500_000,
        "completed_600k_accepted": len(big_completed.output) == 500_000,
        "note": "协议模型对 message/output/meta/context 未设 max_length，仅受 WebSocket/HTTP 传输层上限约束",
    }


if __name__ == "__main__":
    asyncio.run(main())
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "security16.json").write_text(json.dumps(RESULTS, ensure_ascii=False, indent=2), encoding="utf-8")
    checks = {k: v for k, v in RESULTS.items() if isinstance(v, dict) and "pass" in v and v["pass"] is not None}
    for k, v in checks.items():
        print("PASS" if v["pass"] else "FAIL", k, "" if v["pass"] else json.dumps(v["detail"], ensure_ascii=False)[:300])
    print("TOTAL=", len(checks), "FAILED=", [k for k, v in checks.items() if not v["pass"]])
    for k in ("observation_validation_error_log_leak", "observation_payload_size_limits"):
        print(k, "=>", json.dumps(RESULTS[k], ensure_ascii=False)[:400])
