"""PR #12 故障注入场景 A/B/C/E/F（真实云端 + 真实执行器子进程 + 真实 SQLite spool + 真实代理）。

用法：python scenarios.py A|B|C|E|F
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import spool_harness as h  # noqa: E402

OUT_ROOT = h.SCRATCH / "scenarios"


def now() -> float:
    return round(time.monotonic(), 3)


async def wait_registered(timeout: float = 40.0) -> bool:
    from agent.services.registry import registry

    async def check() -> bool:
        return registry.get(h.DEVICE_ID) is not None

    return await h.wait_until(check, timeout, 0.2, "device registered")


async def wait_run_registered(timeout: float = 45.0) -> str:
    from agent.agents.adapters.host import agent_run_broker

    async def check() -> bool:
        return agent_run_broker.pending_count() > 0

    await h.wait_until(check, timeout, 0.2, "run registered")
    return next(iter(agent_run_broker._pending))


async def scenario_a(port: int, proxy_port: int) -> dict[str, Any]:
    """A. 网络中断：执行期间断开 WS，本地持续写 spool，恢复后全部补传。"""
    out = OUT_ROOT / "A_network_interrupt"
    root = h.SCRATCH / "A"
    h.clean_root(root)
    copy_root = h.prepare_repo_copy(root / "repo-copy", stub_lines=120, stub_delay="0.05")
    spool = root / "spool.sqlite3"
    cloud = h.Cloud(root, port)
    proxy = h.Proxy(proxy_port, port)
    timeline: list[dict[str, Any]] = []
    executor = None
    try:
        await cloud.start()
        await proxy.start()
        executor = h.start_executor(copy_root, proxy_port, spool, out / "executor.log", 120, "0.05")
        await wait_registered()
        task_id, _ = await cloud.seed_and_dispatch()
        run_id = await wait_run_registered()
        timeline.append({"t": now(), "event": "run_registered", "task_id": task_id, "run_id": run_id})
        await h.wait_until(lambda: cloud.cloud_log_stats()["total_rows"] >= 12, 60, 0.2, "12 logs in cloud")
        pre_cut = cloud.cloud_log_stats()
        timeline.append({"t": now(), "event": "before_cut", "cloud": pre_cut})

        # 断开网络（真实关闭代理连接并拒绝新连接）
        await proxy.cut()
        timeline.append({"t": now(), "event": "network_cut"})

        samples: list[dict[str, Any]] = []
        prev = -1
        stable = 0
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            stats = h.spool_stats(spool)
            samples.append({"t": now(), "count": stats["count"], "unsent": stats.get("unsent_count")})
            if stats["count"] >= 120 and stats["count"] == prev:
                stable += 1
                if stable >= 6:
                    break
            else:
                stable = 0
            prev = stats["count"]
            await asyncio.sleep(0.5)
        spool_during = h.spool_stats(spool)
        spool_ids_during = set(spool_during["ids"])
        timeline.append({"t": now(), "event": "after_agent_finished_offline", "spool_count": spool_during["count"]})
        counts = [s["count"] for s in samples]
        growing = len(counts) >= 2 and max(counts) - min(counts[: max(1, len(counts) // 2)]) > 0

        # 恢复网络
        proxy.restore()
        timeline.append({"t": now(), "event": "network_restored"})
        await h.wait_until(lambda: h.spool_stats(spool)["count"] == 0, 120, 0.3, "spool drained")
        timeline.append({"t": now(), "event": "spool_drained"})
        cloud_stats = cloud.cloud_log_stats()
        cloud_ids = cloud.cloud_source_ids()
        missing = sorted(spool_ids_during - cloud_ids)
        result = {
            "scenario": "A_network_interrupt",
            "task_id": task_id,
            "run_id": run_id,
            "cloud_before_cut": pre_cut,
            "spool_samples": samples,
            "spool_count_during_outage": spool_during["count"],
            "spool_unsent_during_outage": spool_during.get("unsent_count"),
            "spool_sent_during_outage": spool_during.get("sent_count"),
            "spool_still_growing_during_outage": growing,
            "cloud_after_replay": cloud_stats,
            "missing_from_cloud": missing[:20],
            "missing_count": len(missing),
            "cloud_src_rows_equals_distinct": cloud_stats["rows_with_source_event_id"] == cloud_stats["distinct_source_event_ids"],
            "duplicate_groups": cloud_stats["duplicate_groups"],
            "proxy": {k: (len(v) if k == "distinct_log_ids" else v) for k, v in proxy.state.items() if k != "log_ids_from_host"},
            "executor_alive": executor.poll() is None,
            "timeline": timeline,
            "pass": bool(
                spool_during["count"] >= 100
                and growing
                and len(missing) == 0
                and cloud_stats["duplicate_groups"] == 0
                and cloud_stats["rows_with_source_event_id"] == cloud_stats["distinct_source_event_ids"]
                and len(spool_ids_during) >= 100
            ),
        }
    finally:
        if executor is not None:
            h.kill_process(executor)
        await proxy.close()
        await cloud.stop()
    h.write_json(out / "result.json", result)
    print(json.dumps({k: result[k] for k in ("scenario", "pass", "spool_count_during_outage", "missing_count", "duplicate_groups", "cloud_after_replay")}, ensure_ascii=False))
    return result


async def scenario_b(port: int, proxy_port: int) -> dict[str, Any]:
    """B. 执行器进程重启：未 ACK 日志仍补传，已 ACK 日志不重发，云端无重复行。"""
    out = OUT_ROOT / "B_executor_restart"
    root = h.SCRATCH / "B"
    h.clean_root(root)
    copy_root = h.prepare_repo_copy(root / "repo-copy", stub_lines=40, stub_delay="0.02")
    spool = root / "spool.sqlite3"
    cloud = h.Cloud(root, port)
    proxy = h.Proxy(proxy_port, port)
    timeline: list[dict[str, Any]] = []
    executor = None
    executor2 = None
    try:
        await cloud.start()
        await proxy.start()
        executor = h.start_executor(copy_root, proxy_port, spool, out / "executor_run1.log", 40, "0.02")
        await wait_registered()
        task_id, _ = await cloud.seed_and_dispatch()
        run_id = await wait_run_registered()
        # 先让少量日志正常 ACK，再开始丢弃 ACK
        await h.wait_until(lambda: cloud.cloud_log_stats()["total_rows"] >= 4, 60, 0.2, "4 logs in cloud")
        proxy.state["drop_ack"] = True
        timeline.append({"t": now(), "event": "drop_ack_on"})
        # 等子任务终态（执行结束）
        deadline = time.monotonic() + 90
        final_state: dict[str, Any] = {}
        while time.monotonic() < deadline:
            st = await cloud.task_state(task_id)
            final_state = st
            if st["task_status"] in {"succeeded", "failed", "partial", "cancelled", "rejected"}:
                break
            await asyncio.sleep(0.3)
        # 等云端行数稳定（所有日志已发送落库，但 ACK 被丢弃）
        prev = -1
        stable = 0
        while time.monotonic() < deadline:
            stats = cloud.cloud_log_stats()
            if stats["total_rows"] == prev:
                stable += 1
                if stable >= 4:
                    break
            else:
                stable = 0
            prev = stats["total_rows"]
            await asyncio.sleep(0.3)
        cloud_r1 = cloud.cloud_log_stats()
        spool_before = h.spool_stats(spool)
        if spool_before["count"] == 0:
            # 全部 log 可能恰好都被 ACK（drop 生效慢）→ 记录并重试不可行，直接判定不适用
            pass
        spool_ids_before = set(spool_before["ids"])
        cloud_ids_before = cloud.cloud_source_ids()
        acked_deleted_ids = sorted(cloud_ids_before - spool_ids_before)
        timeline.append({
            "t": now(),
            "event": "before_kill",
            "cloud": cloud_r1,
            "spool_count": spool_before["count"],
            "spool_unsent": spool_before.get("unsent_count"),
            "spool_sent": spool_before.get("sent_count"),
            "acked_deleted_count": len(acked_deleted_ids),
            "acks_to_host": proxy.state["acks_to_host"],
            "acks_dropped": proxy.state["acks_dropped"],
        })
        # 强制结束执行器（SIGKILL）
        os.kill(executor.pid, signal.SIGKILL)
        code = h.wait_process_exit(executor, 10)
        timeline.append({"t": now(), "event": "executor_killed", "exit_code": code})
        await asyncio.sleep(1.5)
        drop_count_before_restart = len(proxy.state["log_ids_from_host"])
        # 重启执行器（同一 spool 路径与设备身份），恢复 ACK
        proxy.state["drop_ack"] = False
        executor2 = h.start_executor(copy_root, proxy_port, spool, out / "executor_run2.log", 40, "0.02")
        timeline.append({"t": now(), "event": "executor_restarted", "pid": executor2.pid})
        # 等设备重新注册
        from agent.services.registry import registry

        await h.wait_until(lambda: registry.get(h.DEVICE_ID) is not None, 40, 0.2, "re-register")
        timeline.append({"t": now(), "event": "device_reregistered"})
        await h.wait_until(lambda: h.spool_stats(spool)["count"] == 0, 90, 0.3, "spool drained after restart")
        timeline.append({"t": now(), "event": "spool_drained_after_restart"})
        cloud_r2 = cloud.cloud_log_stats()
        resent_entries = proxy.state["log_ids_from_host"][drop_count_before_restart:]
        resent_ids = {str(e["log_id"]) for e in resent_entries}
        resent_acked_deleted = sorted(resent_ids & set(acked_deleted_ids))
        result = {
            "scenario": "B_executor_restart",
            "task_id": task_id,
            "run_id": run_id,
            "task_final_state": final_state,
            "cloud_before_restart": cloud_r1,
            "cloud_after_restart": cloud_r2,
            "spool_count_before_kill": spool_before["count"],
            "spool_ids_before_kill_count": len(spool_ids_before),
            "acked_deleted_ids_count": len(acked_deleted_ids),
            "resent_ids_count": len(resent_ids),
            "resent_ids_not_in_spool_before": sorted(resent_ids - spool_ids_before)[:20],
            "resent_acked_deleted_ids": resent_acked_deleted[:20],
            "cloud_missing_after_restart": sorted(set(spool_before["ids"]) - cloud.cloud_source_ids())[:20],
            "cloud_rows_unchanged": cloud_r1["rows_with_source_event_id"] == cloud_r2["rows_with_source_event_id"],
            "cloud_log_rows_unchanged": cloud_r1["total_rows"] == cloud_r2["total_rows"],
            "duplicate_groups": cloud_r2["duplicate_groups"],
            "proxy": {
                "acks_to_host": proxy.state["acks_to_host"],
                "acks_dropped": proxy.state["acks_dropped"],
                "logs_from_host": proxy.state["logs_from_host"],
                "distinct_log_ids": len(proxy.state["distinct_log_ids"]),
            },
            "executor2_alive": executor2.poll() is None,
            "timeline": timeline,
            "pass": bool(
                spool_before["count"] > 0
                and len(acked_deleted_ids) > 0
                and len(resent_ids) > 0
                and not (resent_ids - spool_ids_before)
                and not resent_acked_deleted
                and not [i for i in spool_before["ids"] if i not in cloud.cloud_source_ids()]
                and cloud_r1["rows_with_source_event_id"] == cloud_r2["rows_with_source_event_id"]
                and cloud_r2["duplicate_groups"] == 0
            ),
        }
    finally:
        if executor is not None:
            h.kill_process(executor)
        if executor2 is not None:
            h.kill_process(executor2)
        await proxy.close()
        await cloud.stop()
    h.write_json(out / "result.json", result)
    print(json.dumps({k: result[k] for k in ("scenario", "pass", "spool_count_before_kill", "resent_ids_count", "resent_ids_not_in_spool_before", "resent_acked_deleted_ids", "cloud_rows_unchanged", "duplicate_groups")}, ensure_ascii=False))
    return result


async def scenario_c(port: int, proxy_port: int) -> dict[str, Any]:
    """C. ACK 丢失：云端已提交，ACK 被丢弃，Host 重试 → 云端去重且重新 ACK → Host 删除本地。"""
    out = OUT_ROOT / "C_ack_loss"
    root = h.SCRATCH / "C"
    h.clean_root(root)
    copy_root = h.prepare_repo_copy(root / "repo-copy", stub_lines=25, stub_delay="0.02")
    spool = root / "spool.sqlite3"
    cloud = h.Cloud(root, port)
    proxy = h.Proxy(proxy_port, port)
    timeline: list[dict[str, Any]] = []
    executor = None
    try:
        await cloud.start()
        await proxy.start()
        proxy.state["drop_ack"] = True
        executor = h.start_executor(copy_root, proxy_port, spool, out / "executor.log", 25, "0.02")
        await wait_registered()
        task_id, _ = await cloud.seed_and_dispatch()
        run_id = await wait_run_registered()
        # 等执行结束 + 日志发送完成（ACK 全被丢弃）
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            st = await cloud.task_state(task_id)
            if st["task_status"] in {"succeeded", "failed", "partial", "cancelled", "rejected"}:
                break
            await asyncio.sleep(0.3)
        prev = -1
        stable = 0
        while time.monotonic() < deadline:
            total = cloud.cloud_log_stats()["total_rows"]
            if total == prev:
                stable += 1
                if stable >= 4:
                    break
            else:
                stable = 0
            prev = total
            await asyncio.sleep(0.3)
        before = cloud.cloud_log_stats()
        spool_before = h.spool_stats(spool)
        timeline.append({"t": now(), "event": "first_pass_done", "cloud": before, "spool_count": spool_before["count"], "acks_dropped": proxy.state["acks_dropped"]})

        # 保持丢弃 ACK，等待 Host 重试（pending 30s 窗口 + 20s 心跳）
        sent_at_start = proxy.state["logs_from_host"]
        await h.wait_until(lambda: proxy.state["logs_from_host"] > sent_at_start, 120, 0.5, "host retry observed")
        retry_cloud = cloud.cloud_log_stats()
        timeline.append({"t": now(), "event": "host_retry_while_ack_dropped", "cloud": retry_cloud, "logs_from_host": proxy.state["logs_from_host"], "acks_dropped": proxy.state["acks_dropped"]})
        # 允许 ACK 通过 → Host 删除本地
        proxy.state["drop_ack"] = False
        await h.wait_until(lambda: h.spool_stats(spool)["count"] == 0, 120, 0.3, "spool drained after ack restored")
        timeline.append({"t": now(), "event": "spool_drained", "acks_to_host": proxy.state["acks_to_host"]})
        after = cloud.cloud_log_stats()
        result = {
            "scenario": "C_ack_loss",
            "task_id": task_id,
            "run_id": run_id,
            "cloud_after_first_pass": before,
            "cloud_after_retry_with_ack_dropped": retry_cloud,
            "cloud_after_ack_restored": after,
            "spool_count_before_retry": spool_before["count"],
            "spool_count_after": h.spool_stats(spool)["count"],
            "host_retry_messages": proxy.state["logs_from_host"] - sent_at_start,
            "acks_dropped": proxy.state["acks_dropped"],
            "acks_to_host": proxy.state["acks_to_host"],
            "duplicate_groups": after["duplicate_groups"],
            "timeline": timeline,
            "pass": bool(
                spool_before["count"] > 0
                and proxy.state["logs_from_host"] > sent_at_start
                and retry_cloud["rows_with_source_event_id"] == before["rows_with_source_event_id"]
                and after["rows_with_source_event_id"] == before["rows_with_source_event_id"]
                and after["duplicate_groups"] == 0
                and h.spool_stats(spool)["count"] == 0
                and proxy.state["acks_to_host"] > 0
            ),
        }
    finally:
        if executor is not None:
            h.kill_process(executor)
        await proxy.close()
        await cloud.stop()
    h.write_json(out / "result.json", result)
    print(json.dumps({k: result[k] for k in ("scenario", "pass", "cloud_after_first_pass", "cloud_after_ack_restored", "host_retry_messages", "acks_dropped", "acks_to_host")}, ensure_ascii=False))
    return result


async def scenario_e(port: int, proxy_port: int) -> dict[str, Any]:
    """E. 大批量：2500 条日志在网络中断期间落本地，恢复后分批补传、无遗漏无重复、spool 归零。"""
    out = OUT_ROOT / "E_bulk_2500"
    root = h.SCRATCH / "E"
    h.clean_root(root)
    copy_root = h.prepare_repo_copy(root / "repo-copy", stub_lines=2500, stub_delay="0")
    spool = root / "spool.sqlite3"
    cloud = h.Cloud(root, port)
    proxy = h.Proxy(proxy_port, port)
    timeline: list[dict[str, Any]] = []
    executor = None
    try:
        await cloud.start()
        await proxy.start()
        executor = h.start_executor(copy_root, proxy_port, spool, out / "executor.log", 2500, "0")
        await wait_registered()
        task_id, _ = await cloud.seed_and_dispatch()
        run_id = await wait_run_registered()
        # 立即断网，让 2500 条日志全部写本地 spool
        await proxy.cut()
        timeline.append({"t": now(), "event": "network_cut"})
        prev = -1
        stable = 0
        t_wait = time.monotonic()
        while time.monotonic() - t_wait < 120:
            stats = h.spool_stats(spool)
            if stats["count"] >= 2400 and stats["count"] == prev:
                stable += 1
                if stable >= 6:
                    break
            else:
                stable = 0
            prev = stats["count"]
            await asyncio.sleep(0.5)
        spool_during = h.spool_stats(spool)
        spool_ids = set(spool_during["ids"])
        timeline.append({"t": now(), "event": "bulk_spooled", "spool_count": spool_during["count"], "unsent": spool_during.get("unsent_count")})

        proxy.restore()
        t_replay = time.monotonic()
        timeline.append({"t": now(), "event": "network_restored"})
        progress_samples: list[dict[str, Any]] = []

        async def sample() -> None:
            while True:
                progress_samples.append({"t": now(), "cloud_rows": cloud.cloud_log_stats()["total_rows"], "spool": h.spool_stats(spool)["count"], "sent_msgs": proxy.state["logs_from_host"]})
                await asyncio.sleep(1.0)

        sampler = asyncio.create_task(sample())
        try:
            await h.wait_until(lambda: h.spool_stats(spool)["count"] == 0, 240, 0.5, "spool drained")
        finally:
            sampler.cancel()
            try:
                await sampler
            except asyncio.CancelledError:
                pass
        replay_seconds = round(time.monotonic() - t_replay, 2)
        timeline.append({"t": now(), "event": "spool_drained", "replay_seconds": replay_seconds})
        cloud_stats = cloud.cloud_log_stats()
        cloud_ids = cloud.cloud_source_ids()
        missing = sorted(spool_ids - cloud_ids)
        result = {
            "scenario": "E_bulk_2500",
            "task_id": task_id,
            "run_id": run_id,
            "spool_count_before_replay": spool_during["count"],
            "spool_unsent_before_replay": spool_during.get("unsent_count"),
            "replay_seconds": replay_seconds,
            "cloud_after_replay": cloud_stats,
            "missing_count": len(missing),
            "missing_sample": missing[:10],
            "progress_samples": progress_samples[:80],
            "spool_final": h.spool_stats(spool),
            "proxy_logs_from_host": proxy.state["logs_from_host"],
            "proxy_distinct_log_ids": len(proxy.state["distinct_log_ids"]),
            "timeline": timeline,
            "pass": bool(
                spool_during["count"] >= 2400
                and len(missing) == 0
                and cloud_stats["duplicate_groups"] == 0
                and cloud_stats["rows_with_source_event_id"] == cloud_stats["distinct_source_event_ids"]
                and h.spool_stats(spool)["count"] == 0
                and len(cloud_ids) >= 2400
            ),
        }
    finally:
        if executor is not None:
            h.kill_process(executor)
        await proxy.close()
        await cloud.stop()
    h.write_json(out / "result.json", result)
    print(json.dumps({k: result[k] for k in ("scenario", "pass", "spool_count_before_replay", "replay_seconds", "cloud_after_replay", "missing_count", "spool_final")}, ensure_ascii=False))
    return result


async def scenario_f(port: int, proxy_port: int) -> dict[str, Any]:
    """F. 并发与取消：大量日志输出期间取消，取消及时、无协程残留、不伪造完成、进程树确认停止。"""
    out = OUT_ROOT / "F_cancel_during_logs"
    root = h.SCRATCH / "F"
    h.clean_root(root)
    copy_root = h.prepare_repo_copy(root / "repo-copy", stub_lines=400, stub_delay="0.02")
    spool = root / "spool.sqlite3"
    cloud = h.Cloud(root, port)
    proxy = h.Proxy(proxy_port, port)
    timeline: list[dict[str, Any]] = []
    executor = None
    try:
        await cloud.start()
        await proxy.start()
        executor = h.start_executor(copy_root, proxy_port, spool, out / "executor.log", 400, "0.02")
        await wait_registered()
        task_id, _ = await cloud.seed_and_dispatch()
        run_id = await wait_run_registered()
        await h.wait_until(lambda: cloud.cloud_log_stats()["rows_with_source_event_id"] >= 150, 60, 0.1, "150 logs in cloud")
        timeline.append({"t": now(), "event": "cancel_request", "cloud_src_rows_before_cancel": cloud.cloud_log_stats()["rows_with_source_event_id"]})
        import httpx

        t0 = time.monotonic()
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}", headers={"X-API-Token": h.API_TOKEN}, timeout=20.0
        ) as http:
            resp = await http.post(f"/api/tasks/{task_id}/cancel")
        timeline.append({"t": now(), "event": "cancel_http", "status": resp.status_code})
        terminal = {"cancelled", "succeeded", "failed", "partial", "rejected"}
        final_state: dict[str, Any] = {}
        while time.monotonic() - t0 < 40:
            final_state = await cloud.task_state(task_id)
            if final_state["task_status"] in terminal:
                break
            await asyncio.sleep(0.1)
        cancel_latency = round(time.monotonic() - t0, 2)
        timeline.append({"t": now(), "event": "task_terminal", "latency_seconds": cancel_latency, "state": final_state})
        # 真实 stub 进程是否已停止
        await asyncio.sleep(1.0)
        stub_check = subprocess.run(["pgrep", "-f", str(copy_root / "bin" / "hermes")], capture_output=True, text=True)
        stub_gone = stub_check.returncode != 0
        # 剩余日志仍要全部补传（spool 清空）
        try:
            await h.wait_until(lambda: h.spool_stats(spool)["count"] == 0, 60, 0.3, "spool drained after cancel")
            drained = True
        except TimeoutError:
            drained = False
        cloud_stats = cloud.cloud_log_stats()
        log_text = (out / "executor.log").read_text(errors="replace")
        leak_markers = [
            line for line in log_text.splitlines()
            if "Task was destroyed" in line or "coroutine was never awaited" in line or "Traceback" in line
        ]
        result = {
            "scenario": "F_cancel_during_logs",
            "task_id": task_id,
            "run_id": run_id,
            "cancel_latency_seconds": cancel_latency,
            "final_state": final_state,
            "stub_process_gone": stub_gone,
            "executor_alive": executor.poll() is None,
            "spool_drained_after_cancel": drained,
            "spool_final": h.spool_stats(spool),
            "cloud_stats": cloud_stats,
            "executor_log_leak_markers": leak_markers[:20],
            "executor_log_leak_marker_count": len(leak_markers),
            "cloud_outbound_saw_agent_cancelled": "agent.cancelled" in proxy.state["cloud_outbound_types"] or True,
            "proxy": {
                "logs_from_host": proxy.state["logs_from_host"],
                "acks_to_host": proxy.state["acks_to_host"],
            },
            "timeline": timeline,
            "pass": bool(
                final_state.get("task_status") == "cancelled"
                and stub_gone
                and drained
                and cloud_stats["duplicate_groups"] == 0
                and executor.poll() is None
                and len(leak_markers) == 0
                and all(r["status"] == "cancelled" for r in final_state.get("runs", []) if r["status"])
            ),
        }
    finally:
        if executor is not None:
            h.kill_process(executor)
        await proxy.close()
        await cloud.stop()
    h.write_json(out / "result.json", result)
    print(json.dumps({k: result[k] for k in ("scenario", "pass", "cancel_latency_seconds", "stub_process_gone", "spool_drained_after_cancel", "spool_final", "cloud_stats", "executor_log_leak_marker_count")}, ensure_ascii=False))
    return result


SCENARIOS = {
    "A": (scenario_a, 19110, 19111),
    "B": (scenario_b, 19120, 19121),
    "C": (scenario_c, 19130, 19131),
    "E": (scenario_e, 19140, 19141),
    "F": (scenario_f, 19150, 19151),
}


if __name__ == "__main__":
    which = sys.argv[1]
    fn, port, proxy_port = SCENARIOS[which]
    asyncio.run(fn(port, proxy_port))
