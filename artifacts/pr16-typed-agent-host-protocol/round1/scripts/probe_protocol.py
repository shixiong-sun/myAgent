"""PR #16 探针：协议模型严格性 / 类型边界 / 消息隔离 / 安全语义（进程内，真实 pydantic/模型）。"""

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

from pydantic import ValidationError  # noqa: E402

from agent.schemas.enums import MessageType  # noqa: E402
from agent.schemas.messages import (  # noqa: E402
    AgentCancelledPayload,
    AgentCancelPayload,
    AgentCompletedPayload,
    AgentEventPayload,
    AgentFailedPayload,
    AgentLogAckPayload,
    AgentRunPayload,
    AgentStartedPayload,
    WsEnvelope,
)

RESULTS: dict[str, Any] = {}


def rec(name: str, ok: bool, detail: object = None) -> None:
    RESULTS[name] = {"pass": bool(ok), "detail": detail}


def accepts(model: Any, payload: dict[str, Any]) -> tuple[bool, Any]:
    try:
        return True, model.model_validate(payload)
    except ValidationError as exc:
        return False, f"ValidationError:{exc.errors()[0]['type']}"


def rejected(model: Any, payload: dict[str, Any]) -> bool:
    ok, _ = accepts(model, payload)
    return not ok


# 1) 八种 payload 往返 + 必需字段/未知字段/空字符串/非法类型
def payload_matrix() -> None:
    valid_payloads: dict[str, tuple[Any, dict[str, Any]]] = {
        "agent.run": (
            AgentRunPayload,
            {
                "run_id": "run_1",
                "agent_id": "hermes",
                "task_id": "task_1",
                "subtask_id": "sub_1",
                "prompt": "do",
                "working_directory": "/tmp",
                "timeout_seconds": 12.5,
                "capability": "general_task",
                "context": {"allow_writes": False},
                "trace_context": {"traceparent": "00-abc-def-01"},
            },
        ),
        "agent.cancel": (AgentCancelPayload, {"run_id": "run_1"}),
        "agent.log_ack": (AgentLogAckPayload, {"log_id": "log_1"}),
        "agent.started": (AgentStartedPayload, {"run_id": "run_1"}),
        "agent.log": (
            AgentEventPayload,
            {"run_id": "run_1", "subtask_id": "s", "agent_id": "hermes", "message": "hi", "log_id": "l1"},
        ),
        "agent.completed": (
            AgentCompletedPayload,
            {"run_id": "run_1", "output": "ok", "exit_code": 0, "artifacts": ["a.txt"], "meta": {"stopped": True}},
        ),
        "agent.failed": (
            AgentFailedPayload,
            {"run_id": "run_1", "error": "boom", "exit_code": 1, "output": "err", "meta": {"stopped": False}},
        ),
        "agent.cancelled": (AgentCancelledPayload, {"run_id": "run_1", "stopped": True}),
    }
    for name, (model, sample) in valid_payloads.items():
        ok, parsed = accepts(model, sample)
        round_trip_ok = False
        if ok:
            dumped = parsed.model_dump(mode="json", exclude_none=False)
            back_ok, back = accepts(model, json.loads(json.dumps(dumped)))
            round_trip_ok = back_ok and back.model_dump(mode="json") == parsed.model_dump(mode="json")
        # 未知字段
        unknown_rejected = rejected(model, {**sample, "unknown_field": 1})
        # 空字符串（若该模型所有字符串字段都必填 min_length=1）
        # 缺必填字段：去掉每个必填字段逐个测试
        required_fields = {
            k for k, f in model.model_fields.items() if f.is_required()
        }
        missing_rejected = all(
            rejected(model, {kk: vv for kk, vv in sample.items() if kk != field})
            for field in required_fields
        )
        rec(
            f"payload_{name}",
            ok and round_trip_ok and unknown_rejected and missing_rejected,
            {
                "valid": ok,
                "round_trip": round_trip_ok,
                "unknown_rejected": unknown_rejected,
                "required_fields": sorted(required_fields),
                "missing_rejected": missing_rejected,
            },
        )

    # 必填字符串字段空字符串拒绝
    rec("empty_run_id_rejected_events", rejected(AgentEventPayload, {"run_id": "", "message": "m"}))
    rec("empty_run_id_rejected_cancel", rejected(AgentCancelPayload, {"run_id": ""}))
    rec("empty_run_id_rejected_started", rejected(AgentStartedPayload, {"run_id": ""}))
    rec("empty_log_id_rejected_ack", rejected(AgentLogAckPayload, {"log_id": ""}))
    rec("empty_error_rejected_failed", rejected(AgentFailedPayload, {"run_id": "r", "error": ""}))
    rec("empty_run_id_rejected_run", rejected(AgentRunPayload, {"run_id": "", "agent_id": "a"}))
    rec("empty_agent_id_rejected_run", rejected(AgentRunPayload, {"run_id": "r", "agent_id": ""}))
    # 可选字符串允许为空
    ok, _ = accepts(AgentRunPayload, {"run_id": "r", "agent_id": "a", "task_id": "", "prompt": ""})
    rec("optional_empty_strings_allowed", ok)
    # AgentEventPayload message 是必填（无默认）
    rec("event_missing_message_rejected", rejected(AgentEventPayload, {"run_id": "r"}))

    # 非法类型
    rec("run_id_int_rejected", rejected(AgentEventPayload, {"run_id": 123, "message": "m"}))
    rec("run_id_int_rejected_run", rejected(AgentRunPayload, {"run_id": 1, "agent_id": "a"}))
    rec("log_id_int_rejected_ack", rejected(AgentLogAckPayload, {"log_id": 5}))
    rec("exit_code_str_rejected", rejected(AgentCompletedPayload, {"run_id": "r", "exit_code": "0"}))
    rec("artifacts_str_rejected", rejected(AgentCompletedPayload, {"run_id": "r", "artifacts": "a.txt"}))
    rec("artifacts_int_list_rejected", rejected(AgentCompletedPayload, {"run_id": "r", "artifacts": [1]}))
    rec("meta_list_rejected", rejected(AgentCompletedPayload, {"run_id": "r", "meta": []}))
    rec("context_list_rejected", rejected(AgentRunPayload, {"run_id": "r", "agent_id": "a", "context": []}))
    rec("trace_context_int_rejected", rejected(AgentRunPayload, {"run_id": "r", "agent_id": "a", "trace_context": {"a": 1}}))
    rec("trace_context_list_rejected", rejected(AgentRunPayload, {"run_id": "r", "agent_id": "a", "trace_context": ["a"]}))
    rec("completed_stopped_not_in_completed_model", rejected(AgentCompletedPayload, {"run_id": "r", "stopped": True}))

    # 非法枚举值 / envelope
    rec("envelope_unknown_type_rejected", rejected(WsEnvelope, {"type": "agent.unknown", "payload": {}}))
    rec("envelope_missing_type_rejected", rejected(WsEnvelope, {"payload": {}}))
    rec("envelope_payload_not_dict_rejected", rejected(WsEnvelope, {"type": "agent.log", "payload": "x"}))
    all_types_ok = all(accepts(WsEnvelope, {"type": m.value, "payload": {}})[0] for m in MessageType)
    rec("envelope_accepts_all_known_types", all_types_ok, len(list(MessageType)))


