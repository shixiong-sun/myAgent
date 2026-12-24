"""执行器 WebSocket 消息帧解析回归测试。"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from agent.api.routes.ws import _receive_json_frame


@pytest.mark.anyio
async def test_invalid_json_frame_is_ignored() -> None:
    websocket = AsyncMock()
    websocket.receive_json.side_effect = json.JSONDecodeError("invalid", "{", 0)

    assert await _receive_json_frame(websocket) is None
    websocket.receive_json.assert_awaited_once_with()


@pytest.mark.anyio
async def test_valid_json_frame_is_returned_unchanged() -> None:
    frame = {"type": "device.heartbeat", "payload": {"seq": 3}}
    websocket = AsyncMock()
    websocket.receive_json.return_value = frame

    assert await _receive_json_frame(websocket) == frame
    websocket.receive_json.assert_awaited_once_with()
