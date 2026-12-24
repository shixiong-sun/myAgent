"""ExecutorClient 未知下行消息类型 DEBUG 日志脱敏单元测试（真实调用 _on_message）。"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import pytest

from agent.executor.client import ExecutorClient

FIXED_LOG = "收到未知类型的云端消息，忽略"
SECRET = "UNKNOWN_TYPE_SECRET_31a7"
TOKEN = "UNKNOWN_TYPE_TOKEN_42b8"
API_KEY = "UNKNOWN_TYPE_API_KEY_53c9"
PAYLOAD_SECRET = "UNKNOWN_TYPE_PAYLOAD_SECRET_64d0"
INJECTION = "UNKNOWN_TYPE_INJECTION_75e1"
ALL_MARKERS = [SECRET, TOKEN, API_KEY, PAYLOAD_SECRET, INJECTION]

LONG_TYPE = "X" * 5000 + INJECTION


def _run_unknown_message(raw: str, caplog: pytest.LogCaptureFixture) -> str:
    client = object.__new__(ExecutorClient)
    with caplog.at_level(logging.DEBUG, logger="agent.executor.client"):
        asyncio.run(client._on_message(None, raw))
    records = [r for r in caplog.records if r.name == "agent.executor.client"]
    assert len(records) == 1, f"未知消息应只产生一条固定日志，实际：{[r.getMessage() for r in records]}"
    assert records[0].getMessage() == FIXED_LOG
    assert records[0].levelno == logging.DEBUG
    return records[0].getMessage()


def _assert_clean(message: str, caplog: pytest.LogCaptureFixture, extra_forbidden: tuple[str, ...] = ()) -> None:
    assert message == FIXED_LOG
    assert "未处理的下行消息" not in caplog.text
    for marker in ALL_MARKERS:
        assert marker not in caplog.text, f"日志泄漏标记 {marker!r}: {caplog.text}"
    for forbidden in extra_forbidden:
        assert forbidden not in caplog.text, f"日志泄漏外部输入 {forbidden!r}: {caplog.text}"
    assert "\n" not in message and "\r" not in message and "\x00" not in message


def test_plain_unknown_string_type(caplog: pytest.LogCaptureFixture) -> None:
    message = _run_unknown_message(
        json.dumps({"type": "agent.some_unknown_type", "payload": {"x": 1}}), caplog
    )
    _assert_clean(message, caplog, ("agent.some_unknown_type", "some_unknown_type"))


def test_unknown_type_with_fake_token(caplog: pytest.LogCaptureFixture) -> None:
    raw_type = f"agent.{TOKEN}"
    message = _run_unknown_message(
        json.dumps({"type": raw_type, "payload": {}}), caplog
    )
    _assert_clean(message, caplog, (raw_type, "agent." + TOKEN))


def test_unknown_type_with_newline_carriage_return_control_chars(
    caplog: pytest.LogCaptureFixture,
) -> None:
    raw_type = f"evil\nFAKE LOG LINE\r\n2026-12-24 INFO injected\x00\x1b[31m{INJECTION}"
    message = _run_unknown_message(
        json.dumps({"type": raw_type, "payload": {}}), caplog
    )
    _assert_clean(
        message,
        caplog,
        ("evil", "FAKE LOG LINE", "2026-12-24 INFO injected", "\x1b[31m"),
    )
    assert "FAKE LOG LINE" not in caplog.text


def test_unknown_type_overlong_string(caplog: pytest.LogCaptureFixture) -> None:
    message = _run_unknown_message(
        json.dumps({"type": LONG_TYPE, "payload": {}}), caplog
    )
    _assert_clean(message, caplog, ("X" * 64, INJECTION))
    assert len(caplog.text) < 500


def test_unknown_type_is_dict(caplog: pytest.LogCaptureFixture) -> None:
    raw_type = {"token": TOKEN, "api_key": API_KEY, "nested": {"k": SECRET}}
    message = _run_unknown_message(
        json.dumps({"type": raw_type, "payload": {"p": PAYLOAD_SECRET}}), caplog
    )
    _assert_clean(message, caplog, ("token", "api_key", "nested", "{", "}"))


def test_unknown_type_is_list(caplog: pytest.LogCaptureFixture) -> None:
    raw_type = [SECRET, TOKEN, [API_KEY]]
    message = _run_unknown_message(
        json.dumps({"type": raw_type, "payload": {"p": PAYLOAD_SECRET}}), caplog
    )
    _assert_clean(message, caplog, ("[", "]", "nested"))


def test_unknown_type_is_null(caplog: pytest.LogCaptureFixture) -> None:
    message = _run_unknown_message(
        json.dumps({"type": None, "payload": {"p": PAYLOAD_SECRET}}), caplog
    )
    _assert_clean(message, caplog, ("None", "null"))


def test_unknown_message_with_sensitive_payload(caplog: pytest.LogCaptureFixture) -> None:
    raw_type = f"agent.{SECRET}"
    envelope: dict[str, Any] = {
        "type": raw_type,
        "payload": {
            "token": TOKEN,
            "api_key": API_KEY,
            "content": PAYLOAD_SECRET,
            "injected": f"line1\nFAKE {INJECTION}\r\nAuthorization: Bearer {TOKEN}",
        },
    }
    message = _run_unknown_message(json.dumps(envelope), caplog)
    _assert_clean(
        message,
        caplog,
        (
            raw_type,
            "token",
            "api_key",
            "content",
            "injected",
            "Authorization",
            "Bearer",
            "FAKE",
        ),
    )


def test_non_object_top_level_json_frame_is_ignored(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """合法 JSON 但顶层不是对象：忽略该帧，不让消息循环抛 AttributeError。"""
    cases = [
        ("[]", "list"),
        ("null", "NoneType"),
        ("42", "int"),
        ('"TOP_LEVEL_SECRET_MARKER"', "str"),
    ]
    client = object.__new__(ExecutorClient)
    for raw, expected_type in cases:
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="agent.executor.client"):
            asyncio.run(client._on_message(None, raw))
        records = [
            record for record in caplog.records
            if record.name == "agent.executor.client"
        ]
        assert len(records) == 1
        assert records[0].getMessage() == (
            f"收到非对象格式的云端消息，忽略（类型：{expected_type}）"
        )
    assert "TOP_LEVEL_SECRET_MARKER" not in caplog.text


def test_non_object_payload_is_ignored_without_logging_payload(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """payload 不是对象时安全忽略，不让后续 payload.get() 崩溃或泄漏内容。"""
    secret = "MALFORMED_PAYLOAD_SECRET_MARKER"
    raw = json.dumps({"type": "agent.cancel", "payload": [secret]})
    client = object.__new__(ExecutorClient)
    with caplog.at_level(logging.WARNING, logger="agent.executor.client"):
        asyncio.run(client._on_message(None, raw))
    records = [
        record for record in caplog.records
        if record.name == "agent.executor.client"
    ]
    assert len(records) == 1
    assert records[0].getMessage() == "收到载荷格式错误的云端消息，忽略（类型：list）"
    assert secret not in caplog.text
