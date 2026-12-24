"""PR #12 组合集成验证：WebSocket 非法 JSON 帧真实链路 A–H。

真实 uvicorn 子进程 + 真实 TCP/WS（websockets 客户端）+ 真实 /ws/executor 路由 + 真实 SQLite。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import websockets

REPO = Path("/Users/sunchangpeng/myAgent-pr12-int")
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "src"))

from tests.integration_tests.real_process_helpers import (  # noqa: E402
    E2E_API_TOKEN,
    E2E_DEVICE_TOKEN,
    build_process_env,
    free_port,
    insert_approved_task,
    start_uvicorn,
    wait_for_health,
    write_agents_yaml,
)

OUT = Path("/Users/sunchangpeng/.hermes/cache/scratch/pr12int/round1/ws_probe")
DEVICE_ID = "ws_combo_dev"
TOKEN_MARKER = "PR12_TOKEN_MARKER_9f3a"
UNKNOWN_TYPE_MARKER = "UNKNOWN_TYPE_MARKER_7b2c"
HEADERS = {"X-API-Token": E2E_API_TOKEN}


def register_frame(device_id: str = DEVICE_ID) -> str:
    return json.dumps(
        {
            "type": "device.register",
            "payload": {
                "device_id": device_id,
                "name": "ws-combo",
                "hostname": "test-host",
                "platform": "macOS",
                "token": E2E_DEVICE_TOKEN,
                "capabilities": [],
                "agent_ids": [],
                "active_runs": [],
            },
        }
    )


def device_online(http: httpx.Client, device_id: str) -> bool | None:
    resp = http.get("/api/devices")
    assert resp.status_code == 200, resp.text
    for item in resp.json():
        if item.get("device_id") == device_id:
            return bool(item.get("online"))
    return None


async def scenario() -> dict[str, Any]:
    tmp = Path("/Users/sunchangpeng/.hermes/cache/scratch/pr12int/round1/ws_env")
    if tmp.exists():
        import shutil

        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    bin_dir = tmp / "bin"
    bin_dir.mkdir()
    agents_yaml = write_agents_yaml(tmp)
    db_path = tmp / "ws.db"
    port = free_port()
    base_url = f"http://127.0.0.1:{port}"
    env = build_process_env(
        bin_dir=bin_dir,
        agents_yaml=agents_yaml,
        db_path=db_path,
        checkpoint_db=tmp / "checkpoints.db",
        idempotency_db=tmp / "idem.db",
        extra={"ALLOWED_ROOTS": str(tmp)},
    )
    OUT.mkdir(parents=True, exist_ok=True)
    log_path = OUT / "cloud.log"
    result: dict[str, Any] = {"scenario": "ws_malformed_json_frames_A_to_H"}
    cloud = None
    frames_sent: list[dict[str, Any]] = []
    try:
        cloud = start_uvicorn(port, env, log_path)
        wait_for_health(cloud, base_url, E2E_API_TOKEN, timeout=40.0)
        task_id = "task_ws_combo"
        insert_approved_task(db_path, task_id=task_id, subtasks=[], working_directory=str(tmp / "work"))
        (tmp / "work").mkdir(exist_ok=True)

        with httpx.Client(base_url=base_url, headers=HEADERS, timeout=10.0, trust_env=False) as http:
            async def ping_ok(ws: Any, timeout: float = 3.0) -> bool:
                try:
                    pong = await ws.ping()
                    await asyncio.wait_for(pong, timeout=timeout)
                    return True
                except Exception:
                    return False

            # ---- 主连接：A → B → C → D → G → H → E
            async with websockets.connect(
                f"ws://127.0.0.1:{port}/ws/executor", proxy=None, ping_interval=None, open_timeout=10
            ) as ws:
                # A. 正常注册
                await ws.send(register_frame())
                frames_sent.append({"dir": "c2s", "frame": "device.register"})
                reg = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
                frames_sent.append({"dir": "s2c", "frame": reg.get("type")})
                result["A_registered"] = reg.get("type") == "device.registered" and (reg.get("payload") or {}).get("device_id") == DEVICE_ID
                result["A_online"] = device_online(http, DEVICE_ID)

                # B. 非法 JSON 文本帧
                invalid_text = "this is not json {{{"
                await ws.send(invalid_text)
                frames_sent.append({"dir": "c2s", "frame": "<non-json>"})
                await asyncio.sleep(0.4)
                result["B_alive_after_invalid_json"] = await ping_ok(ws)
                result["B_online_after_invalid_json"] = device_online(http, DEVICE_ID)
                result["B_devices_online_health"] = int(http.get("/health").json().get("devices_online") or 0)

                # C. 合法 heartbeat
                await ws.send(json.dumps({"type": "device.heartbeat", "device_id": DEVICE_ID, "payload": {"seq": 1}}))
                frames_sent.append({"dir": "c2s", "frame": "device.heartbeat"})
                await asyncio.sleep(0.3)
                result["C_alive_after_heartbeat"] = await ping_ok(ws)
                result["C_online_after_heartbeat"] = device_online(http, DEVICE_ID)

                # D. 合法 task.log 真落库
                marker = "ws-combo-log-row-ok"
                await ws.send(
                    json.dumps(
                        {
                            "type": "task.log",
                            "device_id": DEVICE_ID,
                            "task_id": task_id,
                            "payload": {"message": marker, "seq": 3},
                        }
                    )
                )
                frames_sent.append({"dir": "c2s", "frame": "task.log"})
                await asyncio.sleep(0.6)
                con = sqlite3.connect(db_path, timeout=10)
                try:
                    rows = con.execute(
                        "SELECT task_id, device_id, message FROM execution_logs WHERE task_id=? AND message=?",
                        (task_id, marker),
                    ).fetchall()
                finally:
                    con.close()
                result["D_task_log_persisted"] = rows == [(task_id, DEVICE_ID, marker)]
                result["D_alive_after_task_log"] = await ping_ok(ws)

                # G/H. 连续 40 条非法帧（其中包含 Token 标记与原始文本）
                g_count = 40
                non_json_burst = 0
                unknown_type_burst = 0
                for idx in range(g_count):
                    if idx % 2 == 0:
                        payload = f"not-json-{idx} {{{TOKEN_MARKER} e2e_device_token"
                        non_json_burst += 1
                    else:
                        payload = json.dumps({"type": "agent.unknown.type", "payload": {"x": UNKNOWN_TYPE_MARKER}})
                        unknown_type_burst += 1
                    await ws.send(payload)
                frames_sent.append({"dir": "c2s", "frame": f"{g_count} malformed frames (invalid json + unknown type + token marker)"})
                await asyncio.sleep(0.8)
                result["G_alive_after_burst"] = await ping_ok(ws)
                result["G_online_after_burst"] = device_online(http, DEVICE_ID)

                # E. 正常关闭 → 清理设备
                await ws.close()
                await asyncio.sleep(0.8)
            result["E_offline_after_close"] = device_online(http, DEVICE_ID) in (False, None)

            # F. 首帧就是非法 JSON：注册失败，补发 register 也不能绕过
            f_device = "ws_combo_bypass"
            async with websockets.connect(
                f"ws://127.0.0.1:{port}/ws/executor", proxy=None, ping_interval=None, open_timeout=10
            ) as ws2:
                await ws2.send("invalid-json-first-frame {{{")
                closed = False
                try:
                    await asyncio.wait_for(ws2.recv(), timeout=8)
                except Exception:
                    closed = True
                try:
                    await ws2.send(register_frame(f_device))
                except Exception:
                    pass
                await asyncio.sleep(0.6)
                result["F_first_frame_closed"] = closed
            result["F_bypass_device_online"] = device_online(http, f_device)
            result["F_devices_online_after_bypass_attempt"] = int(http.get("/health").json().get("devices_online") or 0)

        logs = log_path.read_text(errors="replace")
        reason_count = logs.count("收到非 JSON WebSocket 文本帧，忽略")
        unknown_type_warn = logs.count("收到无法解析的消息")
        result["log_warning_count"] = reason_count
        result["expected_non_json_frames"] = 1 + non_json_burst  # B 的 1 帧 + burst 中非 JSON 帧
        result["unknown_type_warning_count"] = unknown_type_warn
        result["unknown_type_marker_echoed_in_log"] = UNKNOWN_TYPE_MARKER in logs
        result["log_contains_raw_invalid_text"] = "this is not json" in logs or "invalid-json-first-frame" in logs or "not-json-" in logs
        result["log_contains_token_marker"] = TOKEN_MARKER in logs
        result["log_contains_device_token"] = E2E_DEVICE_TOKEN in logs
        result["log_contains_api_token"] = E2E_API_TOKEN in logs
        result["log_has_traceback"] = "Traceback (most recent call last)" in logs
        result["log_total_lines"] = len(logs.splitlines())
        result["G_warning_count_matches_non_json_frames"] = reason_count == (1 + non_json_burst)
        result["H_no_raw_or_token_in_log"] = not (
            result["log_contains_raw_invalid_text"]
            or result["log_contains_token_marker"]
            or result["log_contains_device_token"]
            or result["log_contains_api_token"]
        )
        result["frames_sent"] = frames_sent
        # F 首帧非法会走注册阶段异常分支（预期记一次「执行器连接异常」），
        # 因此 traceback 只作为事实记录，不纳入 pass 判定；主连接阶段的告警由计数与脱敏校验覆盖。
        result["pass"] = bool(
            result["A_registered"]
            and result["A_online"] is True
            and result["B_alive_after_invalid_json"]
            and result["B_online_after_invalid_json"] is True
            and result["C_alive_after_heartbeat"]
            and result["C_online_after_heartbeat"] is True
            and result["D_task_log_persisted"]
            and result["D_alive_after_task_log"]
            and result["G_alive_after_burst"]
            and result["G_online_after_burst"] is True
            and result["E_offline_after_close"]
            and result["F_first_frame_closed"]
            and result["F_bypass_device_online"] in (False, None)
            and result["F_devices_online_after_bypass_attempt"] == 0
            and result["G_warning_count_matches_non_json_frames"]
            and result["H_no_raw_or_token_in_log"]
        )
    finally:
        if cloud is not None:
            cloud.stop()
    (OUT / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in result.items() if k not in ("frames_sent",)}, ensure_ascii=False)[:1600])
    return result


if __name__ == "__main__":
    asyncio.run(scenario())
