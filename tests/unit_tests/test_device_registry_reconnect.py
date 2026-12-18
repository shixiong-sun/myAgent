"""设备重连时旧 WebSocket 不得注销新连接。"""

import pytest

from agent.services.registry import DeviceConnection, DeviceRegistry


class _FakeWebSocket:
    def __init__(self) -> None:
        self.closed = False
        self.sent: list[dict[str, object]] = []

    async def send_json(self, data: dict[str, object]) -> None:
        self.sent.append(data)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = True


def _connection(websocket: _FakeWebSocket) -> DeviceConnection:
    return DeviceConnection(
        device_id="mac-1",
        name="Mac",
        hostname="mac-host",
        platform="darwin",
        websocket=websocket,
    )


@pytest.mark.anyio
async def test_old_connection_finally_cannot_unregister_replacement() -> None:
    registry = DeviceRegistry()
    old_socket = _FakeWebSocket()
    new_socket = _FakeWebSocket()
    old = _connection(old_socket)
    new = _connection(new_socket)

    await registry.register(old)
    await registry.register(new)

    assert old_socket.closed is True
    assert registry.get("mac-1") is new
    assert registry.unregister("mac-1", old) is False
    assert registry.get("mac-1") is new
    assert registry.unregister("mac-1", new) is True
    assert registry.get("mac-1") is None
