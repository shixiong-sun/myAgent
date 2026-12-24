"""WebSocket 网关日志脱敏单元测试（未知/非法消息不得把输入值或异常文本写进日志）。"""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import WebSocketDisconnect
from pydantic import ValidationError

from agent.api.routes import ws as ws_module

SECRET_MARKER = "UNKNOWN_TYPE_SECRET_TOKEN_9f3a"


def _unknown_type_error() -> ValidationError:
    with pytest.raises(ValidationError) as exc_info:
        ws_module.WsEnvelope.parse(
            {"type": f"agent.{SECRET_MARKER}", "payload": {"x": SECRET_MARKER}}
        )
    return exc_info.value


def _payload_type_error() -> ValidationError:
    with pytest.raises(ValidationError) as exc_info:
        ws_module.WsEnvelope.model_validate(
            {"type": "agent.log", "payload": SECRET_MARKER}
        )
    return exc_info.value


def test_unknown_type_validation_error_log_redacted(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A/B/C/D：未知消息类型触发校验异常时，日志只有固定文案+异常类型，不含输入。"""
    exc = _unknown_type_error()
    # 先证明异常字符串本身确实带敏感内容，否则该测试没有意义
    assert SECRET_MARKER in str(exc)

    with caplog.at_level(logging.WARNING, logger="agent.api.routes.ws"):
        ws_module._warn_malformed_envelope(exc)

    assert "收到无法解析的 WebSocket 消息，忽略（错误类型：ValidationError）" in caplog.text
    assert SECRET_MARKER not in caplog.text
    assert "input_value" not in caplog.text
    assert "payload" not in caplog.text
    assert "Unable to extract" not in caplog.text


def test_payload_validation_error_marker_not_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """B：payload 字段里的伪造敏感标记不能进日志。"""
    exc = _payload_type_error()
    assert SECRET_MARKER in str(exc)

    with caplog.at_level(logging.WARNING, logger="agent.api.routes.ws"):
        ws_module._warn_malformed_envelope(exc)

    assert "错误类型：ValidationError" in caplog.text
    assert SECRET_MARKER not in caplog.text
    assert "input_value" not in caplog.text


def test_exception_message_text_not_logged(caplog: pytest.LogCaptureFixture) -> None:
    """任意异常对象字符串内容都不进日志，只保留异常类型。"""
    exc = RuntimeError(f"boom {SECRET_MARKER}")

    with caplog.at_level(logging.WARNING, logger="agent.api.routes.ws"):
        ws_module._warn_malformed_envelope(exc)

    assert "错误类型：RuntimeError" in caplog.text
    assert SECRET_MARKER not in caplog.text
    assert "boom" not in caplog.text


def test_invalid_registration_warning_redacts_input(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """注册消息校验失败同样只记类型，不记 payload 原值。"""
    with pytest.raises(ValidationError) as exc_info:
        ws_module.DeviceRegisterPayload.model_validate(
            {"device_id": "d1", "capabilities": SECRET_MARKER}
        )
    exc = exc_info.value
    assert SECRET_MARKER in str(exc)

    with caplog.at_level(logging.WARNING, logger="agent.api.routes.ws"):
        ws_module._warn_invalid_registration(exc)

    assert "注册消息不符合协议，拒绝连接（错误类型：ValidationError）" in caplog.text
    assert SECRET_MARKER not in caplog.text
    assert "input_value" not in caplog.text


class _FakeSession:
    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *args: object) -> bool:
        return False


class _FakeTaskService:
    offline_calls: list[str] = []

    def __init__(self, session: Any) -> None:
        self.session = session

    async def set_device_offline(self, device_id: str) -> None:
        type(self).offline_calls.append(device_id)


def _prepare_gateway(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    from agent.config.settings import get_settings
    from agent.services.registry import registry

    monkeypatch.setenv("DEVICE_TOKEN", "")
    get_settings.cache_clear()
    monkeypatch.setattr(ws_module, "_persist_device", AsyncMock())
    monkeypatch.setattr(ws_module, "_cancel_orphan_runs", AsyncMock())
    monkeypatch.setattr(ws_module, "_refresh_host_agents", AsyncMock())
    monkeypatch.setattr(
        ws_module, "get_session_factory", lambda: (lambda: _FakeSession())
    )
    _FakeTaskService.offline_calls = []
    monkeypatch.setattr(ws_module, "TaskService", _FakeTaskService)
    websocket = AsyncMock()
    websocket.accept = AsyncMock()
    websocket.close = AsyncMock()
    websocket.send_json = AsyncMock()
    register_frame = {
        "type": "device.register",
        "payload": {"device_id": "dev_unit", "token": ""},
    }
    return {
        "websocket": websocket,
        "register_frame": register_frame,
        "registry": registry,
    }


@pytest.mark.anyio
async def test_gateway_normal_disconnect_still_cleans_up(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """E：WebSocketDisconnect 仍按原逻辑断开日志+清理注册表+下线落库，不落入异常分支。"""
    setup = _prepare_gateway(monkeypatch)
    websocket = setup["websocket"]
    websocket.receive_json.side_effect = [
        setup["register_frame"],
        WebSocketDisconnect(code=1000),
    ]

    with caplog.at_level(logging.INFO, logger="agent.api.routes.ws"):
        await ws_module.executor_gateway(websocket)

    assert "执行器断开：dev_unit" in caplog.text
    assert "执行器连接异常" not in caplog.text
    assert setup["registry"].get("dev_unit") is None
    assert _FakeTaskService.offline_calls == ["dev_unit"]


@pytest.mark.anyio
async def test_gateway_unexpected_exception_redacted_and_cleans_up(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """F：其他非预期异常仍走异常处理（清理/下线），但日志只记录异常类型与栈帧。"""
    setup = _prepare_gateway(monkeypatch)
    websocket = setup["websocket"]
    secret = "UNEXPECTED_EXCEPTION_SECRET_TOKEN_5c7e"
    websocket.receive_json.side_effect = [
        setup["register_frame"],
        RuntimeError(secret),
    ]

    with caplog.at_level(logging.INFO, logger="agent.api.routes.ws"):
        await ws_module.executor_gateway(websocket)

    assert "执行器连接异常（错误类型：RuntimeError）" in caplog.text
    assert secret not in caplog.text
    assert "RuntimeError:" not in caplog.text
    assert setup["registry"].get("dev_unit") is None
    assert _FakeTaskService.offline_calls == ["dev_unit"]
