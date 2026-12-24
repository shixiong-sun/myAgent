"""真实 WebSocket 集成：未知消息类型/非法注册的敏感输入不得进入云端日志。

真实 uvicorn 子进程 + 真实 TCP WebSocket 客户端 + 真实 /ws/executor 路由 + 真实 SQLite + 真实服务端日志文件。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

import httpx
import websockets
from websockets.exceptions import ConnectionClosed

from tests.integration_tests.real_process_helpers import (
    E2E_API_TOKEN,
    E2E_DEVICE_TOKEN,
    build_process_env,
    free_port,
    insert_approved_task,
    start_uvicorn,
    wait_for_health,
    write_agents_yaml,
)

DEVICE_ID = "ws_log_redaction_dev"
SECRET_TOKEN = "UNKNOWN_TYPE_SECRET_TOKEN_9f3a"
PAYLOAD_SECRET = "PAYLOAD_SECRET_MARKER_b2e8"
UNKNOWN_TYPE = "agent.UNKNOWN_SECRET_TYPE_7c1d"
REGISTER_SECRET = "REGISTER_SECRET_MARKER_3d9e"
HEADERS = {"X-API-Token": E2E_API_TOKEN}


def _register_frame(device_id: str = DEVICE_ID, **overrides: Any) -> str:
    payload: dict[str, Any] = {
        "device_id": device_id,
        "name": "ws-log-test",
        "hostname": "test-host",
        "platform": "macOS",
        "token": E2E_DEVICE_TOKEN,
        "capabilities": [],
        "agent_ids": [],
        "active_runs": [],
    }
    payload.update(overrides)
    return json.dumps({"type": "device.register", "payload": payload})


def _device_online(http: httpx.Client, device_id: str) -> bool | None:
    response = http.get("/api/devices")
    assert response.status_code == 200, response.text
    for item in response.json():
        if item.get("device_id") == device_id:
            return bool(item.get("online"))
    return None


def _start_cloud(tmp_path: Path) -> tuple[Any, int, str, Path, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    agents_yaml = write_agents_yaml(tmp_path)
    db_path = tmp_path / "ws_log.db"
    port = free_port()
    base_url = f"http://127.0.0.1:{port}"
    env = build_process_env(
        bin_dir=bin_dir,
        agents_yaml=agents_yaml,
        db_path=db_path,
        checkpoint_db=tmp_path / "checkpoints.db",
        idempotency_db=tmp_path / "idem.db",
        extra={"ALLOWED_ROOTS": str(tmp_path)},
    )
    log_path = tmp_path / "cloud.log"
    cloud = start_uvicorn(port, env, log_path)
    wait_for_health(cloud, base_url, E2E_API_TOKEN, timeout=40.0)
    return cloud, port, base_url, db_path, log_path


def test_unknown_message_type_log_redacted_and_connection_kept(tmp_path: Path) -> None:
    """未知消息类型含伪造敏感标记：连接保持、心跳/日志照常、日志脱敏、正常关闭清理。"""
    cloud, port, base_url, db_path, log_path = _start_cloud(tmp_path)
    task_id = "task_ws_log_redaction"
    try:
        (tmp_path / "work").mkdir(exist_ok=True)
        insert_approved_task(
            db_path, task_id=task_id, subtasks=[], working_directory=str(tmp_path / "work")
        )

        with httpx.Client(
            base_url=base_url, headers=HEADERS, timeout=10.0, trust_env=False
        ) as http:
            assert _device_online(http, DEVICE_ID) is None

            async def scenario() -> dict[str, Any]:
                out: dict[str, Any] = {}
                async with websockets.connect(
                    f"ws://127.0.0.1:{port}/ws/executor",
                    proxy=None,
                    ping_interval=None,
                    open_timeout=10,
                ) as ws:
                    # 1-3. 正常注册并收到 device.registered
                    await ws.send(_register_frame())
                    registered = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
                    out["registered_type"] = registered.get("type")
                    out["registered_device"] = (registered.get("payload") or {}).get("device_id")

                    # 4-6. 合法 JSON 但消息类型不存在；payload 中带伪造敏感标记
                    frame = {
                        "type": UNKNOWN_TYPE,
                        "payload": {"note": SECRET_TOKEN, "more": PAYLOAD_SECRET},
                    }
                    await ws.send(json.dumps(frame))
                    await asyncio.sleep(0.6)

                    # 7. ping/pong 确认连接仍存活
                    pong = await ws.ping()
                    await asyncio.wait_for(pong, timeout=3.0)
                    out["alive_after_unknown_type"] = True
                    out["online_after_unknown_type"] = _device_online(http, DEVICE_ID)

                    # 8. 合法 device.heartbeat
                    await ws.send(
                        json.dumps(
                            {
                                "type": "device.heartbeat",
                                "device_id": DEVICE_ID,
                                "payload": {"seq": 1},
                            }
                        )
                    )
                    await asyncio.sleep(0.3)
                    pong = await ws.ping()
                    await asyncio.wait_for(pong, timeout=3.0)
                    out["alive_after_heartbeat"] = True
                    out["online_after_heartbeat"] = _device_online(http, DEVICE_ID)

                    # 9-10. 合法 task.log 真落库
                    log_marker = "ws-log-redaction-row-ok"
                    await ws.send(
                        json.dumps(
                            {
                                "type": "task.log",
                                "device_id": DEVICE_ID,
                                "task_id": task_id,
                                "payload": {"message": log_marker, "seq": 4},
                            }
                        )
                    )
                    await asyncio.sleep(0.6)
                    con = sqlite3.connect(db_path, timeout=10)
                    try:
                        rows = con.execute(
                            "SELECT task_id, device_id, message FROM execution_logs "
                            "WHERE task_id=? AND message=?",
                            (task_id, log_marker),
                        ).fetchall()
                    finally:
                        con.close()
                    out["task_log_persisted"] = rows == [(task_id, DEVICE_ID, log_marker)]

                    # 11. 正常关闭
                    await ws.close()
                    await asyncio.sleep(0.8)
                return out

            result = asyncio.run(scenario())
            assert result["registered_type"] == "device.registered", result
            assert result["registered_device"] == DEVICE_ID, result
            assert result["alive_after_unknown_type"] is True
            assert result["online_after_unknown_type"] is True
            assert result["alive_after_heartbeat"] is True
            assert result["online_after_heartbeat"] is True
            assert result["task_log_persisted"] is True

            # 12. 正常关闭后设备离线清理执行
            deadline = time.monotonic() + 10.0
            online: bool | None = True
            while time.monotonic() < deadline:
                online = _device_online(http, DEVICE_ID)
                if online in (False, None):
                    break
                time.sleep(0.2)
            assert online in (False, None), f"关闭后设备仍在线: {online}"

        logs = log_path.read_text(encoding="utf-8", errors="replace")
        # 固定告警仍在，且带异常类型（可诊断）
        assert "收到无法解析的 WebSocket 消息，忽略（错误类型：ValidationError）" in logs
        assert "执行器断开" in logs
        # 全部伪造敏感内容、原始 JSON、未知类型、ValidationError 输入详情都不得出现
        for forbidden in (
            SECRET_TOKEN,
            PAYLOAD_SECRET,
            UNKNOWN_TYPE,
            "UNKNOWN_SECRET_TYPE",
            '"payload"',
            "input_value",
            "ValidationError:",
            "errors.pydantic.dev",
        ):
            assert forbidden not in logs, f"日志泄漏了 {forbidden!r}\n{logs[-2000:]}"
        assert "执行器连接异常" not in logs, logs[-2000:]
    finally:
        cloud.stop()


def test_invalid_registration_secret_not_logged_and_connection_rejected(
    tmp_path: Path,
) -> None:
    """非法注册消息（校验失败/非 JSON）里含敏感标记：拒绝连接、不注册设备、日志不泄漏。"""
    cloud, port, base_url, _db_path, log_path = _start_cloud(tmp_path)
    try:
        with httpx.Client(
            base_url=base_url, headers=HEADERS, timeout=10.0, trust_env=False
        ) as http:
            async def expect_server_close(frame: str, label: str) -> int:
                """发送非法注册帧，期望服务端主动关闭连接并返回服务端 close code。

                - 必须收到服务端 close 帧（ConnectionClosed 且 rcvd 非空）；
                - 接收超时、连接异常（无 close 帧）、收到数据帧都视为失败，
                  不得把超时/任意异常当成「预期关闭」。
                """
                async with websockets.connect(
                    f"ws://127.0.0.1:{port}/ws/executor",
                    proxy=None,
                    ping_interval=None,
                    open_timeout=10,
                ) as ws:
                    await ws.send(frame)
                    try:
                        received = await asyncio.wait_for(ws.recv(), timeout=8.0)
                    except ConnectionClosed as exc:
                        rcvd = exc.rcvd
                        assert rcvd is not None, f"{label}: 连接断开但服务端未发送 close 帧"
                        assert rcvd.code == 4001, (
                            f"{label}: 期望服务端 close code=4001，实际 {rcvd.code}"
                        )
                        return int(rcvd.code)
                    except asyncio.TimeoutError as exc:
                        raise AssertionError(
                            f"{label}: 服务端未在 8s 内关闭连接（超时不是预期关闭）"
                        ) from exc
                    raise AssertionError(
                        f"{label}: 预期服务端以 4001 关闭连接，却收到数据帧：{str(received)[:120]}"
                    )

            # 1) 合法 JSON 但注册 payload 字段类型非法（error 详情里含 marker）
            bad_register = _register_frame(
                "ws_dev_bad_payload", capabilities=REGISTER_SECRET
            )
            code1 = asyncio.run(
                expect_server_close(bad_register, "非法注册 payload(ValidationError)")
            )
            # 2) 首帧就是非 JSON 文本且含 marker
            code2 = asyncio.run(
                expect_server_close(
                    "not json " + REGISTER_SECRET + " {{{", "非法 JSON 首帧(JSONDecodeError)"
                )
            )
            assert code1 == 4001
            assert code2 == 4001
            # 两个设备都不得注册在线
            devices = http.get("/api/devices").json()
            ids = {item.get("device_id") for item in devices}
            assert "ws_dev_bad_payload" not in ids
            assert "ws_dev_bad_json" not in ids
            assert int(http.get("/health").json().get("devices_online") or 0) == 0

        logs = log_path.read_text(encoding="utf-8", errors="replace")
        assert "注册消息不符合协议，拒绝连接（错误类型：ValidationError）" in logs
        assert "注册消息不符合协议，拒绝连接（错误类型：JSONDecodeError）" in logs
        assert REGISTER_SECRET not in logs, logs[-2000:]
        assert "input_value" not in logs
        assert "not json" not in logs
        assert "errors.pydantic.dev" not in logs
    finally:
        cloud.stop()
