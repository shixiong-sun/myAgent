"""真实 WebSocket 回归：执行器连接收到非法 JSON 帧后不得被断开。

这条用例刻意不用 ASGITransport / FakeWebSocket / 纯函数替身：
    1. 起真实 uvicorn 子进程（TCP 监听，真 /ws/executor 路由）；
    2. 用真实 websockets 客户端连上去，完成真 device.register 握手；
    3. 在同一连接里先发非 JSON 文本帧、再发合法 JSON 但未知类型的帧；
    4. 校验连接仍存活（ping/pong）、设备仍在线（HTTP 查询）、
       消息循环继续工作（task.log 真落库）、正常关闭后清理逻辑仍执行（设备下线）；
    5. 另测首次注册帧就是非法 JSON 时不会绕过注册校验（设备不得被注册/入库）。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

import httpx

from tests.integration_tests.real_process_helpers import (
    E2E_API_TOKEN,
    E2E_DEVICE_TOKEN,
    build_process_env,
    free_port,
    insert_approved_task,
    install_fake_claude,
    start_uvicorn,
    wait_for_health,
    write_agents_yaml,
)

WS_DEVICE_ID = "ws_json_device"
WS_DEVICE_TOKEN = E2E_DEVICE_TOKEN
TASK_ID = "task_ws_json_frame"
LOG_MARKER = "ws-message-loop-alive-after-malformed"


def _register_frame(device_id: str, token: str = WS_DEVICE_TOKEN) -> str:
    return json.dumps(
        {
            "type": "device.register",
            "payload": {
                "device_id": device_id,
                "name": "ws-json-test",
                "hostname": "test-host",
                "platform": "macOS",
                "token": token,
                "capabilities": [],
                "agent_ids": [],
                "active_runs": [],
            },
        }
    )


def _device_online(http: httpx.Client, device_id: str) -> bool | None:
    response = http.get("/api/devices")
    assert response.status_code == 200, response.text
    for item in response.json():
        if item.get("device_id") == device_id:
            return bool(item.get("online"))
    return None


def test_malformed_frames_do_not_drop_registered_websocket(tmp_path: Path) -> None:
    bin_dir = install_fake_claude(tmp_path)
    agents_yaml = write_agents_yaml(tmp_path)
    db_path = tmp_path / "ws.db"
    port = free_port()
    base_url = f"http://127.0.0.1:{port}"
    env = build_process_env(
        bin_dir=bin_dir,
        agents_yaml=agents_yaml,
        db_path=db_path,
        checkpoint_db=tmp_path / "checkpoints.db",
        idempotency_db=tmp_path / "idempotency.db",
        extra={"ALLOWED_ROOTS": str(tmp_path)},
    )
    cloud = None
    try:
        cloud = start_uvicorn(port, env, tmp_path / "cloud.log")
        wait_for_health(cloud, base_url, E2E_API_TOKEN, timeout=30.0)
        # 准备一个任务用于验证消息循环仍然落库
        insert_approved_task(db_path, task_id=TASK_ID, subtasks=[])

        with httpx.Client(
            base_url=base_url,
            headers={"X-API-Token": E2E_API_TOKEN},
            timeout=10.0,
            trust_env=False,
        ) as http:
            assert _device_online(http, WS_DEVICE_ID) is None

            async def scenario() -> dict[str, Any]:
                outcome: dict[str, Any] = {}
                async with __import__("websockets").connect(
                    f"ws://127.0.0.1:{port}/ws/executor",
                    proxy=None,
                    open_timeout=10,
                    ping_interval=None,
                ) as ws:
                    # 1-3. 合法注册并收到 device.registered
                    await ws.send(_register_frame(WS_DEVICE_ID))
                    registered = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
                    outcome["registered_type"] = registered.get("type")
                    outcome["registered_device"] = (registered.get("payload") or {}).get("device_id")

                    # 4-5. 发送非 JSON 文本帧：连接不得断开
                    await ws.send("this is not json {{{")
                    await asyncio.sleep(0.5)
                    pong_waiter = await ws.ping()
                    await asyncio.wait_for(pong_waiter, timeout=3.0)
                    outcome["alive_after_invalid_json"] = True

                    # 合法 JSON 但协议字段错误（未知消息类型）：仍按原有隔离逻辑忽略
                    await ws.send(json.dumps({"type": "agent.not-a-real-type", "payload": {}}))
                    await asyncio.sleep(0.3)

                    # 6. 合法 device.heartbeat
                    await ws.send(
                        json.dumps(
                            {
                                "type": "device.heartbeat",
                                "device_id": WS_DEVICE_ID,
                                "payload": {"seq": 1},
                            }
                        )
                    )
                    pong_waiter = await ws.ping()
                    await asyncio.wait_for(pong_waiter, timeout=3.0)
                    outcome["alive_after_heartbeat"] = True
                    # 7. 连接存活且设备仍在线（真实 HTTP 查询，与 WS 连接并发存在）
                    outcome["online_after_heartbeat"] = _device_online(http, WS_DEVICE_ID)
                    outcome["devices_online_after_heartbeat"] = int(
                        http.get("/health").json().get("devices_online") or 0
                    )

                    # 8. 再发一条有可观测副作用的合法消息：task.log 必须真落库
                    await ws.send(
                        json.dumps(
                            {
                                "type": "task.log",
                                "device_id": WS_DEVICE_ID,
                                "task_id": TASK_ID,
                                "payload": {"message": LOG_MARKER, "seq": 7},
                            }
                        )
                    )

                    # 等待服务端处理完消息循环（用 HTTP 侧也无法直接看到 logs，
                    # 这里在当前连接上再 ping 一次确保服务器已回到 receive 循环）
                    await asyncio.sleep(0.8)
                    pong_waiter = await ws.ping()
                    await asyncio.wait_for(pong_waiter, timeout=3.0)
                    outcome["alive_after_task_log"] = True

                    # 9. 正常关闭：应走清理逻辑（设备下线）
                    await ws.close()
                    await asyncio.sleep(0.6)
                return outcome

            outcome = asyncio.run(scenario())
            assert outcome["registered_type"] == "device.registered", outcome
            assert outcome["registered_device"] == WS_DEVICE_ID, outcome
            assert outcome["alive_after_invalid_json"] is True
            assert outcome["alive_after_heartbeat"] is True
            assert outcome["online_after_heartbeat"] is True, outcome
            assert outcome["devices_online_after_heartbeat"] == 1, outcome
            assert outcome["alive_after_task_log"] is True

            # 7. 设备仍在线（在正常关闭之前测量：关闭后应为离线）
            # 由于上面 scenario 已关闭连接，这里用日志与数据库回看：
            # —— task.log 已落库，证明消息循环在非法帧后仍在工作
            conn = sqlite3.connect(db_path, timeout=10)
            try:
                rows = conn.execute(
                    "SELECT task_id, device_id, message FROM execution_logs "
                    "WHERE task_id = ? AND message = ?",
                    (TASK_ID, LOG_MARKER),
                ).fetchall()
            finally:
                conn.close()
            assert rows == [(TASK_ID, WS_DEVICE_ID, LOG_MARKER)], rows

            # 9. 正常关闭后注册表/在线态已清理
            deadline = time.monotonic() + 10.0
            online: bool | None = True
            while time.monotonic() < deadline:
                online = _device_online(http, WS_DEVICE_ID)
                if online in (False, None):
                    break
                time.sleep(0.2)
            assert online in (False, None), f"关闭连接后设备仍在线: online={online}"

            # 服务端日志：确认非法帧被忽略而不是连接异常
            logs = cloud.logs()
            assert "收到非 JSON WebSocket 文本帧，忽略" in logs, logs[-2000:]
            assert "执行器断开" in logs, logs[-2000:]
            assert "执行器连接异常" not in logs, logs[-2000:]
    finally:
        if cloud is not None:
            cloud.stop()


def test_invalid_json_as_first_register_frame_cannot_bypass_registration(tmp_path: Path) -> None:
    bin_dir = install_fake_claude(tmp_path)
    agents_yaml = write_agents_yaml(tmp_path)
    db_path = tmp_path / "ws_first.db"
    port = free_port()
    base_url = f"http://127.0.0.1:{port}"
    env = build_process_env(
        bin_dir=bin_dir,
        agents_yaml=agents_yaml,
        db_path=db_path,
        checkpoint_db=tmp_path / "checkpoints.db",
        idempotency_db=tmp_path / "idempotency.db",
        extra={"ALLOWED_ROOTS": str(tmp_path)},
    )
    cloud = None
    try:
        cloud = start_uvicorn(port, env, tmp_path / "cloud.log")
        wait_for_health(cloud, base_url, E2E_API_TOKEN, timeout=30.0)

        async def scenario() -> dict[str, Any]:
            outcome: dict[str, Any] = {"closed": False, "close_code": None}
            ws = await __import__("websockets").connect(
                f"ws://127.0.0.1:{port}/ws/executor",
                proxy=None,
                open_timeout=10,
                ping_interval=None,
            )
            try:
                # 第一帧（注册握手阶段）就发非法 JSON
                await ws.send("not-json-before-register {{{")
                try:
                    await asyncio.wait_for(ws.recv(), timeout=8.0)
                    outcome["unexpected_frame"] = True
                except Exception as exc:  # noqa: BLE001 - 连接被服务端关闭是预期结果
                    outcome["closed"] = True
                    outcome["close_exc"] = type(exc).__name__
                    outcome["close_code"] = getattr(ws, "close_code", None)
                # 即使紧跟一条合法 register，也不得在同一连接上补注册
                try:
                    await ws.send(_register_frame(WS_DEVICE_ID))
                except Exception:  # noqa: BLE001 - 连接已关闭时发送失败是预期
                    pass
                await asyncio.sleep(0.5)
            finally:
                try:
                    await ws.close()
                except Exception:
                    pass
            return outcome

        outcome = asyncio.run(scenario())
        assert outcome["closed"] is True, outcome
        # 不得绕过注册校验：该设备不能在在线列表里，也不能被写入设备表
        with httpx.Client(
            base_url=base_url,
            headers={"X-API-Token": E2E_API_TOKEN},
            timeout=10.0,
            trust_env=False,
        ) as http:
            response = http.get("/api/devices")
            assert response.status_code == 200, response.text
            devices = response.json()
            assert all(item.get("device_id") != WS_DEVICE_ID for item in devices), devices
            health = http.get("/health").json()
            assert int(health.get("devices_online") or 0) == 0, health

        logs = cloud.logs()
        assert (
            "注册消息不符合协议，拒绝连接（错误类型：JSONDecodeError）" in logs
        ), logs[-2000:]
        assert "执行器连接异常" not in logs, logs[-2000:]
        assert "收到非 JSON WebSocket 文本帧，忽略" not in logs, logs[-2000:]
    finally:
        if cloud is not None:
            cloud.stop()