# 2) 类型边界（记录每个输入的实际结果）
def boundary_matrix() -> None:
    out: dict[str, Any] = {}
    for value in (True, False, "true", 1, "false", 0, None):
        ok, parsed = accepts(AgentCancelledPayload, {"run_id": "r", "stopped": value})
        out[f"stopped={value!r}"] = {
            "accepted": ok,
            "result": (parsed.stopped if ok else parsed),
        }
    for value in (0.05, 0.5, 1, 1.0, 120, 0, -1, -0.1, "1", "0.05", True, None):
        ok, parsed = accepts(AgentRunPayload, {"run_id": "r", "agent_id": "a", "timeout_seconds": value})
        out[f"timeout_seconds={value!r}"] = {
            "accepted": ok,
            "stored": (parsed.timeout_seconds if ok else parsed),
        }
    RESULTS["type_boundaries"] = out
    rec(
        "stopped_true_false_only",
        out["stopped=True"]["accepted"]
        and out["stopped=False"]["accepted"]
        and not out["stopped='true'"]["accepted"]
        and not out["stopped=1"]["accepted"]
        and not out["stopped='false'"]["accepted"]
        and not out["stopped=0"]["accepted"]
        and not out["stopped=None"]["accepted"],
    )
    rec(
        "timeout_fractional_accepted",
        out["timeout_seconds=0.05"]["accepted"]
        and out["timeout_seconds=0.05"]["stored"] == 0.05
        and out["timeout_seconds=0.5"]["accepted"]
        and out["timeout_seconds=1"]["accepted"]
        and out["timeout_seconds=120"]["accepted"],
    )
    rec(
        "timeout_zero_accepted_observation",
        out["timeout_seconds=0"]["accepted"] and out["timeout_seconds=0"]["stored"] == 0,
        "schema 用 ge=0：0 被接受（不是拒绝）；下方 observation 记录",
    )
    RESULTS["observation_timeout_zero"] = {
        "pass": None,
        "status": "OBSERVATION",
        "detail": "AgentRunPayload.timeout_seconds = Field(default=0, ge=0)：0 合法并保留，负数被拒；任务描述里的『是否拒绝 0』实际行为是接受 0",
    }
    rec(
        "timeout_rejects_negative_and_string",
        not out["timeout_seconds=-1"]["accepted"]
        and not out["timeout_seconds=-0.1"]["accepted"]
        and not out["timeout_seconds='1'"]["accepted"]
        and not out["timeout_seconds='0.05'"]["accepted"]
        and not out["timeout_seconds=True"]["accepted"],
    )
    # fractional timeout 保留（PR16 修复点）
    from agent.executor.host_runner import _build_request

    req = _build_request(
        {
            "run_id": "r",
            "agent_id": "a",
            "task_id": "t",
            "subtask_id": "s",
            "prompt": "p",
            "capability": "general_task",
            "timeout_seconds": 0.05,
            "context": {},
        }
    )
    rec("host_runner_build_request_preserves_fractional_timeout", req.timeout_seconds == 0.05, req.timeout_seconds)


