"""执行器客户端：非 UTF-8 二进制帧必须被安全忽略（固定文案+异常类型，不泄漏原始 bytes）。"""

from __future__ import annotations

import asyncio
import json
import logging

import pytest

from agent.executor.client import ExecutorClient

FRAME_SECRET = "NONUTF8_FRAME_SECRET_91a2"
PAYLOAD_SECRET = "NONUTF8_PAYLOAD_SECRET_72b4"
FIXED_WARNING = "收到非 UTF-8 编码的云端消息，忽略（错误类型：UnicodeDecodeError）"

# 非法 UTF-8 起始字节 → json.loads(bytes) 在解码阶段直接抛 UnicodeDecodeError
NON_UTF8_FRAMES = [
    b'\xff{"type":"agent.run","token":"' + FRAME_SECRET.encode() + b'"}',
    b'\xff{"payload":"' + PAYLOAD_SECRET.encode() + b'","note":"' + FRAME_SECRET.encode() + b'"}',
]


@pytest.mark.parametrize("raw", NON_UTF8_FRAMES, ids=["frame_token_marker", "payload_marker"])
def test_non_utf8_bytes_frame_is_ignored_and_log_redacted(
    raw: bytes,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # 先证明输入确实会触发 UnicodeDecodeError（而非 JSONDecodeError）
    with pytest.raises(UnicodeDecodeError):
        json.loads(raw)

    client = object.__new__(ExecutorClient)

    with caplog.at_level(logging.WARNING):
        asyncio.run(client._on_message(None, raw))

    assert FIXED_WARNING in caplog.text
    for forbidden in (
        FRAME_SECRET,
        PAYLOAD_SECRET,
        "input_value",
        "errors.pydantic.dev",
        "codec",
        "can't decode",
        "byte 0x",
        "Traceback",
        "token",
        "payload",
        "agent.run",
    ):
        assert forbidden not in caplog.text, f"日志泄漏了 {forbidden!r}：{caplog.text}"


def test_valid_json_str_and_bytes_still_use_normal_parsing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """合法 JSON 字符串与合法 JSON bytes 的原有处理不受影响（不会误报非 UTF-8/解析失败）。"""
    client = object.__new__(ExecutorClient)
    frames: list[str | bytes] = [
        json.dumps({"type": "some.unknown.type", "payload": {"note": "plain"}}),
        json.dumps({"type": "some.unknown.type", "payload": {"note": "plain"}}).encode(),
    ]

    with caplog.at_level(logging.DEBUG):
        for frame in frames:
            asyncio.run(client._on_message(None, frame))

    assert "收到非 UTF-8 编码的云端消息" not in caplog.text
    assert "收到无法解析的云端消息" not in caplog.text
    # O2 未知消息日志脱敏后：只记录固定文案，不再把外部 message_type 写进日志
    assert caplog.text.count("收到未知类型的云端消息，忽略") == 2
    assert "未处理的下行消息" not in caplog.text
    assert "some.unknown.type" not in caplog.text


def test_unexpected_exception_is_not_swallowed(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """不得捕获宽泛 Exception 掩盖其他程序错误。"""
    import agent.executor.client as client_module

    def broken_loads(_raw: str | bytes) -> object:
        raise ValueError("unexpected program error")

    monkeypatch.setattr(client_module.json, "loads", broken_loads)
    client = object.__new__(ExecutorClient)

    with caplog.at_level(logging.WARNING), pytest.raises(ValueError, match="unexpected program error"):
        asyncio.run(client._on_message(None, "{}"))

    assert "收到非 UTF-8 编码的云端消息" not in caplog.text
    assert "收到无法解析的云端消息" not in caplog.text
