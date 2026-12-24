from __future__ import annotations

import asyncio
import logging

import pytest

from agent.executor.client import ExecutorClient


@pytest.mark.parametrize(
    "raw",
    [
        '{"type":"unknown","token":"EXECUTOR_FRAME_SECRET_7d31","payload":"sensitive"}',
        b'{"type":"unknown","token":"EXECUTOR_FRAME_SECRET_7d31","payload":"sensitive"}',
    ],
)
def test_malformed_downstream_frame_log_does_not_include_raw_payload(
    raw: str | bytes,
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = object.__new__(ExecutorClient)

    with caplog.at_level(logging.WARNING):
        asyncio.run(client._on_message(None, raw))

    assert "收到无法解析的云端消息，忽略" in caplog.text
    assert "JSONDecodeError" in caplog.text
    assert "EXECUTOR_FRAME_SECRET_7d31" not in caplog.text
    assert "sensitive" not in caplog.text
    assert "token" not in caplog.text
