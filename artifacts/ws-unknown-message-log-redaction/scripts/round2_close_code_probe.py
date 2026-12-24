"""复核用：真实确认非法注册两种场景服务端 close code 均为 4001（非超时/无 close 帧）。

复用真实集成测试同样的 uvicorn 子进程 + websockets 客户端；只读观察，不改代码。
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import websockets
from websockets.exceptions import ConnectionClosed

REPO = Path("/Users/sunchangpeng/myAgent-wslog")
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "src"))

from tests.integration_tests.real_process_helpers import (  # noqa: E402
    E2E_DEVICE_TOKEN,
    build_process_env,
    free_port,
    start_uvicorn,
    wait_for_health,
    write_agents_yaml,
)

REGISTER_SECRET = "REGISTER_SECRET_MARKER_3d9e"


def main() -> None:
    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="wslog-closecode-"))
    (tmp / "bin").mkdir()
    agents_yaml = write_agents_yaml(tmp)
    port = free_port()
    base_url = f"http://127.0.0.1:{port}"
    env = build_process_env(
        bin_dir=tmp / "bin",
        agents_yaml=agents_yaml,
        db_path=tmp / "db.sqlite3",
        checkpoint_db=tmp / "cp.db",
        idempotency_db=tmp / "idem.db",
        extra={"ALLOWED_ROOTS": str(tmp)},
    )
    log_path = tmp / "cloud.log"
    cloud = start_uvicorn(port, env, log_path)
    try:
        wait_for_health(cloud, base_url, "e2e_api_token", timeout=40.0)
        bad_payload = json.dumps(
            {
                "type": "device.register",
                "payload": {
                    "device_id": "probe_bad_payload",
                    "token": E2E_DEVICE_TOKEN,
                    "capabilities": REGISTER_SECRET,
                },
            }
        )
        bad_json = "not json " + REGISTER_SECRET + " {{{"

        async def probe(frame: str) -> dict[str, Any]:
            async with websockets.connect(
                f"ws://127.0.0.1:{port}/ws/executor",
                proxy=None,
                ping_interval=None,
                open_timeout=10,
            ) as ws:
                await ws.send(frame)
                try:
                    received: Any = await asyncio.wait_for(ws.recv(), timeout=8.0)
                    return {"closed": False, "received_type": type(received).__name__}
                except ConnectionClosed as exc:
                    rcvd = exc.rcvd
                    return {
                        "closed": True,
                        "exception": type(exc).__name__,
                        "rcvd_present": rcvd is not None,
                        "close_code": rcvd.code if rcvd is not None else None,
                        "close_reason": rcvd.reason if rcvd is not None else None,
                    }
                except asyncio.TimeoutError:
                    return {"closed": False, "timeout": True}

        code_payload = asyncio.run(probe(bad_payload))
        code_json = asyncio.run(probe(bad_json))
        print(
            json.dumps(
                {
                    "probe": "invalid_registration_close_code",
                    "invalid_payload_validation_error": code_payload,
                    "invalid_json_first_frame": code_json,
                    "both_are_close_code_4001": code_payload.get("close_code") == 4001
                    and code_json.get("close_code") == 4001,
                },
                ensure_ascii=False,
            )
        )
    finally:
        cloud.stop()


if __name__ == "__main__":
    main()
