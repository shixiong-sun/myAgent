"""PR #11 真实 WebSocket 通信记录：执行器 -> 本地记录代理 -> 真实云端。

用途：保存脱敏后的真实 WS 帧轨迹（消息类型、agent.* 关联字段与消息摘要），
证明 agent.log / agent.progress 是通过真实 WebSocket 送到云端并落库的。
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from pathlib import Path
from typing import Any

import websockets

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness_pr11 as h  # noqa: E402

OUT = h.SCRATCH / "scenarios" / "A_ws_recording"
RECORD: list[dict[str, Any]] = []


def record_frame(direction: str, raw: str) -> None:
    try:
        msg = json.loads(raw)
    except Exception:
        RECORD.append({"direction": direction, "type": "<non-json>", "raw_preview": raw[:80]})
        return
    mtype = msg.get("type")
    payload = msg.get("payload") if isinstance(msg.get("payload"), dict) else {}
    entry: dict[str, Any] = {"direction": direction, "type": mtype}
    if mtype in ("agent.log", "agent.progress"):
        entry["payload"] = {
            "run_id": payload.get("run_id"),
            "subtask_id": payload.get("subtask_id"),
            "agent_id": payload.get("agent_id"),
            "message": str(payload.get("message", ""))[:160],
        }
    elif mtype == "agent.run":
        entry["payload"] = {
            "run_id": payload.get("run_id"),
            "task_id": payload.get("task_id"),
            "subtask_id": payload.get("subtask_id"),
            "agent_id": payload.get("agent_id"),
        }
    elif mtype in ("agent.started", "agent.completed", "agent.failed", "agent.cancelled"):
        entry["payload"] = {
            "run_id": payload.get("run_id"),
            "error": str(payload.get("error", ""))[:120] or None,
            "stopped": payload.get("stopped"),
            "exit_code": payload.get("exit_code"),
        }
    elif mtype == "device.register":
        entry["payload"] = {"device_id": payload.get("device_id")}
    elif mtype == "device.registered":
        entry["payload"] = {"device_id": payload.get("device_id")}
    RECORD.append(entry)


async def proxy_handler(client_ws: Any, cloud_port: int) -> None:
    cloud_url = f"ws://127.0.0.1:{cloud_port}/ws/executor"
    try:
        upstream = await websockets.connect(cloud_url, proxy=None)
    except Exception:
        await client_ws.close()
        return

    async def c2s() -> None:
        try:
            async for raw in client_ws:
                if isinstance(raw, str):
                    record_frame("device->cloud", raw)
                await upstream.send(raw)
        except Exception:
            pass
        finally:
            try:
                await upstream.close()
            except Exception:
                pass

    async def s2c() -> None:
        try:
            async for raw in upstream:
                if isinstance(raw, str):
                    record_frame("cloud->device", raw)
                await client_ws.send(raw)
        except Exception:
            pass
        finally:
            try:
                await client_ws.close()
            except Exception:
                pass

    await asyncio.gather(c2s(), s2c(), return_exceptions=True)


def main() -> None:
    root = h.clean_dir(h.SCRATCH / "A_ws")
    stack = h.Stack(root, log_prefix="cloud")
    proxy_port = h.free_port()
    loop = asyncio.new_event_loop()
    ready = threading.Event()
    server_holder: dict[str, Any] = {}

    def run_proxy() -> None:
        asyncio.set_event_loop(loop)

        async def _handler(ws: Any) -> None:
            await proxy_handler(ws, stack.port)

        async def start() -> None:
            server = await websockets.serve(_handler, "127.0.0.1", proxy_port)
            server_holder["server"] = server
            ready.set()
            await asyncio.Future()

        try:
            loop.run_until_complete(start())
        except Exception:
            pass

    result: dict[str, Any] = {"scenario": "A_ws_recording"}
    try:
        stack.start(with_executor=False)
        thread = threading.Thread(target=run_proxy, daemon=True)
        thread.start()
        ready.wait(timeout=10)
        stack.executor = h.start_executor(
            f"ws://127.0.0.1:{proxy_port}/ws/executor", stack.env, stack.executor_log
        )
        h.wait_devices_online(stack.executor, stack.port)
        task_id = "task_pr11_ws"
        directive = "PR11[tag=WS,lines=5,stderr=2,exit=0]"
        stack.seed_and_approve(
            task_id,
            [
                {
                    "id": "sub_ws",
                    "title": "WS 轨迹验证",
                    "description": f"按指令输出：{directive}",
                    "capability": h.CAPABILITY,
                    "depends_on": [],
                }
            ],
            user_input="PR11 WS 通信记录",
        )
        final = stack.wait_terminal(task_id, timeout=60)
        time.sleep(1.0)
        db_rows = stack.logs_of_task(task_id)
        result.update(
            {
                "task_id": task_id,
                "final_status": final.get("status"),
                "frames_recorded": len(RECORD),
                "frames": RECORD,
                "db_agent_logs": [r for r in db_rows if r["kind"] == "agent_log"],
                "pass": bool(final.get("status") == "succeeded" and len([r for r in db_rows if r["kind"] == "agent_log"]) >= 7),
            }
        )
    finally:
        stack.write_logs_to(OUT)
        stack.stop()
        if "server" in server_holder:
            try:
                server_holder["server"].close()
            except Exception:
                pass
    h.write_json(OUT / "result.json", result)
    print(json.dumps({k: result[k] for k in ("scenario", "pass", "final_status", "frames_recorded")}, ensure_ascii=False))
    print("sample types:", [f["type"] for f in RECORD][:12])


if __name__ == "__main__":
    main()
