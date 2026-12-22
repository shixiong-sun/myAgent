"""F6 独立验收：历史终态 AgentRun 没有 Receipt 时的冲突判定。

验收点（对应 Phase 3 第二批任务书 F6）：
    1. 历史终态无 Receipt、新结果完全一致 → 接受并 ACK，不新增 Receipt；
    2. 历史终态无 Receipt、新结果 output 不一致 → 拒绝（发 agent.result_rejected）；
    3. status 不一致 → 拒绝；
    4. error 不一致 → 拒绝；
    5. exit_code 不一致 → 拒绝；
    6. artifacts 不一致 → 拒绝；
    7. 来源设备不一致 → 拒绝；
    8. 同 result_id 同 payload 仍然幂等；
    9. 同 result_id 不同 payload 仍然拒绝。

全部使用真实 SQLite（临时文件库）+ 真实 WebSocket 路由 `_handle_message`。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agent.api.routes.ws import _handle_message
from agent.db.models import (
    AgentResultReceipt,
    AgentRun,
    Base,
    Subtask,
    Task,
)
from agent.schemas.enums import MessageType
from agent.schemas.messages import WsEnvelope
from agent.services.registry import DeviceConnection, registry
from agent.services.result_receipts import result_receipt_service

pytestmark = pytest.mark.anyio

GOOD_OUTPUT = "已完成子任务分析：检查通过，关键结论与改动说明如下，无阻塞问题。"


class SinkSocket:
    """假执行器连接：记录云端下发的所有消息。"""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_json(self, data: dict[str, Any]) -> None:
        self.sent.append(data)


@pytest.fixture
async def factory(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'f6.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield session_factory
    finally:
        await engine.dispose()


@pytest.fixture
def sockets(
    factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> dict[str, SinkSocket]:
    """把回执服务指向临时库，注册两台在线设备（各自记录下行消息）。"""
    monkeypatch.setattr(result_receipt_service, "_session_factory", factory)
    created: dict[str, SinkSocket] = {}
    for device_id in ("mac_1", "mac_evil"):
        sock = SinkSocket()
        registry._devices[device_id] = DeviceConnection(
            device_id=device_id,
            name=device_id,
            hostname=device_id,
            platform="macOS",
            websocket=sock,
            agent_ids=["claude_code"],
        )
        created[device_id] = sock
    yield created
    for device_id in ("mac_1", "mac_evil"):
        registry._devices.pop(device_id, None)


async def _seed_terminal_run(
    factory: async_sessionmaker[AsyncSession],
    *,
    run_id: str,
    status: str = "completed",
    output: str = GOOD_OUTPUT,
    error: str | None = None,
    exit_code: int | None = 0,
    meta: dict[str, Any] | None = None,
    device_id: str = "mac_1",
    run_status_override: str | None = None,
) -> dict[str, str]:
    """种一个已经有终态的 AgentRun（模拟超时/取消/旧执行器路径写入，无 Receipt）。"""
    task_id = f"task_{run_id}"
    subtask_id = f"sub_{run_id}"
    async with factory() as session:
        session.add(
            Task(
                id=task_id,
                conversation_id="conv_1",
                user_id="owner",
                user_input="检查项目并给出结论",
                title="检查项目",
                orchestrator_mode="agents",
                status="partial" if status != "completed" else "running",
            )
        )
        session.add(
            Subtask(
                id=subtask_id,
                task_id=task_id,
                seq=1,
                title="子任务一",
                capability="code_analysis",
                status="running" if status == "completed" else "timeout",
                assigned_agent_id="claude_code",
            )
        )
        session.add(
            AgentRun(
                id=run_id,
                task_id=task_id,
                subtask_id=subtask_id,
                agent_id="claude_code",
                device_id=device_id,
                attempt=1,
                status=run_status_override or status,
                output=output,
                error=error,
                exit_code=exit_code,
                meta=meta if meta is not None else {"stopped": True},
                idempotency_key=f"{subtask_id}:1",
            )
        )
        await session.commit()
    return {"task_id": task_id, "subtask_id": subtask_id}


async def _seed_open_run(
    factory: async_sessionmaker[AsyncSession], *, run_id: str
) -> dict[str, str]:
    return await _seed_terminal_run(
        factory,
        run_id=run_id,
        output="",
        exit_code=None,
        meta={},
        run_status_override="running",
    )


def _envelope(
    run_id: str,
    result_id: str,
    *,
    message_type: str = MessageType.AGENT_COMPLETED.value,
    output: str = GOOD_OUTPUT,
    error: str | None = None,
    exit_code: int | None = 0,
    artifacts: list[str] | None = None,
    meta: dict[str, Any] | None = None,
    device_id: str = "mac_1",
    task_id: str = "",
) -> WsEnvelope:
    payload: dict[str, Any] = {
        "run_id": run_id,
        "result_id": result_id,
        "output": output,
        "exit_code": exit_code,
        "meta": meta if meta is not None else {"stopped": True},
    }
    if artifacts is not None:
        payload["artifacts"] = artifacts
    if error is not None:
        payload["error"] = error
    return WsEnvelope(
        type=message_type,
        device_id=device_id,
        task_id=task_id or None,
        payload=payload,
    )


def _acks(sock: SinkSocket) -> list[dict[str, Any]]:
    return [m for m in sock.sent if m.get("type") == MessageType.AGENT_RESULT_ACK.value]


def _rejections(sock: SinkSocket) -> list[dict[str, Any]]:
    return [
        m for m in sock.sent if m.get("type") == MessageType.AGENT_RESULT_REJECTED.value
    ]


async def _load_run(
    factory: async_sessionmaker[AsyncSession], run_id: str
) -> AgentRun:
    async with factory() as session:
        run = await session.get(AgentRun, run_id)
    assert run is not None
    return run


async def _receipt_count(factory: async_sessionmaker[AsyncSession]) -> int:
    async with factory() as session:
        rows = (
            await session.scalars(select(AgentResultReceipt).where(
                AgentResultReceipt.result_id.is_not(None)
            ))
        ).all()
    return len(rows)


# ---------------------------------------------------------------- 1. 完全一致


async def test_f6_identical_historical_terminal_is_accepted_acked_without_receipt(
    factory: async_sessionmaker[AsyncSession], sockets: dict[str, SinkSocket]
) -> None:
    info = await _seed_terminal_run(factory, run_id="run_hist_same")
    await _handle_message(
        _envelope("run_hist_same", "rid_hist_same", task_id=info["task_id"]),
        device_id="mac_1",
    )
    # 历史结果已有 durable owner：接受并 ACK，但不新增第二条 Receipt 记录
    assert len(_acks(sockets["mac_1"])) == 1
    assert _acks(sockets["mac_1"])[0]["payload"] == {"result_id": "rid_hist_same"}
    assert _rejections(sockets["mac_1"]) == []
    assert await _receipt_count(factory) == 0
    run = await _load_run(factory, "run_hist_same")
    assert run.status == "completed"
    assert run.output == GOOD_OUTPUT


async def test_f6_identical_historical_terminal_repeat_delivery_is_idempotent(
    factory: async_sessionmaker[AsyncSession], sockets: dict[str, SinkSocket]
) -> None:
    """ACK 丢失后执行器重发：同一新 result_id 仍按历史一致接受并再次 ACK。"""
    info = await _seed_terminal_run(factory, run_id="run_hist_twice")
    envelope = _envelope("run_hist_twice", "rid_hist_twice", task_id=info["task_id"])
    await _handle_message(envelope, device_id="mac_1")
    await _handle_message(envelope, device_id="mac_1")
    assert len(_acks(sockets["mac_1"])) == 2
    assert _rejections(sockets["mac_1"]) == []
    assert await _receipt_count(factory) == 0
    assert len(sockets["mac_1"].sent) == 2


# ---------------------------------------------------------------- 2-6. 字段冲突


@pytest.mark.parametrize(
    ("case", "overrides", "seeded"),
    [
        (
            "output",
            {"output": "被篡改的产出"},
            {},
        ),
        (
            "status",
            {
                "message_type": MessageType.AGENT_FAILED.value,
                "error": "Agent 执行失败",
                "exit_code": 1,
                "output": GOOD_OUTPUT,
            },
            {"status": "completed"},
        ),
        (
            "error",
            {
                "message_type": MessageType.AGENT_FAILED.value,
                "output": "",
                "exit_code": 1,
                "error": "新的错误",
            },
            {"status": "failed", "output": "", "exit_code": 1, "error": "原错误"},
        ),
        (
            "exit_code",
            {"exit_code": 1},
            {},
        ),
        (
            "artifacts",
            {"artifacts": ["b.txt"]},
            {"meta": {"stopped": True, "artifacts": ["a.txt"]}},
        ),
    ],
)
async def test_f6_conflicting_historical_terminal_field_is_rejected(
    factory: async_sessionmaker[AsyncSession],
    sockets: dict[str, SinkSocket],
    case: str,
    overrides: dict[str, Any],
    seeded: dict[str, Any],
) -> None:
    run_id = f"run_hist_conflict_{case}"
    info = await _seed_terminal_run(factory, run_id=run_id, **seeded)
    before = await _load_run(factory, run_id)
    envelope_kwargs: dict[str, Any] = {
        "run_id": run_id,
        "result_id": f"rid_{case}",
        "task_id": info["task_id"],
    }
    envelope_kwargs.update(overrides)
    await _handle_message(_envelope(**envelope_kwargs), device_id="mac_1")

    assert _acks(sockets["mac_1"]) == [], f"{case} 冲突不得 ACK"
    rejections = _rejections(sockets["mac_1"])
    assert len(rejections) == 1, f"{case} 冲突必须发送 agent.result_rejected"
    assert rejections[0]["payload"]["result_id"] == f"rid_{case}"
    assert "历史终态结果" in rejections[0]["payload"]["reason"]
    assert await _receipt_count(factory) == 0

    # 历史终态不得被覆盖
    after = await _load_run(factory, run_id)
    assert after.status == before.status
    assert after.output == before.output
    assert after.error == before.error
    assert after.exit_code == before.exit_code
    assert after.meta == before.meta


async def test_f6_historical_terminal_rejects_wrong_device_even_if_content_matches(
    factory: async_sessionmaker[AsyncSession], sockets: dict[str, SinkSocket]
) -> None:
    """来源设备与指派设备不符：内容一致也照样拒绝（不 ACK、不建回执）。"""
    info = await _seed_terminal_run(factory, run_id="run_hist_device")
    await _handle_message(
        _envelope(
            "run_hist_device",
            "rid_hist_device",
            task_id=info["task_id"],
            device_id="mac_evil",
        ),
        device_id="mac_evil",
    )
    assert _acks(sockets["mac_evil"]) == []
    assert _acks(sockets["mac_1"]) == []
    assert len(_rejections(sockets["mac_evil"])) == 1
    assert "设备" in _rejections(sockets["mac_evil"])[0]["payload"]["reason"]
    assert await _receipt_count(factory) == 0


# ---------------------------------------------------------------- 8/9. 既有幂等


async def test_f6_same_result_id_same_payload_still_idempotent(
    factory: async_sessionmaker[AsyncSession], sockets: dict[str, SinkSocket]
) -> None:
    info = await _seed_open_run(factory, run_id="run_f6_dup")
    envelope = _envelope("run_f6_dup", "rid_f6_dup", task_id=info["task_id"])
    await _handle_message(envelope, device_id="mac_1")
    await _handle_message(envelope, device_id="mac_1")
    assert await _receipt_count(factory) == 1
    async with factory() as session:
        receipt = await session.get(AgentResultReceipt, "rid_f6_dup")
    assert receipt is not None
    assert receipt.duplicate_count == 1
    assert len(_acks(sockets["mac_1"])) == 2
    assert _rejections(sockets["mac_1"]) == []


async def test_f6_same_result_id_different_payload_still_rejected(
    factory: async_sessionmaker[AsyncSession], sockets: dict[str, SinkSocket]
) -> None:
    info = await _seed_open_run(factory, run_id="run_f6_conflict_payload")
    first = _envelope(
        "run_f6_conflict_payload",
        "rid_f6_conflict",
        task_id=info["task_id"],
        output="第一次的产出",
    )
    await _handle_message(first, device_id="mac_1")
    acks_before = len(_acks(sockets["mac_1"]))

    tampered = _envelope(
        "run_f6_conflict_payload",
        "rid_f6_conflict",
        task_id=info["task_id"],
        output="被篡改的产出",
    )
    await _handle_message(tampered, device_id="mac_1")

    async with factory() as session:
        receipt = await session.get(AgentResultReceipt, "rid_f6_conflict")
    assert receipt is not None
    assert receipt.payload["output"] == "第一次的产出"
    assert receipt.duplicate_count == 0
    assert len(_acks(sockets["mac_1"])) == acks_before
    rejections = _rejections(sockets["mac_1"])
    assert len(rejections) == 1
    assert rejections[0]["payload"]["result_id"] == "rid_f6_conflict"
