"""真实集成：ExecutorClient 连接成功/失败日志不得泄漏 WebSocket URL 凭据。

真实本地 TCP WebSocket 服务端（websockets.serve）+ 真实 ExecutorClient；
连接失败场景使用真实网络/库错误（连接拒绝、websockets 拒绝 fragment），不 mock 日志函数。
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from websockets.asyncio.server import serve

from agent.config.settings import get_settings
from agent.executor.client import ExecutorClient

DEVICE_ID = "exec_url_redaction_itest"
URL_USER_SECRET = "URL_USER_SECRET_31a7"
URL_PASS_SECRET = "URL_PASS_SECRET_42b8"
URL_QUERY_TOKEN = "URL_QUERY_TOKEN_53c9"
URL_API_KEY = "URL_API_KEY_64d0"
URL_FRAGMENT_SECRET = "URL_FRAGMENT_SECRET_75e1"
ALL_MARKERS = [
    URL_USER_SECRET,
    URL_PASS_SECRET,
    URL_QUERY_TOKEN,
    URL_API_KEY,
    URL_FRAGMENT_SECRET,
]
EXPECTED_AUTH = "Basic " + base64.b64encode(
    f"{URL_USER_SECRET}:{URL_PASS_SECRET}".encode()
).decode()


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


def _assert_no_url_secrets(log_text: str) -> None:
    for marker in ALL_MARKERS:
        assert marker not in log_text, f"日志泄漏 {marker!r}:\n{log_text}"
    assert "?" not in log_text, f"日志出现 query string:\n{log_text}"
    assert "@" not in log_text, f"日志出现 userinfo:\n{log_text}"
    assert "access_token" not in log_text
    assert "api_key" not in log_text
    assert "token=" not in log_text
    assert "Traceback" not in log_text


@pytest.mark.anyio
async def test_connect_success_log_redacts_url_but_real_connection_uses_original_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实连接：带 userinfo+query 的 URL 建连成功；日志保留 scheme/host/port/path，凭据零泄漏。"""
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

    server_state: dict[str, Any] = {"paths": [], "auth": [], "events": [], "replies": []}

    async def server_handler(websocket: Any) -> None:
        server_state["paths"].append(websocket.request.path)
        server_state["auth"].append(websocket.request.headers.get("Authorization"))
        # 服务端确认真实连接到达并收到真实 device.register
        raw = await asyncio.wait_for(websocket.recv(), timeout=10)
        msg = json.loads(raw)
        server_state["events"].append(f"recv:{msg.get('type')}")
        assert msg.get("type") == "device.register"
        assert msg.get("payload", {}).get("device_id") == DEVICE_ID

        await websocket.send(
            json.dumps(
                {
                    "message_id": "msg_reg_ok",
                    "type": "device.registered",
                    "timestamp": "2026-12-24T23:00:00+08:00",
                    "device_id": DEVICE_ID,
                    "payload": {"device_id": DEVICE_ID},
                }
            )
        )
        server_state["events"].append("sent:device.registered")
        await websocket.send(
            json.dumps(
                {
                    "message_id": "msg_cancel",
                    "type": "agent.cancel",
                    "timestamp": "2026-12-24T23:00:01+08:00",
                    "device_id": DEVICE_ID,
                    "task_id": "task_url_redaction",
                    "payload": {"run_id": "run_url_redaction_probe"},
                }
            )
        )
        server_state["events"].append("sent:agent.cancel")
        reply = json.loads(await asyncio.wait_for(websocket.recv(), timeout=10))
        server_state["replies"].append(reply)
        server_state["events"].append(f"recv:{reply.get('type')}")
        await websocket.close()
        server_state["events"].append("server_closed")

    # 真实 websockets 16 拒绝 fragment（InvalidURI: fragment identifier is meaningless），
    # 因此成功建连用 userinfo+query；fragment 的日志脱敏由单元测试与下方真实失败测试覆盖。
    async with _local_server(server_handler) as (port, server_errors):
        redacted_url = f"ws://127.0.0.1:{port}/ws/executor"
        original_url = (
            f"ws://{URL_USER_SECRET}:{URL_PASS_SECRET}@127.0.0.1:{port}/ws/executor"
            f"?access_token={URL_QUERY_TOKEN}&api_key={URL_API_KEY}"
        )
        client = ExecutorClient(
            url=original_url,
            token="e2e_device_token",
            device_id=DEVICE_ID,
            name="url-redaction-itest",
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
    # 真实连接确实使用原始 URL（query 与 userinfo 真实生效），未使用脱敏后的日志 URL
    assert server_state["paths"] == [
        f"/ws/executor?access_token={URL_QUERY_TOKEN}&api_key={URL_API_KEY}"
    ]
    assert server_state["auth"] == [EXPECTED_AUTH]
    assert server_state["events"][0] == "recv:device.register"
    assert "recv:agent.cancelled" in server_state["events"]
    assert server_state["replies"][0].get("type") == "agent.cancelled"
    assert server_state["replies"][0]["payload"] == {
        "run_id": "run_url_redaction_probe",
        "stopped": False,
    }
    assert client.url == original_url
    assert client._registered is False
    assert client._log_flush_task is None
    assert leftover == [], f"残留未清理任务: {leftover}"
    assert loop_errors == [], f"事件循环未处理异常: {loop_errors}"

    log_text = handler.text
    dump_path = os.environ.get("EXECUTOR_CLIENT_LOG_DUMP")
    if dump_path:
        Path(dump_path).write_text(log_text + "\n", encoding="utf-8")
    # 连接成功日志保留可定位问题的 scheme/host/port/path
    assert f"正在连接云端：{redacted_url}（设备 {DEVICE_ID}）" in log_text
    assert client_logger.name in log_text
    _assert_no_url_secrets(log_text)


@pytest.mark.anyio
async def test_real_connection_refused_failure_log_redacts_url_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实连接失败（本机端口关闭 → ConnectionRefusedError）：失败日志无 URL/凭据。"""
    monkeypatch.setenv("EXECUTOR_IDEMPOTENCY_DB", str(tmp_path / "idem.db"))
    get_settings.cache_clear()

    # 取一个空闲端口后立即关闭，制造真实 connection refused
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    closed_port = sock.getsockname()[1]
    sock.close()

    client_logger = logging.getLogger("agent.executor.client")
    handler = _ListHandler()
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
    old_level = client_logger.level
    client_logger.setLevel(logging.DEBUG)
    client_logger.addHandler(handler)
    url = (
        f"ws://{URL_USER_SECRET}:{URL_PASS_SECRET}@127.0.0.1:{closed_port}/ws/executor"
        f"?token={URL_QUERY_TOKEN}&api_key={URL_API_KEY}"
    )
    client = ExecutorClient(
        url=url, token="e2e_device_token", device_id=DEVICE_ID, name="url-redaction-itest"
    )
    task = asyncio.create_task(client.run_forever())
    try:
        for _ in range(100):
            if "连接云端失败" in handler.text:
                break
            await asyncio.sleep(0.03)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        client_logger.removeHandler(handler)
        client_logger.setLevel(old_level)
        get_settings.cache_clear()

    log_text = handler.text
    dump_path = os.environ.get("EXECUTOR_CLIENT_LOG_DUMP_FAILURE")
    if dump_path:
        Path(dump_path).write_text(log_text + "\n", encoding="utf-8")
    assert "连接云端失败（ConnectionRefusedError（errno=" in log_text, log_text
    # OSError 描述只带 errno 与系统/asyncio 的 strerror（地址/端口），不带原始异常字符串与凭据
    assert "），2 秒后重试" in log_text
    failure_line = next(line for line in handler.lines if "连接云端失败" in line)
    assert "ConnectionRefusedError" in failure_line
    assert f"正在连接云端：ws://127.0.0.1:{closed_port}/ws/executor（设备 {DEVICE_ID}）" in log_text
    _assert_no_url_secrets(log_text)
    assert task.cancelled()


@pytest.mark.anyio
async def test_real_invalid_uri_with_fragment_url_failure_log_redacts_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实 websockets InvalidURI（含完整带凭据 URL 的异常）：失败日志只输出 InvalidURI。"""
    monkeypatch.setenv("EXECUTOR_IDEMPOTENCY_DB", str(tmp_path / "idem.db"))
    get_settings.cache_clear()

    client_logger = logging.getLogger("agent.executor.client")
    handler = _ListHandler()
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
    old_level = client_logger.level
    client_logger.setLevel(logging.DEBUG)
    client_logger.addHandler(handler)
    url = (
        f"ws://{URL_USER_SECRET}:{URL_PASS_SECRET}@127.0.0.1:8080/ws/executor"
        f"?token={URL_QUERY_TOKEN}&api_key={URL_API_KEY}#{URL_FRAGMENT_SECRET}"
    )
    client = ExecutorClient(
        url=url, token="e2e_device_token", device_id=DEVICE_ID, name="url-redaction-itest"
    )
    task = asyncio.create_task(client.run_forever())
    try:
        for _ in range(100):
            if "连接云端失败" in handler.text:
                break
            await asyncio.sleep(0.03)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        client_logger.removeHandler(handler)
        client_logger.setLevel(old_level)
        get_settings.cache_clear()

    log_text = handler.text
    dump_path = os.environ.get("EXECUTOR_CLIENT_LOG_DUMP_INVALID_URI")
    if dump_path:
        Path(dump_path).write_text(log_text + "\n", encoding="utf-8")
    # 该异常真实由 websockets 因 fragment 抛出（异常字符串本身带完整 URL，见单元测试证明）
    assert "连接云端失败（InvalidURI），2 秒后重试" in log_text, log_text
    assert "正在连接云端：ws://127.0.0.1:8080/ws/executor（设备 " in log_text
    _assert_no_url_secrets(log_text)
    assert task.cancelled()
