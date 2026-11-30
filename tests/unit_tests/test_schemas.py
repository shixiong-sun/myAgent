"""数据结构单元测试：方案校验、通信协议校验、JSON 提取。"""

from __future__ import annotations

import pytest

from agent.core.utils import extract_json_object
from agent.schemas.messages import DeviceRegisterPayload, TaskExecutePayload, WsEnvelope
from agent.schemas.task import ExecutionPlan, PlanStep


def test_plan_requires_steps() -> None:
    """空方案必须被拒绝（否则会出现「方案就绪但什么都不做」）。"""
    with pytest.raises(ValueError):
        ExecutionPlan(title="空方案", summary="什么都不做", steps=[])


def test_plan_resequence() -> None:
    """序号会被重排成 1..N。"""
    plan = ExecutionPlan(
        title="测试",
        summary="测试",
        steps=[
            PlanStep(seq=5, title="a", capability="system.info"),
            PlanStep(seq=9, title="b", capability="disk.usage"),
        ],
    ).resequence()
    assert [step.seq for step in plan.steps] == [1, 2]


def test_envelope_rejects_unknown_type() -> None:
    """未知消息类型直接拒绝，防止协议悄悄漂移。"""
    with pytest.raises(ValueError):
        WsEnvelope(type="hack.the.planet")


def test_envelope_roundtrip() -> None:
    """信封能序列化成 JSON 再解析回来。"""
    envelope = WsEnvelope(type="task.execute", task_id="task_1", payload={"a": 1})
    payload = envelope.dump_json()
    assert payload["type"] == "task.execute"
    restored = WsEnvelope.model_validate(payload)
    assert restored.task_id == "task_1"


def test_task_execute_payload_requires_approval_id() -> None:
    """下发消息必须带审批 ID 和幂等键，缺一个都不许下发。"""
    with pytest.raises(ValueError):
        TaskExecutePayload(
            approval_id="",
            plan_hash="x",
            idempotency_key="k",
            seq=1,
            capability="system.info",
            parameters={},
        )


def test_device_register_payload() -> None:
    """注册消息能正常解析出能力列表。"""
    payload = DeviceRegisterPayload.model_validate(
        {
            "device_id": "mac_001",
            "name": "mac",
            "capabilities": [{"name": "system.info", "description": "系统信息"}],
        }
    )
    assert payload.capabilities[0].name == "system.info"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{"a": 1}', {"a": 1}),
        ('```json\n{"a": 2}\n```', {"a": 2}),
        ('好的，方案如下：\n{"a": 3}\n以上。', {"a": 3}),
    ],
)
def test_extract_json_object(text: str, expected: dict) -> None:
    """模型回复里夹带的各种格式都能抠出 JSON。"""
    assert extract_json_object(text) == expected


def test_extract_json_object_fails_cleanly() -> None:
    """完全不是 JSON 时抛 ValueError，让上层带着错误重试。"""
    with pytest.raises(ValueError):
        extract_json_object("我觉得这个任务可以用 three steps 完成")
