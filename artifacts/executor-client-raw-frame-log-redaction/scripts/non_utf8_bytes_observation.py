"""观察探针：执行器客户端收到「非 UTF-8 的非法 bytes 二进制帧」时的行为。

不属于本次日志脱敏修复范围（本次只修原始帧日志泄漏）；用于审计记录：
  - 是否泄漏原始内容 / 敏感标记；
  - 当前行为是连接断开还是保持（JSONDecodeError 未覆盖 UnicodeDecodeError）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO = Path("/Users/sunchangpeng/myAgent-execlog")
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "src"))

from websockets.asyncio.server import serve  # noqa: E402

from agent.config.settings import get_settings  # noqa: E402
from agent.executor.client import ExecutorClient  # noqa: E402

DEVICE_ID = "exec_probe_dev"
NON_UTF8_FRAME = b"\xff\xfe\x00EXECUTOR_BYTES_SECRET_8c13 {not json"


class _ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


async def main() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="execprobe-"))
    import os

    os.environ["EXECUTOR_IDEMPOTENCY_DB"] = str(tmp / "idem.db")
    get_settings.cache_clear()

    logger = logging.getLogger("agent.executor.client")
    handler = _ListHandler()
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)

    server_events: list[str] = []

    async def server_handler(ws: Any) -> None:
        raw = await asyncio.wait_for(ws.recv(), timeout=10)
        server_events.append(f"recv:{json.loads(raw).get('type')}")
        await ws.send(
            json.dumps(
                {
                    "message_id": "m_reg",
                    "type": "device.registered",
                    "timestamp": "2026-12-24T22:00:00+08:00",
                    "device_id": DEVICE_ID,
                    "payload": {"device_id": DEVICE_ID},
                }
            )
        )
        await ws.send(NON_UTF8_FRAME)
        server_events.append("sent_non_utf8_binary")
        await asyncio.sleep(0.5)
        try:
            await ws.send(json.dumps({"type": "device.heartbeat", "payload": {}}))
            server_events.append("post_send_ok")
        except Exception as exc:  # noqa: BLE001 - 记录连接是否已断
            server_events.append(f"post_send_error:{type(exc).__name__}")

    async with serve(server_handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        client = ExecutorClient(
            url=f"ws://127.0.0.1:{port}/ws/executor",
            token="e2e_device_token",
            device_id=DEVICE_ID,
            name="probe",
        )
        raised: dict[str, Any] | None = None
        try:
            await asyncio.wait_for(client._connect_once(), timeout=15)
        except Exception as exc:  # noqa: BLE001 - 观察异常类型
            raised = {"type": type(exc).__name__, "message": str(exc)[:200]}
        log_text = "\n".join(handler.lines)
        printable = log_text.replace("\x00", "\\x00")
        print(
            json.dumps(
                {
                    "probe": "non_utf8_binary_frame",
                    "frame_type": "bytes",
                    "server_events": server_events,
                    "raised_out_of_connect_once": raised,
                    "client_log_lines": handler.lines,
                    "log_contains_secret_marker": "EXECUTOR_BYTES_SECRET_8c13" in printable,
                    "log_contains_utf8_decode_error": "UnicodeDecodeError" in printable
                    or "utf-8" in printable,
                    "log_has_raw_frame_content": "not json" in printable,
                    "note": "非 UTF-8 bytes 帧超出本次 JSONDecodeError 脱敏修复范围；观察其是否泄漏内容及连接行为，不改变现有消息处理语义。",
                },
                ensure_ascii=False,
            )
        )


if __name__ == "__main__":
    asyncio.run(main())
