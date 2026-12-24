"""真实 WebSocket 集成：未知下行消息类型被忽略且 DEBUG 日志只记固定文案。

真实本地 TCP WebSocket 服务端（websockets.serve）+ 真实 ExecutorClient + 真实帧收发。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from websockets.asyncio.server import serve

from agent.config.settings import get_settings
from agent.executor.client import ExecutorClient

DEVICE_ID = "exec_unknown_msg_itest"
FIXED_LOG = "收到未知类型的云端消息，忽略"
SECRET = "UNKNOWN_TYPE_SECRET_31a7"
TOKEN = "UNKNOWN_TYPE_TOKEN_42b8"
API_KEY = "UNKNOWN_TYPE_API_KEY_53c9"
PAYLOAD_SECRET = "UNKNOWN_TYPE_PAYLOAD_SECRET_64d0"
INJECTION = "UNKNOWN_TYPE_INJECTION_75e1"
ALL_MARKERS = [SECRET, TOKEN, API_KEY, PAYLOAD_SECRET, INJECTION]

# JSON 合法但顶层/载荷形状错误：客户端必须忽略帧并保持 WebSocket 消息循环存活。
MALFORMED_TOP_LEVEL_FRAMES: list[str] = [
    "[]",
    "null",
    "42",
    json.dumps("TOP_LEVEL_SECRET_MARKER"),
    json.dumps({"type": "agent.cancel", "payload": ["MALFORMED_PAYLOAD_SECRET_MARKER"]}),
]

# 7 条可解析但类型未知/畸形的消息：未知字符串、伪造 Token、敏感 payload、换行控制字符、dict/list/null
UNKNOWN_FRAMES: list[str] = [
    json.dumps({"type": "agent.unknown_plain_type", "payload": {"x": 1}}),
    json.dumps({"type": f"agent.{TOKEN}", "payload": {}}),
    json.dumps(
        {
            "type": f"agent.{SECRET}",
            "payload": {
                "token": TOKEN,
                "api_key": API_KEY,
                "content": PAYLOAD_SECRET,
            },
        }
    ),
    json.dumps(
        {
            "type": f"evil\nFAKE LOG LINE\r\n2026 INFO injected\x00\x1b[31m{INJECTION}",
            "payload": {},
        }
    ),
    json.dumps(
        {
            "type": {"token": TOKEN, "api_key": API_KEY},
            "payload": {"x": PAYLOAD_SECRET},
        }
    ),
    json.dumps({"type": [SECRET, API_KEY], "payload": {}}),
    json.dumps({"type": None, "payload": {"x": INJECTION}}),
]


class _ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


@asynccontextmanager
async def _local_server(handler: Any) -> AsyncIterator[tuple[int, list[BaseException]]]:
    errors: list[BaseException] = []

    async def wrapped(websocket: Any) -> None:
        try:
            await handler(websocket)
        except BaseException as exc:  # noqa: BLE001 - 收集后由测试断言失败
            errors.append(exc)
            raise

    async with serve(wrapped, "127.0.0.1", 0) as server:
        yield server.sockets[0].getsockname()[1], errors


@pytest.mark.anyio
async def test_unknown_message_types_logged_with_fixed_text_and_connection_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EXECUTOR_IDEMPOTENCY_DB", str(tmp_path / "idem.db"))
    get_settings.cache_clear()

    client_logger = logging.getLogger("agent.executor.client")
    handler = _ListHandler()
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
    old_level = client_logger.level
    client_logger.setLevel(logging.DEBUG)
    client_logger.addHandler(handler)

    loop = asyncio.get_running_loop()
    loop_errors: list[dict[str, Any]] = []
    old_exc_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: loop_errors.append(context))

    server_events: list[str] = []
    register_count = 0
    replies: list[dict[str, Any]] = []

    async def server_handler(websocket: Any) -> None:
        nonlocal register_count
        raw = await asyncio.wait_for(websocket.recv(), timeout=10)
        register_msg = json.loads(raw)
        server_events.append(f"recv:{register_msg.get('type')}")
        assert register_msg.get("type") == "device.register"
        assert register_msg.get("payload", {}).get("device_id") == DEVICE_ID
        register_count += 1

        await websocket.send(
            json.dumps(
                {
                    "message_id": "msg_reg_ok",
                    "type": "device.registered",
                    "timestamp": "2026-12-24T23:30:00+08:00",
                    "device_id": DEVICE_ID,
                    "payload": {"device_id": DEVICE_ID},
                }
            )
        )
        server_events.append("sent:device.registered")

        # 连续发送 7 条未知/畸形类型消息（均为合法 JSON，可被现有协议解析）
        for index, frame in enumerate(UNKNOWN_FRAMES):
            await websocket.send(frame)
            server_events.append(f"sent:unknown#{index + 1}")
        for index, frame in enumerate(MALFORMED_TOP_LEVEL_FRAMES):
            await websocket.send(frame)
            server_events.append(f"sent:malformed#{index + 1}")
        await asyncio.sleep(0.4)

        # 随后发送合法 agent.cancel，必须收到真实 agent.cancelled 回执（连接仍存活、循环仍工作）
        await websocket.send(
            json.dumps(
                {
                    "message_id": "msg_cancel",
                    "type": "agent.cancel",
                    "timestamp": "2026-12-24T23:30:01+08:00",
                    "device_id": DEVICE_ID,
                    "task_id": "task_unknown_msg_probe",
                    "payload": {"run_id": "run_unknown_msg_probe"},
                }
            )
        )
        server_events.append("sent:agent.cancel")
        reply = json.loads(await asyncio.wait_for(websocket.recv(), timeout=10))
        replies.append(reply)
        server_events.append(f"recv:{reply.get('type')}")

        await websocket.close()
        server_events.append("server_closed")

    async with _local_server(server_handler) as (port, server_errors):
        url = f"ws://127.0.0.1:{port}/ws/executor"
        client = ExecutorClient(
            url=url, token="e2e_device_token", device_id=DEVICE_ID, name="unknown-msg-itest"
        )
        baseline_tasks = {t for t in asyncio.all_tasks() if t is not asyncio.current_task()}
        try:
            await asyncio.wait_for(client._connect_once(), timeout=20)
            await asyncio.sleep(0.05)
            leftover = [
                t
                for t in asyncio.all_tasks()
                if t is not asyncio.current_task()
                and t not in baseline_tasks
                and not t.done()
            ]
        finally:
            client_logger.removeHandler(handler)
            client_logger.setLevel(old_level)
            loop.set_exception_handler(old_exc_handler)
            get_settings.cache_clear()

    assert server_errors == [], server_errors
    assert register_count == 1
    assert server_events[0] == "recv:device.register"
    assert all(f"sent:unknown#{i}" in server_events for i in range(1, len(UNKNOWN_FRAMES) + 1))
    assert "recv:agent.cancelled" in server_events
    assert len(replies) == 1, replies
    assert replies[0].get("type") == "agent.cancelled"
    assert replies[0]["payload"] == {"run_id": "run_unknown_msg_probe", "stopped": False}

    assert client._registered is False
    assert client._log_flush_task is None
    assert leftover == [], f"残留未清理任务: {leftover}"
    assert loop_errors == [], f"事件循环未处理异常: {loop_errors}"

    # 客户端完整日志：仅固定文案（每条未知消息一条 DEBUG），无任何外部输入/标记/注入行
    dump_path = os.environ.get("EXECUTOR_CLIENT_LOG_DUMP")
    if dump_path:
        Path(dump_path).write_text(handler.text + "\n", encoding="utf-8")
    assert handler.text.count(FIXED_LOG) == len(UNKNOWN_FRAMES), handler.text
    debug_lines = [line for line in handler.lines if "DEBUG" in line]
    assert len(debug_lines) == len(UNKNOWN_FRAMES)
    assert all(line.endswith(FIXED_LOG) for line in debug_lines)
    warning_lines = [line for line in handler.lines if "WARNING" in line]
    assert len(warning_lines) == len(MALFORMED_TOP_LEVEL_FRAMES), handler.text
    assert all(
        "收到非对象格式的云端消息，忽略" in line
        or "收到载荷格式错误的云端消息，忽略" in line
        for line in warning_lines
    ), handler.text
    # 预期日志仅：连接/注册 INFO、未知消息 DEBUG、畸形 JSON 形状 WARNING。
    assert len(handler.lines) == (
        2 + len(UNKNOWN_FRAMES) + len(MALFORMED_TOP_LEVEL_FRAMES)
    ), handler.text
    assert "未处理的下行消息" not in handler.text
    for forbidden in (
        *ALL_MARKERS,
        "agent.unknown_plain_type",
        "unknown_plain_type",
        "FAKE LOG LINE",
        "2026 INFO injected",
        "\x1b[31m",
        "Authorization",
        "api_key",
        "token",
        "content",
        "Traceback",
        "UnicodeDecodeError",
    ):
        assert forbidden not in handler.text, f"客户端日志泄漏了 {forbidden!r}\n{handler.text}"
    assert all("\x00" not in line and "\r" not in line for line in handler.lines)
