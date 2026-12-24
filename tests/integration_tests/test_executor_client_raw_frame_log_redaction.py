"""真实 WebSocket 集成：ExecutorClient 收到非法 JSON 文本/bytes 帧时日志不得泄漏原始内容。

真实本地 TCP WebSocket 服务端（websockets.serve）+ 真实 ExecutorClient + 真实 ws 收发。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any

import pytest
from websockets.asyncio.server import serve

from agent.config.settings import get_settings
from agent.executor.client import ExecutorClient

DEVICE_ID = "exec_log_redaction_dev"
FRAME_SECRET = "EXECUTOR_FRAME_SECRET_7d31"
PAYLOAD_SECRET = "EXECUTOR_PAYLOAD_SECRET_4a92"
BYTES_SECRET = "EXECUTOR_BYTES_SECRET_8c13"

# 两个帧都是非法 JSON（发送前测试会先用 json.loads 证明），且内嵌伪造敏感标记
MALFORMED_TEXT_FRAME = (
    '{"type":"agent.run","token":"' + FRAME_SECRET + '",'
    '"payload":{"note":"' + PAYLOAD_SECRET + '"}'
)
MALFORMED_BYTES_FRAME = (
    b'{"type":"agent.log.ack","token":"'
    + FRAME_SECRET.encode()
    + b'","payload":{"note":"'
    + BYTES_SECRET.encode()
    + b'"}'
)
FIXED_WARNING = "收到无法解析的云端消息，忽略（错误类型：JSONDecodeError）"


class _ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


@pytest.mark.anyio
async def test_executor_client_ignores_malformed_frames_without_leaking_raw_logs(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 先证明输入确实是非法 JSON（文本与 bytes 两条路径都会触发 JSONDecodeError）
    for frame in (MALFORMED_TEXT_FRAME, MALFORMED_BYTES_FRAME):
        with pytest.raises(json.JSONDecodeError):
            json.loads(frame)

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
    handler_errors: list[BaseException] = []
    client_replies: list[dict[str, Any]] = []

    async def server_handler(websocket: Any) -> None:
        try:
            # 1-2. 等待真实 ExecutorClient 发送注册消息
            raw = await asyncio.wait_for(websocket.recv(), timeout=10)
            register = json.loads(raw)
            server_events.append(f"recv:{register.get('type')}")
            assert register.get("type") == "device.register"
            assert register.get("payload", {}).get("device_id") == DEVICE_ID

            # 告知注册成功（客户端会置 _registered 并启动离线日志 flush 任务）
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

            # 3. 发送非法 JSON 文本帧（含敏感标记）
            await websocket.send(MALFORMED_TEXT_FRAME)
            server_events.append("sent_malformed_text")
            # 4. 发送非法 JSON bytes 帧（binary frame；websockets 允许）
            await websocket.send(MALFORMED_BYTES_FRAME)
            server_events.append("sent_malformed_bytes")
            await asyncio.sleep(0.4)

            # 5-6. 连接仍在：发一条合法消息 agent.cancel，客户端必须回 agent.cancelled
            #      （不靠捕获任意异常判断存活，必须收到真实响应）
            await websocket.send(
                json.dumps(
                    {
                        "message_id": "msg_cancel_probe",
                        "type": "agent.cancel",
                        "timestamp": "2026-12-24T22:00:01+08:00",
                        "device_id": DEVICE_ID,
                        "task_id": "task_cancel_probe",
                        "payload": {"run_id": "run_missing_probe"},
                    }
                )
            )
            server_events.append("sent_valid_agent_cancel")
            reply_raw = await asyncio.wait_for(websocket.recv(), timeout=10)
            reply = json.loads(reply_raw)
            client_replies.append(reply)
            server_events.append(f"recv:{reply.get('type')}")

            # 7. 正常关闭连接
            await websocket.close()
            server_events.append("server_closed")
        except BaseException as exc:  # noqa: BLE001 - 收集后由测试断言失败
            handler_errors.append(exc)
            raise

    async with serve(server_handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        client = ExecutorClient(
            url=f"ws://127.0.0.1:{port}/ws/executor",
            token="e2e_device_token",
            device_id=DEVICE_ID,
            name="exec-log-redaction-itest",
        )
        baseline_tasks = {t for t in asyncio.all_tasks() if t is not asyncio.current_task()}
        try:
            await asyncio.wait_for(client._connect_once(), timeout=20)
            await asyncio.sleep(0.05)
            leftover = [
                t
                for t in asyncio.all_tasks()
                if t is not asyncio.current_task() and t not in baseline_tasks and not t.done()
            ]
        finally:
            client_logger.removeHandler(handler)
            client_logger.setLevel(old_level)
            loop.set_exception_handler(old_exc_handler)
            get_settings.cache_clear()

    # 服务端流程完整走完，无断言/收发异常
    assert handler_errors == [], handler_errors
    assert server_events[0] == "recv:device.register"
    assert "sent_malformed_text" in server_events
    assert "sent_malformed_bytes" in server_events
    assert "sent_valid_agent_cancel" in server_events
    assert "server_closed" in server_events

    # 6. 非法帧后合法消息仍被正常处理：收到真实 agent.cancelled 回执
    assert len(client_replies) == 1, client_replies
    assert client_replies[0].get("type") == "agent.cancelled"
    assert client_replies[0]["payload"]["run_id"] == "run_missing_probe"
    assert client_replies[0]["payload"]["stopped"] is False

    # 7. 正常关闭后后台任务已清理、无未处理异常/任务
    assert client._registered is False
    assert client._log_flush_task is None
    assert leftover == [], f"残留未清理任务: {leftover}"
    assert loop_errors == [], f"事件循环未处理异常: {loop_errors}"

    # 8-9. 客户端日志：只出现固定提示+异常类型（文本帧与 bytes 帧各一次），敏感标记零命中
    log_text = "\n".join(handler.lines)
    dump_path = os.environ.get("EXECUTOR_CLIENT_LOG_DUMP")
    if dump_path:
        Path(dump_path).write_text(log_text + "\n", encoding="utf-8")
    assert log_text.count(FIXED_WARNING) == 2, log_text
    for forbidden in (
        FRAME_SECRET,
        PAYLOAD_SECRET,
        BYTES_SECRET,
        "EXECUTOR_FRAME_SECRET",
        "input_value",
        "errors.pydantic.dev",
        '"token"',
        '"payload"',
        "Traceback",
        "UnicodeDecodeError",
        "JSONDecodeError: ",
    ):
        assert forbidden not in log_text, f"客户端日志泄漏了 {forbidden!r}\n{log_text}"