# 3) 消息隔离 + Broker/安全语义（WS handler 级，使用 fake registry / 真实 broker）
class FakeRegistry:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, dict[str, Any]]] = []

    def get(self, device_id: str) -> Any:
        return None

    async def send(self, device_id: str, envelope: Any) -> None:
        self.sent.append((device_id, envelope.type, dict(envelope.payload or {})))


async def ws_isolation() -> None:
    from agent.agents.adapters.host import agent_run_broker
    from agent.api.routes import ws as ws_module

    fake = FakeRegistry()
    orig_registry = ws_module.registry
    ws_module.registry = fake  # type: ignore[assignment]
    try:
        future = agent_run_broker.register("run_iso", "dev_iso", timeout_seconds=30)
        delivered: list[tuple[str, str]] = []
        # 注册时带 on_event 以便验证合法事件
        agent_run_broker.forget("run_iso")
        future = agent_run_broker.register(
            "run_iso", "dev_iso", 30, on_event=lambda k, m: delivered.append((k, m))
        )
        # 畸形消息（缺 run_id / 非法类型 / 未知字段 / 错误 stopped）不应污染后续处理
        malformed_envelopes = [
            {"type": "agent.completed", "payload": {}},  # 缺 run_id
            {"type": "agent.completed", "payload": {"run_id": ""}},
            {"type": "agent.failed", "payload": {"run_id": "run_iso"}},  # 缺 error
            {"type": "agent.cancelled", "payload": {"run_id": "run_iso", "stopped": "true"}},  # 字符串
            {"type": "agent.cancelled", "payload": {"run_id": "run_iso", "stopped": 1}},
            {"type": "agent.log", "payload": {"message": "no-run-id"}},
            {"type": "agent.log", "payload": {"run_id": "run_iso"}},  # 缺 message
            {"type": "agent.started", "payload": {"run_id": "run_iso", "extra": 1}},  # 未知字段
            {"type": "agent.unknown", "payload": {}},  # 未知类型
        ]
        for raw in malformed_envelopes:
            try:
                env = WsEnvelope.parse(raw)
            except ValidationError:
                continue  # 外层直接拒绝（未知类型）
            await ws_module._handle_message(env, device_id="dev_iso")
        rec("malformed_does_not_settle_or_fail_future", not future.done() and agent_run_broker.pending_count() == 1)
        # 合法日志/进度仍被转发
        delivered.clear()
        await ws_module._handle_message(
            WsEnvelope.parse(
                {
                    "type": "agent.log",
                    "device_id": "dev_iso",
                    "task_id": "task_iso",
                    "payload": {"run_id": "run_iso", "message": "valid-line", "agent_id": "hermes"},
                }
            ),
            device_id="dev_iso",
        )
        rec("valid_event_after_malformed_delivered", delivered == [("log", "valid-line")], delivered)
        # 合法取消回执仍能结算
        broker_cancel = agent_run_broker.begin_cancel("run_iso")
        await ws_module._handle_message(
            WsEnvelope.parse(
                {
                    "type": "agent.cancelled",
                    "device_id": "dev_iso",
                    "payload": {"run_id": "run_iso", "stopped": True},
                }
            ),
            device_id="dev_iso",
        )
        rec(
            "valid_cancelled_after_malformed_resolves",
            broker_cancel is not None and broker_cancel.done() and broker_cancel.result() is True,
        )
        # 迟到 completed 不能覆盖已结算终态（取消后）
        resolved_after_cancel = await ws_module._handle_message(
            WsEnvelope.parse(
                {
                    "type": "agent.completed",
                    "device_id": "dev_iso",
                    "payload": {"run_id": "run_iso", "output": "late"},
                }
            ),
            device_id="dev_iso",
        )
        rec("late_completed_after_cancel_not_applied", resolved_after_cancel is None and future.done())
        agent_run_broker.forget("run_iso")

        # 字符串 stopped 不能让取消提前成功
        f2 = agent_run_broker.register("run_c2", "dev_iso", 30)
        cancel_future = agent_run_broker.begin_cancel("run_c2")
        await ws_module._handle_message(
            WsEnvelope.parse({"type": "agent.cancelled", "device_id": "dev_iso", "payload": {"run_id": "run_c2", "stopped": "true"}}),
            device_id="dev_iso",
        )
        rec(
            "string_stopped_does_not_resolve_cancel",
            cancel_future is not None and not cancel_future.done() and agent_run_broker.pending_count() == 1,
        )
        # 错误设备回执也不结算
        await ws_module._handle_message(
            WsEnvelope.parse({"type": "agent.cancelled", "device_id": "dev_other", "payload": {"run_id": "run_c2", "stopped": True}}),
            device_id="dev_other",
        )
        rec("wrong_device_cancelled_not_resolved", cancel_future is not None and not cancel_future.done())
        # 正确设备 bool 回执结算
        await ws_module._handle_message(
            WsEnvelope.parse({"type": "agent.cancelled", "device_id": "dev_iso", "payload": {"run_id": "run_c2", "stopped": False}}),
            device_id="dev_iso",
        )
        rec(
            "bool_false_stopped_resolves_as_false",
            cancel_future is not None and cancel_future.done() and cancel_future.result() is False and f2.done(),
        )
        agent_run_broker.forget("run_c2")
    finally:
        ws_module.registry = orig_registry  # type: ignore[assignment]


