"""PR #16 真实 Mac E2E 场景 A-F。用法：python scenarios_16.py A|B|C|D|E|F"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness as h  # noqa: E402

OUT_ROOT = h.SCRATCH / "scenarios16"


def now() -> float:
    return round(time.monotonic(), 3)


async def wait_registered(timeout: float = 40.0) -> None:
    from agent.services.registry import registry

    await h.wait_until(lambda: registry.get(h.DEVICE_ID) is not None, timeout, 0.2, "device registered")


async def wait_run_registered(timeout: float = 45.0) -> str:
    from agent.agents.adapters.host import agent_run_broker

    await h.wait_until(lambda: agent_run_broker.pending_count() > 0, timeout, 0.2, "run registered")
    return next(iter(agent_run_broker._pending))


async def wait_terminal(cloud: h.Cloud, task_id: str, timeout: float = 90.0) -> dict[str, Any]:
    terminal = {"cancelled", "succeeded", "failed", "partial", "rejected"}
    deadline = time.monotonic() + timeout
    state: dict[str, Any] = {}
    while time.monotonic() < deadline:
        state = await cloud.task_state(task_id)
        if state["task_status"] in terminal:
            return state
        await asyncio.sleep(0.2)
    return state


def stub_procs_alive(copy_root: Path, sleep_seconds: str | None = None) -> list[str]:
    patterns = [str(copy_root / "bin" / "hermes")]
    if sleep_seconds:
        patterns.append(f"sleep {sleep_seconds}")
    found: list[str] = []
    for pattern in patterns:
        out = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True)
        if out.stdout.strip():
            found.append(pattern)
    return found


def summarize_proxy(proxy: h.Proxy) -> dict[str, Any]:
    return {
        "logs_from_host": proxy.state["logs_from_host"],
        "distinct_log_ids": len(proxy.state["distinct_log_ids"]),
        "acks_to_host": proxy.state["acks_to_host"],
        "acks_dropped": proxy.state["acks_dropped"],
        "agent_run_payloads": proxy.state["agent_run_payloads"][-3:],
        "agent_started_payloads": proxy.state["agent_started_payloads"][-3:],
        "agent_completed_payloads": proxy.state["agent_completed_payloads"][-3:],
        "agent_failed_payloads": proxy.state["agent_failed_payloads"][-5:],
        "agent_cancelled_payloads": proxy.state["agent_cancelled_payloads"][-3:],
        "agent_cancel_payloads": proxy.state["agent_cancel_payloads"][-3:],
        "relay_errors": proxy.state["relay_errors"][:5],
    }


async def scenario_a(port: int, proxy_port: int) -> dict[str, Any]:
    """A. 正常执行：真实任务全链路成功。"""
    out = OUT_ROOT / "A_normal"
    root = h.SCRATCH / "A16"
    h.clean_root(root)
    copy_root = h.prepare_repo_copy(root / "repo-copy", stub_lines=60, stub_delay="0.01")
    spool = root / "spool.sqlite3"
    cloud = h.Cloud(root, port)
    proxy = h.Proxy(proxy_port, port)
    executor = None
    timeline: list[dict[str, Any]] = []
    try:
        await cloud.start()
        await proxy.start()
        executor = h.start_executor(copy_root, proxy_port, spool, out / "executor.log", 60, "0.01")
        await wait_registered()
        task_id = await cloud.seed_and_dispatch()
        run_id = await wait_run_registered()
        timeline.append({"t": now(), "event": "run_registered", "task_id": task_id, "run_id": run_id})
        state = await wait_terminal(cloud, task_id, 90)
        timeline.append({"t": now(), "event": "task_terminal", "state": state})
        cloud_stats = cloud.cloud_log_stats()
        result = {
            "scenario": "A_normal_execution",
            "task_id": task_id,
            "run_id": run_id,
            "final_state": state,
            "cloud_stats": cloud_stats,
            "proxy": summarize_proxy(proxy),
            "spool_final": h.spool_stats(spool),
            "executor_alive": executor.poll() is None,
            "timeline": timeline,
            "pass": bool(
                state.get("task_status") == "succeeded"
                and all(r["status"] in ("completed", "succeeded") for r in state.get("runs", []))
                and cloud_stats["rows_with_source_event_id"] >= 60
                and cloud_stats["duplicate_groups"] == 0
                and proxy.state["agent_completed_payloads"]
                and proxy.state["agent_run_payloads"]
            ),
        }
    finally:
        h.kill_process(executor)
        await proxy.close()
        await cloud.stop()
    h.write_json(out / "result.json", result)
    print(json.dumps({k: result[k] for k in ("scenario", "pass", "final_state", "cloud_stats", "proxy")}, ensure_ascii=False)[:1500])
    return result


async def scenario_b(port: int, proxy_port: int) -> dict[str, Any]:
    """B. 非法 Run 消息：不启动子进程、明确错误、不污染连接、后续合法任务仍可执行。"""
    out = OUT_ROOT / "B_invalid_run"
    root = h.SCRATCH / "B16"
    h.clean_root(root)
    copy_root = h.prepare_repo_copy(root / "repo-copy", stub_lines=10, stub_delay="0.01")
    spool = root / "spool.sqlite3"
    cloud = h.Cloud(root, port)
    proxy = h.Proxy(proxy_port, port)
    executor = None
    timeline: list[dict[str, Any]] = []
    try:
        await cloud.start()
        await proxy.start()
        executor = h.start_executor(copy_root, proxy_port, spool, out / "executor.log", 10, "0.01")
        await wait_registered()
        malformed = [
            {"run_id": "run_bad_unknown_field", "agent_id": "hermes", "task_id": "task_bad", "unknown_field": 1},
            {"run_id": "run_bad_timeout_str", "agent_id": "hermes", "task_id": "task_bad", "timeout_seconds": "30"},
            {"run_id": "run_bad_timeout_neg", "agent_id": "hermes", "task_id": "task_bad", "timeout_seconds": -1},
            {"agent_id": "hermes", "task_id": "task_bad"},  # 缺 run_id
            {"run_id": "", "agent_id": "hermes"},  # 空 run_id
        ]
        injected = 0
        for payload in malformed:
            injected += await proxy.inject_to_clients(
                {"message_id": f"inject-{injected}", "type": "agent.run", "task_id": "task_bad", "payload": payload}
            )
        timeline.append({"t": now(), "event": "malformed_run_injected", "count": injected})
        await asyncio.sleep(2.0)
        procs_after_bad = stub_procs_alive(copy_root)
        failed_payloads = list(proxy.state["agent_failed_payloads"])
        started_after_bad = list(proxy.state["agent_started_payloads"])
        timeline.append({
            "t": now(),
            "event": "after_malformed",
            "stub_procs": procs_after_bad,
            "agent_started_count": len(started_after_bad),
            "agent_failed_count": len(failed_payloads),
        })
        # 后续合法任务仍可执行
        task_id = await cloud.seed_and_dispatch()
        run_id = await wait_run_registered()
        state = await wait_terminal(cloud, task_id, 60)
        cloud_stats = cloud.cloud_log_stats()
        result = {
            "scenario": "B_invalid_run_payloads",
            "injected": injected,
            "stub_procs_after_malformed": procs_after_bad,
            "agent_started_after_malformed": started_after_bad,
            "agent_failed_after_malformed": failed_payloads,
            "valid_task_after_malformed": {
                "task_id": task_id,
                "run_id": run_id,
                "final_state": state,
                "cloud_stats": cloud_stats,
            },
            "proxy": summarize_proxy(proxy),
            "executor_alive": executor.poll() is None,
            "timeline": timeline,
            "pass": bool(
                procs_after_bad == []
                and len(started_after_bad) == 0
                and len(failed_payloads) == 3
                and all("不符合协议" in p.get("error", "") and p.get("meta", {}).get("protocol_error") is True for p in failed_payloads)
                and state.get("task_status") == "succeeded"
                and cloud_stats["duplicate_groups"] == 0
            ),
        }
    finally:
        h.kill_process(executor)
        await proxy.close()
        await cloud.stop()
    h.write_json(out / "result.json", result)
    print(json.dumps({k: result[k] for k in ("scenario", "pass", "stub_procs_after_malformed", "agent_started_after_malformed", "agent_failed_after_malformed")}, ensure_ascii=False)[:1200])
    return result


async def scenario_c(port: int, proxy_port: int) -> dict[str, Any]:
    """C. 真实取消：长时间子进程被取消，真实进程树退出，stopped 是 bool。"""
    out = OUT_ROOT / "C_cancel"
    root = h.SCRATCH / "C16"
    h.clean_root(root)
    copy_root = h.prepare_repo_copy(root / "repo-copy", stub_lines=1, stub_delay="0.01", stub_sleep="60")
    spool = root / "spool.sqlite3"
    cloud = h.Cloud(root, port)
    proxy = h.Proxy(proxy_port, port)
    executor = None
    timeline: list[dict[str, Any]] = []
    try:
        await cloud.start()
        await proxy.start()
        executor = h.start_executor(copy_root, proxy_port, spool, out / "executor.log", 1, "0.01")
        await wait_registered()
        task_id = await cloud.seed_and_dispatch()
        run_id = await wait_run_registered()
        await h.wait_until(lambda: len(proxy.state["agent_started_payloads"]) >= 1, 20, 0.1, "agent.started")
        await asyncio.sleep(0.8)
        procs_before = stub_procs_alive(copy_root, sleep_seconds="60")
        timeline.append({"t": now(), "event": "before_cancel", "procs": procs_before})
        import httpx

        t0 = time.monotonic()
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", headers={"X-API-Token": h.API_TOKEN}, timeout=20.0
        ) as http:
            resp = await http.post(f"/api/tasks/{task_id}/cancel")
        timeline.append({"t": now(), "event": "cancel_http", "status": resp.status_code})
        state = await wait_terminal(cloud, task_id, 45)
        cancel_latency = round(time.monotonic() - t0, 2)
        await asyncio.sleep(1.0)
        procs_after = stub_procs_alive(copy_root, sleep_seconds="60")
        cancelled_payloads = list(proxy.state["agent_cancelled_payloads"])
        cancel_sent = list(proxy.state["agent_cancel_payloads"])
        result = {
            "scenario": "C_real_cancel",
            "task_id": task_id,
            "run_id": run_id,
            "cancel_latency_seconds": cancel_latency,
            "final_state": state,
            "processes_before_cancel": procs_before,
            "processes_after_cancel": procs_after,
            "agent_cancel_payloads": cancel_sent,
            "agent_cancelled_payloads": cancelled_payloads,
            "executor_alive": executor.poll() is None,
            "proxy": summarize_proxy(proxy),
            "timeline": timeline,
            "pass": bool(
                state.get("task_status") == "cancelled"
                and procs_before
                and procs_after == []
                and cancel_sent
                and cancelled_payloads
                and all(p.get("run_id") == run_id for p in cancel_sent)
                and isinstance(cancelled_payloads[-1].get("stopped"), bool)
                and cancelled_payloads[-1]["stopped"] is True
            ),
        }
    finally:
        h.kill_process(executor)
        await proxy.close()
        await cloud.stop()
    h.write_json(out / "result.json", result)
    print(json.dumps({k: result[k] for k in ("scenario", "pass", "cancel_latency_seconds", "processes_before_cancel", "processes_after_cancel", "agent_cancelled_payloads", "final_state")}, ensure_ascii=False)[:1200])
    return result


async def scenario_d(port: int, proxy_port: int) -> dict[str, Any]:
    """D. 畸形消息隔离：真实 WS 连接上逐类发送畸形帧，观察连接是否存活与后续合法消息是否仍被处理。"""
    out = OUT_ROOT / "D_malformed_isolation"
    root = h.SCRATCH / "D16"
    h.clean_root(root)
    cloud = h.Cloud(root, port)
    timeline: list[dict[str, Any]] = []
    frame_outcomes: list[dict[str, Any]] = []
    try:
        await cloud.start()
        from agent.agents.adapters.host import agent_run_broker

        delivered: list[tuple[str, str]] = []

        async def fresh_ws() -> Any:
            agent_run_broker.forget("run_raw")
            delivered.clear()
            future = agent_run_broker.register(
                "run_raw", "dev_raw", 30, on_event=lambda k, m: delivered.append((k, m))
            )
            cancel_future = agent_run_broker.begin_cancel("run_raw")
            ws = await h.start_raw_ws(out / "registered.json", port)
            return ws, future, cancel_future

        async def probe_alive(ws: Any) -> tuple[bool, str | None]:
            """用真实 ping/pong 判定 TCP/WS 连接是否仍然活着（避免 ws.open 缓存失真）。"""
            try:
                pong = await ws.ping()
                await asyncio.wait_for(pong, timeout=1.0)
                return True, None
            except Exception as exc:  # noqa: BLE001
                return False, f"{type(exc).__name__}: {str(exc)[:160]}"

        malformed_frames: list[tuple[str, str]] = [
            ("non_json_text", "not json at all {{{"),
            ("unknown_message_type", json.dumps({"type": "agent.bogus", "payload": {}})),
            ("completed_missing_run_id", json.dumps({"type": "agent.completed", "payload": {}})),
            (
                "cancelled_string_stopped",
                json.dumps({"type": "agent.cancelled", "payload": {"run_id": "run_raw", "stopped": "true"}}),
            ),
            (
                "cancelled_int_stopped",
                json.dumps({"type": "agent.cancelled", "payload": {"run_id": "run_raw", "stopped": 1}}),
            ),
            ("log_missing_run_id", json.dumps({"type": "agent.log", "payload": {"message": "missing-run-id"}})),
            (
                "started_unknown_field",
                json.dumps({"type": "agent.started", "payload": {"run_id": "run_raw", "extra": 1}}),
            ),
            ("failed_missing_error", json.dumps({"type": "agent.failed", "payload": {"run_id": "run_raw"}})),
        ]
        for label, frame in malformed_frames:
            ws, future, cancel_future = await fresh_ws()
            open_before, _ = await probe_alive(ws)
            await ws.send(frame)
            await asyncio.sleep(0.5)
            alive, dead_reason = await probe_alive(ws)
            early_future_done = future.done()
            early_cancel_done = cancel_future.done() if cancel_future else None
            valid_after = None
            closed_error = None if alive else dead_reason
            if alive:
                try:
                    await ws.send(
                        json.dumps(
                            {
                                "type": "agent.log",
                                "device_id": "dev_raw",
                                "task_id": "task_raw",
                                "payload": {"run_id": "run_raw", "message": f"valid-after-{label}", "agent_id": "hermes"},
                            }
                        )
                    )
                    await ws.send(
                        json.dumps(
                            {
                                "type": "agent.cancelled",
                                "device_id": "dev_raw",
                                "payload": {"run_id": "run_raw", "stopped": True},
                            }
                        )
                    )
                    await asyncio.sleep(0.5)
                    alive2, dead_reason2 = await probe_alive(ws)
                    valid_after = {
                        "delivered": list(delivered),
                        "future_done": future.done(),
                        "cancel_done": cancel_future.done() if cancel_future else None,
                        "cancel_result": cancel_future.result()
                        if cancel_future is not None and cancel_future.done() and not cancel_future.cancelled()
                        else None,
                        "alive_after_valid": alive2,
                        "dead_reason": dead_reason2,
                    }
                except Exception as exc:  # noqa: BLE001
                    valid_after = {"send_error": f"{type(exc).__name__}: {str(exc)[:160]}"}
            frame_outcomes.append(
                {
                    "frame_kind": label,
                    "frame": frame,
                    "open_before": open_before,
                    "connection_survived_malformed": alive,
                    "closed_error": closed_error,
                    "malformed_early_settle": early_future_done,
                    "malformed_early_cancel_settle": early_cancel_done,
                    "valid_after_malformed": valid_after,
                }
            )
            try:
                await ws.close()
            except Exception:
                pass
        reconnect_ok = False
        try:
            ws2 = await h.start_raw_ws(out / "reconnect_registered.json", port)
            reconnect_ok, _ = await probe_alive(ws2)
            await ws2.close()
        except Exception as exc:  # noqa: BLE001
            timeline.append({"t": now(), "event": "reconnect_error", "error": str(exc)})
        json_frames = [o for o in frame_outcomes if o["frame_kind"] != "non_json_text"]
        json_all_isolated = all(
            o["connection_survived_malformed"]
            and o["valid_after_malformed"]
            and o["valid_after_malformed"].get("delivered") == [("log", f"valid-after-{o['frame_kind']}")]
            and o["valid_after_malformed"].get("cancel_done") is True
            and o["valid_after_malformed"].get("cancel_result") is True
            and o["valid_after_malformed"].get("alive_after_valid") is True
            and o["malformed_early_settle"] is False
            and o["malformed_early_cancel_settle"] is False
            for o in json_frames
        )
        non_json = next(o for o in frame_outcomes if o["frame_kind"] == "non_json_text")
        result = {
            "scenario": "D_malformed_message_isolation",
            "frame_outcomes": frame_outcomes,
            "json_malformed_all_isolated": json_all_isolated,
            "non_json_frame_closes_connection": not non_json["connection_survived_malformed"],
            "non_json_frame_detail": non_json,
            "reconnect_after_non_json_ok": reconnect_ok,
            "timeline": timeline,
            "pass": bool(json_all_isolated and reconnect_ok),
            "observations": [] if non_json["connection_survived_malformed"] else [
                "非 JSON 文本帧触发云端 websocket.receive_json() 抛 JSONDecodeError，未捕获地结束整条设备连接（服务端仍存活，可重连）；见 src/agent/api/routes/ws.py:413（PR12 基线已有同代码，非 PR16 引入）"
            ],
        }
        agent_run_broker.forget("run_raw")
    finally:
        await cloud.stop()
    h.write_json(out / "result.json", result)
    print(json.dumps({k: result[k] for k in ("scenario", "pass", "json_malformed_all_isolated", "non_json_frame_closes_connection", "reconnect_after_non_json_ok")}, ensure_ascii=False))
    print("frames:", json.dumps([{ "k": o["frame_kind"], "alive": o["connection_survived_malformed"], "err": o["closed_error"]} for o in frame_outcomes], ensure_ascii=False)[:900])
    return result


async def scenario_e(port: int, proxy_port: int) -> dict[str, Any]:
    """E. 小数超时：真实执行器接收含小数 timeout 的合法 agent.run，观察真实超时行为。"""
    out = OUT_ROOT / "E_fractional_timeout"
    root = h.SCRATCH / "E16"
    h.clean_root(root)
    copy_root = h.prepare_repo_copy(root / "repo-copy", stub_lines=1, stub_delay="0.01", stub_sleep="8")
    spool = root / "spool.sqlite3"
    cloud = h.Cloud(root, port)
    proxy = h.Proxy(proxy_port, port)
    executor = None
    timeline: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []
    try:
        await cloud.start()
        await proxy.start()
        executor = h.start_executor(copy_root, proxy_port, spool, out / "executor.log", 1, "0.01")
        await wait_registered()
        for idx, timeout_value in enumerate((0.05, 0.5, 1.5)):
            run_id = f"run_frac_{idx}"
            await proxy.inject_to_clients(
                {
                    "type": "agent.run",
                    "task_id": f"task_frac_{idx}",
                    "payload": {
                        "run_id": run_id,
                        "agent_id": "hermes",
                        "task_id": f"task_frac_{idx}",
                        "subtask_id": "",
                        "prompt": "x",
                        "capability": "general_task",
                        "timeout_seconds": timeout_value,
                        "context": {},
                    },
                }
            )
            t0 = time.monotonic()
            agent_failed: dict[str, Any] | None = None
            while time.monotonic() - t0 < 15:
                for payload in proxy.state["agent_failed_payloads"]:
                    if payload.get("run_id") == run_id:
                        agent_failed = payload
                        break
                if agent_failed is not None:
                    break
                await asyncio.sleep(0.05)
            duration = round(time.monotonic() - t0, 2)
            entry = {
                "requested_timeout_seconds": timeout_value,
                "run_id": run_id,
                "observed_duration_s": duration,
                "agent_failed_payload": agent_failed,
                "error": (agent_failed or {}).get("error"),
            }
            results.append(entry)
            timeline.append({"t": now(), "event": "timeout_case", **entry})
            await asyncio.sleep(0.3)
        # 解析错误消息里的秒数（证明 HostRunner 保留小数，而不是被 int 截断）
        error_seconds = []
        for entry in results:
            err = entry.get("error") or ""
            error_seconds.append(err)
        result = {
            "scenario": "E_fractional_timeout",
            "cases": results,
            "executor_alive": executor.poll() is None,
            "note": "CLI 适配器对子进程等待使用 max(1, timeout_seconds) 下限（既有实现），见 agents/adapters/cli.py:325；小数仍保留在错误文案与 HostRunner/AgentRequest 中",
            "errors": error_seconds,
            "timeline": timeline,
            "pass": bool(
                all(entry["agent_failed_payload"] for entry in results)
                and "0.05" in (results[0].get("error") or "")
                and "0.5" in (results[1].get("error") or "")
                and "1.5" in (results[2].get("error") or "")
            ),
        }
    finally:
        h.kill_process(executor)
        await proxy.close()
        await cloud.stop()
    h.write_json(out / "result.json", result)
    print(json.dumps({k: result[k] for k in ("scenario", "pass", "errors")}, ensure_ascii=False)[:800])
    return result


async def scenario_f(port: int, proxy_port: int) -> dict[str, Any]:
    """F. 断线重连与 spool ACK：未 ACK 补传、已 ACK 不重发、云端无重复、spool 状态正确。"""
    out = OUT_ROOT / "F_reconnect_spool"
    root = h.SCRATCH / "F16"
    h.clean_root(root)
    copy_root = h.prepare_repo_copy(root / "repo-copy", stub_lines=80, stub_delay="0.02")
    spool = root / "spool.sqlite3"
    cloud = h.Cloud(root, port)
    proxy = h.Proxy(proxy_port, port)
    executor = None
    timeline: list[dict[str, Any]] = []
    try:
        await cloud.start()
        await proxy.start()
        executor = h.start_executor(copy_root, proxy_port, spool, out / "executor.log", 80, "0.02")
        await wait_registered()
        task_id = await cloud.seed_and_dispatch()
        run_id = await wait_run_registered()
        # 先让少量日志正常 ACK，然后丢弃 ACK 并断开网络
        await h.wait_until(lambda: cloud.cloud_log_stats()["rows_with_source_event_id"] >= 6, 60, 0.2, "6 logs acked")
        pre_acked_ids = {str(p.get("log_id")) for p in proxy.state["ack_payloads"] if p.get("log_id")}
        proxy.state["drop_ack"] = True
        await proxy.cut()
        timeline.append({"t": now(), "event": "drop_ack_and_cut"})
        # 等 Agent 输出结束 & spool 稳定
        prev = -1
        stable = 0
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            stats = h.spool_stats(spool)
            if stats["count"] == prev:
                stable += 1
                if stable >= 6:
                    break
            else:
                stable = 0
            prev = stats["count"]
            await asyncio.sleep(0.5)
        spool_before = h.spool_stats(spool)
        spool_ids_before = set(spool_before["ids"])
        cloud_before = cloud.cloud_log_stats()
        cloud_ids_before = cloud.cloud_source_ids() if hasattr(cloud, "cloud_source_ids") else set()
        timeline.append({"t": now(), "event": "offline_spool_stable", "spool_count": spool_before["count"], "cloud": cloud_before})
        resend_start = len(proxy.state["log_ids_from_host"])
        # 恢复网络 + 恢复 ACK
        proxy.restore()
        proxy.state["drop_ack"] = False
        timeline.append({"t": now(), "event": "restore"})
        await h.wait_until(lambda: h.spool_stats(spool)["count"] == 0, 120, 0.3, "spool drained")
        timeline.append({"t": now(), "event": "spool_drained"})
        cloud_after = cloud.cloud_log_stats()
        resent_ids = {str(e["log_id"]) for e in proxy.state["log_ids_from_host"][resend_start:]}
        result = {
            "scenario": "F_reconnect_spool_ack",
            "task_id": task_id,
            "run_id": run_id,
            "spool_count_offline": spool_before["count"],
            "cloud_before_reconnect": cloud_before,
            "cloud_after_reconnect": cloud_after,
            "resent_ids_count": len(resent_ids),
            "resent_not_in_spool_before": sorted(resent_ids - spool_ids_before)[:20],
            "pre_acked_count": len(pre_acked_ids),
            "resent_pre_acked_ids": sorted(resent_ids & pre_acked_ids)[:20],
            "missing_after_reconnect_count": len(spool_ids_before - (cloud.cloud_source_ids() if hasattr(cloud, "cloud_source_ids") else set())),
            "duplicate_groups": cloud_after["duplicate_groups"],
            "spool_final": h.spool_stats(spool),
            "proxy": summarize_proxy(proxy),
            "timeline": timeline,
            "pass": bool(
                spool_before["count"] > 0
                and len(resent_ids) > 0
                and not (resent_ids - spool_ids_before)
                and not (resent_ids & pre_acked_ids)
                and cloud_after["duplicate_groups"] == 0
                and cloud_after["rows_with_source_event_id"] == cloud_after["distinct_source_event_ids"]
                and h.spool_stats(spool)["count"] == 0
            ),
        }
    finally:
        h.kill_process(executor)
        await proxy.close()
        await cloud.stop()
    h.write_json(out / "result.json", result)
    print(json.dumps({k: result[k] for k in ("scenario", "pass", "spool_count_offline", "cloud_before_reconnect", "cloud_after_reconnect", "resent_ids_count", "resent_not_in_spool_before", "spool_final")}, ensure_ascii=False)[:1200])
    return result


SCEN = {
    "A": (scenario_a, 19210, 19211),
    "B": (scenario_b, 19220, 19221),
    "C": (scenario_c, 19230, 19231),
    "D": (scenario_d, 19240, 19241),
    "E": (scenario_e, 19250, 19251),
    "F": (scenario_f, 19260, 19261),
}

if __name__ == "__main__":
    which = sys.argv[1]
    fn, port, proxy_port = SCEN[which]
    asyncio.run(fn(port, proxy_port))
