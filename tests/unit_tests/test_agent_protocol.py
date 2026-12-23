"""Agent Host 跨机器消息协议的序列化与边界校验测试。"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from agent.schemas.messages import (
    AgentCancelledPayload,
    AgentCompletedPayload,
    AgentEventPayload,
    AgentFailedPayload,
    AgentHeartbeatPayload,
    AgentRunPayload,
)


def test_agent_run_payload_round_trips_as_json() -> None:
    """运行请求在云端和 Mac 之间保持稳定的 JSON 数据形状。"""
    payload = AgentRunPayload(
        run_id="run_1",
        agent_id="claude_code",
        task_id="task_1",
        prompt="检查项目",
        timeout_seconds=120,
        trace_context={
            "traceparent": "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01"
        },
    )

    dumped = payload.model_dump(mode="json", exclude_none=True)
    restored = AgentRunPayload.model_validate(dumped)

    assert restored.run_id == "run_1"
    assert restored.agent_id == "claude_code"
    assert restored.trace_context == payload.trace_context
    assert "working_directory" not in dumped


@pytest.mark.parametrize(
    "payload",
    [
        {"run_id": "", "agent_id": "claude_code"},
        {"run_id": "run_1", "agent_id": ""},
        {"run_id": "run_1", "agent_id": "claude_code", "timeout_seconds": -1},
        {
            "run_id": "run_1",
            "agent_id": "claude_code",
            "unreviewed_command": "rm -rf /",
        },
        {"run_id": "run_1", "agent_id": "claude_code", "timeout_seconds": "30"},
    ],
)
def test_agent_run_payload_rejects_invalid_or_unknown_fields(
    payload: dict[str, object],
) -> None:
    """必填身份、超时范围和未知字段均由协议边界拒绝。"""
    with pytest.raises(ValidationError):
        AgentRunPayload.model_validate(payload)


def test_agent_run_payload_preserves_fractional_timeout() -> None:
    """短超时测试与真实协议都允许小数秒，不得在发送前被拒绝。"""
    payload = AgentRunPayload(
        run_id="run_short",
        agent_id="fake_agent",
        timeout_seconds=0.05,
    )
    assert payload.timeout_seconds == 0.05


def test_agent_heartbeat_payload_requires_monotonic_metadata_shape() -> None:
    """Run 心跳必须有 run 身份、正序号和非负 elapsed，进度长度有界。"""
    heartbeat = AgentHeartbeatPayload(
        run_id="run_1",
        sequence=1,
        elapsed_seconds=1.25,
        progress_message="正在执行",
    )
    assert heartbeat.sequence == 1
    assert heartbeat.elapsed_seconds == 1.25

    for payload in (
        {"run_id": "run_1", "sequence": 0, "elapsed_seconds": 1.0},
        {"run_id": "run_1", "sequence": 1, "elapsed_seconds": -1.0},
        {"run_id": "run_1", "sequence": 1, "elapsed_seconds": 1.0, "unknown": True},
    ):
        with pytest.raises(ValidationError):
            AgentHeartbeatPayload.model_validate(payload)


def test_agent_event_payload_requires_run_identity() -> None:
    """日志/进度必须绑定 run_id，不能产生无法关联的审计记录。"""
    with pytest.raises(ValidationError):
        AgentEventPayload.model_validate({"message": "stdout line"})


def test_agent_terminal_payloads_keep_stop_and_exit_semantics_distinct() -> None:
    """终态输出字段与进程停止回执分别建模，不能互相替代。"""
    completed = AgentCompletedPayload(
        run_id="run_ok", output="done", exit_code=0, meta={"stopped": True}
    )
    failed = AgentFailedPayload(
        run_id="run_failed",
        error="agent failed",
        exit_code=1,
        meta={"stopped": False},
    )
    cancelled = AgentCancelledPayload(run_id="run_cancel", stopped=False)

    assert completed.exit_code == 0
    assert failed.meta["stopped"] is False
    assert cancelled.stopped is False


def test_agent_cancelled_rejects_truthy_string_for_stopped() -> None:
    """停止确认必须是真正的布尔值，字符串 false 不能被转换成 True。"""
    with pytest.raises(ValidationError):
        AgentCancelledPayload.model_validate(
            {"run_id": "run_cancel", "stopped": "false"}
        )