async def client_protocol_checks() -> None:
    from agent.executor.client import ExecutorClient
    from agent.executor.log_spool import AgentLogSpool

    tmp = Path(tempfile.mkdtemp(prefix="pr16-client-"))
    spool_path = tmp / "spool.sqlite3"
    spool = AgentLogSpool(spool_path)
    log_id = spool.append(
        task_id="task_p", run_id="run_p", subtask_id=None, agent_id="hermes", kind="agent_log", message="m"
    )
    client = ExecutorClient(url="ws://127.0.0.1:1/ws/executor", token="t", device_id="dev_p")
    client._host_runner._log_spool = spool

    class FakeWS:
        async def send(self, raw: str) -> None:
            pass

    ws = FakeWS()
    # 非法 ACK：不能删除本地 spool
    for payload in ({"log_id": ""}, {"log_id": 123}, {}, {"log_id": "x", "extra": 1}):
        await client._on_message(ws, json.dumps({"type": "agent.log_ack", "payload": payload}))
    rec("invalid_ack_does_not_delete_spool", spool.count() == 1, spool.count())
    # 合法 ACK 才删除
    await client._on_message(ws, json.dumps({"type": "agent.log_ack", "payload": {"log_id": log_id}}))
    rec("valid_ack_deletes_spool", spool.count() == 0, spool.count())

    # 非法 agent.cancel：不创建取消任务
    created: list[Any] = []
    orig_create = asyncio.create_task

    def spy_create(coro: Any, *a: Any, **kw: Any) -> Any:
        created.append(coro)
        return orig_create(coro, *a, **kw)

    asyncio.create_task = spy_create  # type: ignore[assignment]
    try:
        for payload in ({}, {"run_id": ""}, {"run_id": "r", "extra": 1}, {"run_id": 5}):
            await client._on_message(ws, json.dumps({"type": "agent.cancel", "payload": payload}))
        created_cancel = len(created)
        await client._on_message(ws, json.dumps({"type": "agent.cancel", "payload": {"run_id": "run_valid"}}))
        rec(
            "invalid_cancel_does_not_start_task",
            created_cancel == 0 and len(created) == 1,
            {"after_invalid": created_cancel, "after_valid": len(created)},
        )
    finally:
        for coro in created:
            coro.close()
        asyncio.create_task = orig_create  # type: ignore[assignment]

    # 畸形 agent.run：不拉起 adapter，合法 run_id 时回 protocol_error failed；之后合法 payload 仍可处理
    from agent.executor import host_runner as hr
    from agent.schemas.enums import AgentRunStatus

    sent: list[tuple[str, dict[str, Any]]] = []

    async def send(mt: MessageType, task_id: str | None, body: dict[str, Any]) -> None:
        sent.append((mt.value, dict(body)))

    runner = hr.AgentHostRunner(spool_path=tmp / "spool2.sqlite3")
    adapter_builds: list[str] = []
    orig_build = hr.build_adapter

    class FakeAdapter:
        async def run(self, request: Any, on_event: Any = None) -> Any:
            from agent.agents.base import AgentResult

            return AgentResult(status=AgentRunStatus.COMPLETED, output="ok", meta={})

        async def stopped(self, run_id: str) -> bool:
            return True

    hr.build_adapter = lambda record: (adapter_builds.append(record.id), FakeAdapter())[1]  # type: ignore[assignment]
    config = tmp / "agents.yaml"
    config.write_text(
        "agents:\n  - id: fake_p16\n    name: f\n    adapter_type: cli\n    capabilities: [general_task]\n    config: {command: [/bin/echo]}\n",
        encoding="utf-8",
    )
    try:
        base_payload = {
            "run_id": "run_bad",
            "agent_id": "fake_p16",
            "task_id": "task_bad",
            "subtask_id": "sub",
            "prompt": "p",
            "capability": "general_task",
            "timeout_seconds": 5,
            "context": {},
        }
        # 非法：未知字段 + timeout 类型错误
        await runner.handle_run(send, {**base_payload, "unknown": 1}, config_path=config)
        await runner.handle_run(send, {**base_payload, "run_id": "run_bad2", "timeout_seconds": "30"}, config_path=config)
        # 缺 run_id → 不回复、不启动
        await runner.handle_run(send, {k: v for k, v in base_payload.items() if k != "run_id"}, config_path=config)
        rec("invalid_run_starts_no_adapter", adapter_builds == [], adapter_builds)
        rec(
            "invalid_run_with_run_id_replies_protocol_error",
            all(t == "agent.failed" for t, _ in sent) and len(sent) == 2 and all(b["meta"].get("protocol_error") is True for _, b in sent),
            sent,
        )
        # 之后合法 payload 仍可执行
        sent.clear()
        await runner.handle_run(send, {**base_payload, "run_id": "run_good"}, config_path=config)
        rec(
            "valid_run_after_invalid_succeeds",
            len(adapter_builds) == 1 and sent and sent[-1][0] == "agent.completed",
            [t for t, _ in sent],
        )
    finally:
        hr.build_adapter = orig_build  # type: ignore[assignment]


async def main() -> None:
    payload_matrix()
    boundary_matrix()
    await ws_isolation()
    await client_protocol_checks()


if __name__ == "__main__":
    asyncio.run(main())
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "protocol.json").write_text(json.dumps(RESULTS, ensure_ascii=False, indent=2), encoding="utf-8")
    checks = {k: v for k, v in RESULTS.items() if isinstance(v, dict) and "pass" in v and v["pass"] is not None}
    failed = [k for k, v in checks.items() if not v["pass"]]
    for k, v in checks.items():
        print(("PASS" if v["pass"] else "FAIL"), k, "" if v["pass"] else json.dumps(v["detail"], ensure_ascii=False)[:400])
    print("TOTAL=", len(checks), "FAILED=", failed)
    print("OBS=", json.dumps(RESULTS.get("observation_timeout_zero"), ensure_ascii=False))
