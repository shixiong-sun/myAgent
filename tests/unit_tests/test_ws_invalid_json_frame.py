"""执行器 WebSocket 消息帧解析回归测试。"""

from __future__ import annotations

import json
import logging
from unittest.mock import AsyncMock

import pytest
from fastapi import WebSocketDisconnect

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


@pytest.mark.anyio
async def test_invalid_json_warning_does_not_echo_raw_frame(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """非法帧只记固定告警文案，不把可能含敏感数据的原始文本写进日志。"""
    websocket = AsyncMock()
    websocket.receive_json.side_effect = json.JSONDecodeError(
        "Expecting value", "SECRET_RAW_PAYLOAD_TOKEN_123", 0
    )

    with caplog.at_level(logging.WARNING, logger="agent.api.routes.ws"):
        assert await _receive_json_frame(websocket) is None

    assert "收到非 JSON WebSocket 文本帧，忽略" in caplog.text
    assert "SECRET_RAW_PAYLOAD_TOKEN_123" not in caplog.text


@pytest.mark.anyio
async def test_websocket_disconnect_is_not_swallowed() -> None:
    """正常断开必须继续向上抛，交给外层清理注册表。"""
    websocket = AsyncMock()
    websocket.receive_json.side_effect = WebSocketDisconnect(code=1000)

    with pytest.raises(WebSocketDisconnect):
        await _receive_json_frame(websocket)


@pytest.mark.anyio
async def test_unexpected_exception_is_not_swallowed() -> None:
    """只捕获 JSONDecodeError，其它异常不得被吞掉。"""
    websocket = AsyncMock()
    websocket.receive_json.side_effect = RuntimeError("boom")

    with pytest.raises(RuntimeError):
        await _receive_json_frame(websocket)
