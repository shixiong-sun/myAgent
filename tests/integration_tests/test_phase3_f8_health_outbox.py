"""F8 独立验收（/health 侧）：Outbox 汇总与「不可用 vs 零积压」区分。

验收点（对应任务书 F8 的 3–8 项）：
    3. 云端 DeviceConnection 正确更新指标（心跳路径）；
    4. `/health` 显示总待确认数；
    5. `/health` 显示死信数；
    6. `/health` 显示最老待确认年龄；
    7. `/health` 显示每台设备的指标；
    8. 旧执行端未上报指标时必须显示 unavailable，不能伪装成零积压。

用真实 FastAPI 应用（ASGITransport）+ 独立临时 SQLite，不 mock `/health`。
"""

from __future__ import annotations

from typing import Any

import pytest

pytestmark = pytest.mark.anyio


class _Sock:
    """在线设备的占位 WebSocket（/health 只读注册表，不发包）。"""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_json(self, data: dict[str, Any]) -> None:
        self.sent.append(data)


def _register_device(
    device_id: str,
    *,
    stats: dict[str, Any] | None = None,
    available_flag: bool | None = None,
) -> None:
    from agent.services.registry import DeviceConnection, registry

    connection = DeviceConnection(
        device_id=device_id,
        name=device_id,
        hostname=device_id,
        platform="macOS",
        websocket=_Sock(),
        agent_ids=["claude_code"],
    )
    if stats is not None:
        connection.result_outbox_stats = {"available": available_flag, **stats} if available_flag is not None else dict(stats)
    registry._devices[device_id] = connection


def _cleanup(*device_ids: str) -> None:
    from agent.services.registry import registry

    for device_id in device_ids:
        registry._devices.pop(device_id, None)


async def test_f8_health_legacy_executor_is_unavailable_not_zero_backlog(client) -> None:
    _register_device("legacy_mac")
    try:
        response = await client.get("/health")
        assert response.status_code == 200
        outbox = response.json()["agent_result_outbox"]
        assert outbox["unavailable_devices"] == 1
        assert outbox["reported_devices"] == 0
        # 不能伪装成零积压：未上报设备不进 devices 列表，且没有「0 积压」假象
        assert outbox["devices"] == []
        assert outbox["pending_results"] == 0
        assert outbox["dead_letter_results"] == 0
        assert outbox["oldest_pending_age_seconds"] is None
    finally:
        _cleanup("legacy_mac")


async def test_f8_health_reports_totals_and_per_device_metrics(client) -> None:
    _register_device(
        "mac_a",
        stats={
            "available": True,
            "pending_results": 2,
            "dead_letter_results": 1,
            "delivery_attempts": 5,
            "oldest_pending_age_seconds": 30.0,
        },
    )
    _register_device(
        "mac_b",
        stats={
            "available": True,
            "pending_results": 4,
            "dead_letter_results": 0,
            "delivery_attempts": 9,
            "oldest_pending_age_seconds": 120.0,
        },
    )
    try:
        response = await client.get("/health")
        outbox = response.json()["agent_result_outbox"]
        assert outbox["reported_devices"] == 2
        assert outbox["unavailable_devices"] == 0
        assert outbox["pending_results"] == 6
        assert outbox["dead_letter_results"] == 1
        assert outbox["delivery_attempts"] == 14
        assert outbox["oldest_pending_age_seconds"] == 120.0
        by_id = {item["device_id"]: item for item in outbox["devices"]}
        assert set(by_id) == {"mac_a", "mac_b"}
        assert by_id["mac_a"]["pending_results"] == 2
        assert by_id["mac_a"]["dead_letter_results"] == 1
        assert by_id["mac_b"]["oldest_pending_age_seconds"] == 120.0
    finally:
        _cleanup("mac_a", "mac_b")


async def test_f8_health_treats_available_false_as_unavailable(client) -> None:
    _register_device(
        "mac_broken",
        stats={
            "available": False,
            "pending_results": 0,
            "dead_letter_results": 0,
            "delivery_attempts": 0,
            "oldest_pending_age_seconds": None,
        },
    )
    try:
        outbox = (await client.get("/health")).json()["agent_result_outbox"]
        assert outbox["unavailable_devices"] == 1
        assert outbox["reported_devices"] == 0
        assert outbox["devices"] == []
    finally:
        _cleanup("mac_broken")


async def test_f8_heartbeat_updates_health_metrics_live(client) -> None:
    from agent.api.routes.ws import _handle_message
    from agent.schemas.enums import MessageType
    from agent.schemas.messages import WsEnvelope

    _register_device("mac_hb")
    try:
        before = (await client.get("/health")).json()["agent_result_outbox"]
        assert before["unavailable_devices"] == 1

        await _handle_message(
            WsEnvelope(
                type=MessageType.DEVICE_HEARTBEAT.value,
                device_id="mac_hb",
                payload={
                    "result_outbox_stats": {
                        "available": True,
                        "pending_results": 7,
                        "dead_letter_results": 2,
                        "delivery_attempts": 11,
                        "oldest_pending_age_seconds": 45.0,
                    }
                },
            ),
            device_id="mac_hb",
        )
        after = (await client.get("/health")).json()["agent_result_outbox"]
        assert after["unavailable_devices"] == 0
        assert after["reported_devices"] == 1
        assert after["pending_results"] == 7
        assert after["dead_letter_results"] == 2
        assert after["delivery_attempts"] == 11
        assert after["oldest_pending_age_seconds"] == 45.0
        assert after["devices"][0]["device_id"] == "mac_hb"
    finally:
        _cleanup("mac_hb")


async def test_f8_health_mixes_reported_and_unavailable_devices(client) -> None:
    _register_device("mac_legacy")
    _register_device(
        "mac_new",
        stats={
            "available": True,
            "pending_results": 1,
            "dead_letter_results": 0,
            "delivery_attempts": 2,
            "oldest_pending_age_seconds": 3.0,
        },
    )
    try:
        outbox = (await client.get("/health")).json()["agent_result_outbox"]
        assert outbox["reported_devices"] == 1
        assert outbox["unavailable_devices"] == 1
        assert outbox["pending_results"] == 1
        assert [d["device_id"] for d in outbox["devices"]] == ["mac_new"]
    finally:
        _cleanup("mac_legacy", "mac_new")
