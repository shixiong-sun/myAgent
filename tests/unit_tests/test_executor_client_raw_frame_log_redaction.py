from __future__ import annotations

import asyncio
import json
import logging

import pytest

from agent.executor.client import ExecutorClient

MALFORMED_TEXT_FRAME = (
    '{"type":"agent.run","token":"EXECUTOR_FRAME_SECRET_7d31",'
    '"payload":{"note":"EXECUTOR_PAYLOAD_SECRET_4a92"'
)
MALFORMED_BYTES_FRAME = (
    b'{"type":"agent.run","token":"EXECUTOR_FRAME_SECRET_7d31",'
    b'"payload":{"note":"EXECUTOR_BYTES_SECRET_8c13"'
)


@pytest.mark.parametrize(
    "raw",
    [MALFORMED_TEXT_FRAME, MALFORMED_BYTES_FRAME],
    ids=["str", "bytes"],
)
def test_malformed_downstream_frame_log_does_not_include_raw_payload(
    raw: str | bytes,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # 先证明测试输入确实是非法 JSON（否则不会走 JSONDecodeError 日志分支）
    with pytest.raises(json.JSONDecodeError):
        json.loads(raw)

    client = object.__new__(ExecutorClient)

    with caplog.at_level(logging.WARNING):
        asyncio.run(client._on_message(None, raw))

    assert "收到无法解析的云端消息，忽略（错误类型：JSONDecodeError）" in caplog.text
    for forbidden in (
        "EXECUTOR_FRAME_SECRET_7d31",
        "EXECUTOR_PAYLOAD_SECRET_4a92",
        "EXECUTOR_BYTES_SECRET_8c13",
        "input_value",
        "errors.pydantic.dev",
        "sensitive",
        "token",
        "payload",
    ):
        assert forbidden not in caplog.text, f"日志泄漏了 {forbidden!r}"
