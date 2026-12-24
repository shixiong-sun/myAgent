"""真实 WebSocket 集成：ExecutorClient 收到非 UTF-8 二进制帧后保持连接并继续处理合法消息。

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

DEVICE_ID = "exec_nonutf8_itest_dev"
FRAME_SECRET = "NONUTF8_FRAME_SECRET_91a2"
PAYLOAD_SECRET = "NONUTF8_PAYLOAD_SECRET_72b4"
FIXED_WARNING = "收到非 UTF-8 编码的云端消息，忽略（错误类型：UnicodeDecodeError）"

# utf-16-le BOM + 非法内容 → json.loads(bytes) 抛 UnicodeDecodeError；内嵌两个伪造敏感标记
NON_UTF8_FRAME = (
    b"\xff\xfe\x00\n"
    + b'{"type":"agent.run","token":"'
    + FRAME_SECRET.encode()
    + b'","payload":{"note":"'
    + PAYLOAD_SECRET.encode()
    + b'"}}'
)


class _ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


@asynccontextmanager
async def _local_server(
    handler: Any,
) -> AsyncIterator[tuple[int, list[BaseException]]]:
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
async def test_non_utf8_binary_frame_keeps_connection_and_later_messages_processed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(UnicodeDecodeError):
        json.loads(NON_UTF8_FRAME)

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
    client_replies: list[dict[str, Any]] = []
    register_count = 0

    async def server_handler(websocket: Any) -> None:
        nonlocal register_count
        # 1-3. 等待真实 ExecutorClient 注册并确认 device.register
        raw = await asyncio.wait_for(websocket.recv(), timeout=10)
        msg = json.loads(raw)
        server_events.append(f"recv:{msg.get('type')}")
        assert msg.get("type") == "device.register"
        assert msg.get("payload", {}).get("device_id") == DEVICE_ID
        register_count += 1

        await websocket.send(
            json.dumps(
                {
                    "message_id": "msg_reg_ok",
                    "type": "device.registered",
                    "timestamp": "2026-12-24T22:00:00+08:00",
                    "device_id": DEVICE_ID,
                    "payload": {"device_id": DEVICE_ID},
                }
            )
        )
        server_events.append("sent:device.registered")

        # 4. 发送非 UTF-8 二进制帧（含伪造敏感标记）
        await websocket.send(NON_UTF8_FRAME)
        server_events.append("sent:non_utf8_binary")
        await asyncio.sleep(0.4)

        # 6-7. 发合法 agent.cancel，必须收到真实 agent.cancelled 回执（不靠捕获异常判活）
        await websocket.send(
            json.dumps(
                {
                    "message_id": "msg_cancel_1",
                    "type": "agent.cancel",
                    "timestamp": "2026-12-24T22:00:01+08:00",
                    "device_id": DEVICE_ID,
                    "task_id": "task_cancel_1",
                    "payload": {"run_id": "run_nonutf8_probe_1"},
                }
            )
        )
        server_events.append("sent:agent.cancel#1")
        reply1 = json.loads(await asyncio.wait_for(websocket.recv(), timeout=10))
        client_replies.append(reply1)
        server_events.append(f"recv:{reply1.get('type')}#1")

        # 8. 再发送一条合法消息，确认后续处理仍正常
        await websocket.send(
            json.dumps(
                {
                    "message_id": "msg_cancel_2",
                    "type": "agent.cancel",
                    "timestamp": "2026-12-24T22:00:02+08:00",
                    "device_id": DEVICE_ID,
                    "task_id": "task_cancel_2",
                    "payload": {"run_id": "run_nonutf8_probe_2"},
                }
            )
        )
        server_events.append("sent:agent.cancel#2")
        reply2 = json.loads(await asyncio.wait_for(websocket.recv(), timeout=10))
        client_replies.append(reply2)
        server_events.append(f"recv:{reply2.get('type')}#2")

        # 9. 正常关闭连接
        await websocket.close()
        server_events.append("server_closed")

    async with _local_server(server_handler) as (port, server_errors):
        client = ExecutorClient(
            url=f"ws://127.0.0.1:{port}/ws/executor",
            token="e2e_device_token",
            device_id=DEVICE_ID,
            name="nonutf8-itest",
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
    assert "sent:non_utf8_binary" in server_events
    assert "recv:agent.cancelled#1" in server_events
    assert "recv:agent.cancelled#2" in server_events
    assert "server_closed" in server_events

    # 7-8. 两条合法消息都得到真实回执（连接保持、消息循环持续工作）
    assert len(client_replies) == 2, client_replies
    assert client_replies[0].get("type") == "agent.cancelled"
    assert client_replies[0]["payload"] == {"run_id": "run_nonutf8_probe_1", "stopped": False}
    assert client_replies[1].get("type") == "agent.cancelled"
    assert client_replies[1]["payload"] == {"run_id": "run_nonutf8_probe_2", "stopped": False}

    # 9-10. 正常关闭后后台任务清理完成、无未处理异常/残留任务
    assert client._registered is False
    assert client._log_flush_task is None
    assert leftover == [], f"残留未清理任务: {leftover}"
    assert loop_errors == [], f"事件循环未处理异常: {loop_errors}"

    # 客户端完整日志：固定文案+异常类型恰好 1 次，无原始 bytes/异常详情/payload/Traceback
    log_text = "\n".join(handler.lines)
    dump_path = os.environ.get("EXECUTOR_CLIENT_LOG_DUMP")
    if dump_path:
        Path(dump_path).write_text(log_text + "\n", encoding="utf-8")
    assert log_text.count(FIXED_WARNING) == 1, log_text
    assert "收到无法解析的云端消息" not in log_text
    for forbidden in (
        FRAME_SECRET,
        PAYLOAD_SECRET,
        "NONUTF8_FRAME_SECRET",
        "NONUTF8_PAYLOAD_SECRET",
        "input_value",
        "errors.pydantic.dev",
        "codec",
        "can't decode",
        "byte 0x",
        "Traceback",
        "UnicodeDecodeError:",
        '"token"',
        '"payload"',
    ):
        assert forbidden not in log_text, f"客户端日志泄漏了 {forbidden!r}\n{log_text}"
