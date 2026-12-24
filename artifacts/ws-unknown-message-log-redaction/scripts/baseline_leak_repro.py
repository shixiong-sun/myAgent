"""基线 5779f15c 复现：未知消息类型/非法注册里的敏感标记会进入云端日志（修复前泄漏证明）。

仅在隔离副本（git archive 5779f15c）上运行，不改动任何生产分支。
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import httpx
import websockets

BASE = Path("/Users/sunchangpeng/.hermes/cache/scratch/wslog-baseline")
import sys

sys.path.insert(0, str(BASE))
sys.path.insert(0, str(BASE / "src"))

from tests.integration_tests.real_process_helpers import (  # noqa: E402
    E2E_API_TOKEN,
    E2E_DEVICE_TOKEN,
    build_process_env,
    free_port,
    start_uvicorn,
    wait_for_health,
    write_agents_yaml,
)

SECRET = "UNKNOWN_TYPE_SECRET_TOKEN_9f3a"
REG_SECRET = "REGISTER_SECRET_MARKER_3d9e"
UNKNOWN_TYPE = "agent.UNKNOWN_SECRET_TYPE_7c1d"


def main() -> None:
    tmp = BASE / "repro-run"
    if tmp.exists():
        import shutil

        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    (tmp / "bin").mkdir()
    agents_yaml = write_agents_yaml(tmp)
    port = free_port()
    base_url = f"http://127.0.0.1:{port}"
    env = build_process_env(
        bin_dir=tmp / "bin",
        agents_yaml=agents_yaml,
        db_path=tmp / "repro.db",
        checkpoint_db=tmp / "cp.db",
        idempotency_db=tmp / "idem.db",
        extra={"ALLOWED_ROOTS": str(tmp), "PYTHONPATH": str(BASE / "src")},
    )
    log_path = tmp / "cloud.log"
    cloud = start_uvicorn(port, env, log_path)
    try:
        wait_for_health(cloud, base_url, E2E_API_TOKEN, timeout=40.0)

        async def scenario() -> dict[str, object]:
            out: dict[str, object] = {}
            async with websockets.connect(
                f"ws://127.0.0.1:{port}/ws/executor", proxy=None, ping_interval=None, open_timeout=10
            ) as ws:
                await ws.send(
                    json.dumps(
                        {
                            "type": "device.register",
                            "payload": {
                                "device_id": "repro_dev",
                                "token": E2E_DEVICE_TOKEN,
                                "capabilities": [],
                            },
                        }
                    )
                )
                reg = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
                out["registered"] = reg.get("type") == "device.registered"
                await ws.send(
                    json.dumps({"type": UNKNOWN_TYPE, "payload": {"note": SECRET}})
                )
                await asyncio.sleep(0.6)
                out["alive_after_unknown"] = True
                await ws.close()

            async def bad_register() -> None:
                async with websockets.connect(
                    f"ws://127.0.0.1:{port}/ws/executor",
                    proxy=None,
                    ping_interval=None,
                    open_timeout=10,
                ) as ws2:
                    await ws2.send(
                        json.dumps(
                            {
                                "type": "device.register",
                                "payload": {
                                    "device_id": "repro_bad",
                                    "token": E2E_DEVICE_TOKEN,
                                    "capabilities": REG_SECRET,
                                },
                            }
                        )
                    )
                    try:
                        await asyncio.wait_for(ws2.recv(), timeout=6)
                    except Exception:
                        pass

            await bad_register()
            await asyncio.sleep(0.5)
            return out

        result = asyncio.run(scenario())
        time.sleep(0.5)
        logs = log_path.read_text(encoding="utf-8", errors="replace")
        print(
            json.dumps(
                {
                    "scenario": "baseline_5779f15c_leak_repro",
                    "registered": result.get("registered"),
                    "log_has_old_warning": "收到无法解析的消息" in logs,
                    "log_leaks_unknown_type": UNKNOWN_TYPE in logs,
                    "log_leaks_payload_secret": SECRET in logs,
                    "log_leaks_register_secret": REG_SECRET in logs,
                    "log_has_pydantic_input_value": "input_value" in logs,
                    "log_excerpt": [
                        line[:220] for line in logs.splitlines() if SECRET in line or UNKNOWN_TYPE in line or REG_SECRET in line
                    ][:6],
                },
                ensure_ascii=False,
            )
        )
    finally:
        cloud.stop()


if __name__ == "__main__":
    main()
