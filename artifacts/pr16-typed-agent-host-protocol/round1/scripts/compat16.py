"""PR #16 兼容性矩阵：旧云端(PR12 5779f15c)+新Mac(PR16 289dc754) / 新云端+旧Mac。

用法：PYTHONPATH=<cloud_src> PR16_CLOUD_SRC=<cloud_src> PR16_MAC_REPO=<mac_repo> python compat16.py <mode>
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness as h  # noqa: E402

OUT_ROOT = h.SCRATCH / "compat"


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


async def main() -> None:
    mode = sys.argv[1]
    out = OUT_ROOT / mode
    root = h.SCRATCH / f"compat_{mode}"
    h.clean_root(root)
    port, proxy_port = (19270, 19271) if mode == "oldcloud_newmac" else (19280, 19281)
    copy_root = h.prepare_repo_copy(root / "repo-copy", stub_lines=40, stub_delay="0.01")
    spool = root / "spool.sqlite3"
    cloud = h.Cloud(root, port)
    proxy = h.Proxy(proxy_port, port)
    executor = None
    log_path = out / "executor.log"
    try:
        await cloud.start()
        await proxy.start()
        executor = h.start_executor(copy_root, proxy_port, spool, log_path, 40, "0.01")
        await wait_registered()
        task_id = await cloud.seed_and_dispatch()
        run_id = await wait_run_registered()
        state = await wait_terminal(cloud, task_id, 90)
        cloud_stats = cloud.cloud_log_stats()
        await asyncio.sleep(1.0)
        exec_log = log_path.read_text(errors="replace") if log_path.exists() else ""
        protocol_errors = [
            line for line in exec_log.splitlines()
            if "不符合协议" in line or "忽略不符合协议" in line or "Traceback" in line
        ]
        result = {
            "mode": mode,
            "cloud_src": str(h.CLOUD_SRC),
            "mac_repo": str(h.MAC_REPO),
            "task_id": task_id,
            "run_id": run_id,
            "final_state": state,
            "cloud_stats": cloud_stats,
            "spool_final": h.spool_stats(spool),
            "protocol_error_lines_in_executor_log": protocol_errors[:10],
            "agent_run_payload_sample": proxy.state["agent_run_payloads"][-1] if proxy.state["agent_run_payloads"] else None,
            "agent_completed_payload_sample": proxy.state["agent_completed_payloads"][-1] if proxy.state["agent_completed_payloads"] else None,
            "agent_cancelled_payloads": proxy.state["agent_cancelled_payloads"][-3:],
            "proxy": {
                "logs_from_host": proxy.state["logs_from_host"],
                "distinct_log_ids": len(proxy.state["distinct_log_ids"]),
                "acks_to_host": proxy.state["acks_to_host"],
                "agent_failed_payloads": proxy.state["agent_failed_payloads"][-3:],
            },
            "pass": bool(
                state.get("task_status") == "succeeded"
                and all(r["status"] in ("completed", "succeeded") for r in state.get("runs", []))
                and cloud_stats["rows_with_source_event_id"] >= 40
                and cloud_stats["duplicate_groups"] == 0
                and h.spool_stats(spool)["count"] == 0
                and protocol_errors == []
            ),
        }
    finally:
        h.kill_process(executor)
        await proxy.close()
        await cloud.stop()
    h.write_json(out / "result.json", result)
    print(json.dumps({k: result[k] for k in ("mode", "pass", "final_state", "cloud_stats", "proxy", "agent_run_payload_sample", "agent_completed_payload_sample")}, ensure_ascii=False)[:1800])


if __name__ == "__main__":
    asyncio.run(main())
