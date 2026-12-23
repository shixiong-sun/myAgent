"""PR #12 探针：补传任务取消/并发行为（进程内真实 ExecutorClient + 真实 SQLite spool）。"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO = Path("/Users/sunchangpeng/myAgent-pr12")
OUT = Path("/Users/sunchangpeng/.hermes/cache/scratch/pr12/round1/probes")
sys.path.insert(0, str(REPO / "src"))
logging.getLogger().setLevel(logging.CRITICAL)

RESULTS: dict[str, Any] = {}


def check(name: str, ok: bool, detail: object = None) -> None:
    RESULTS[name] = {"pass": bool(ok), "detail": detail}


class FakeWS:
    def __init__(self, hang_after: int | None = None) -> None:
        self.sent: list[dict[str, Any]] = []
        self.hang_after = hang_after
        self.hang_event = asyncio.Event()

    async def send(self, raw: str) -> None:
        if self.hang_after is not None and len(self.sent) >= self.hang_after:
            self.hang_event.set()
            await asyncio.sleep(3600)
        self.sent.append(json.loads(raw))


async def main() -> None:
    from agent.executor.client import ExecutorClient
    from agent.executor.log_spool import AgentLogSpool

    tmp = Path(tempfile.mkdtemp(prefix="pr12-probe-conc-"))
    spool_path = tmp / "spool.sqlite3"
    spool = AgentLogSpool(spool_path)
    ids = [
        spool.append(
            task_id="task_c", run_id="run_c", subtask_id="sub_c", agent_id="hermes",
            kind="agent_log", message=f"line-{i}",
        )
        for i in range(20)
    ]
    client = ExecutorClient(url="ws://127.0.0.1:1/ws/executor", token="t", device_id="dev_c")
    client._host_runner._log_spool = spool

    loop = asyncio.get_running_loop()
    loop_exceptions: list[dict[str, Any]] = []
    loop.set_exception_handler(lambda _l, ctx: loop_exceptions.append(ctx))

    # 1) 补传任务中途被取消：不遗留协程、不产生未处理异常、spool 不丢记录
    ws = FakeWS(hang_after=3)
    baseline = {t for t in asyncio.all_tasks() if t is not asyncio.current_task()}
    task = asyncio.create_task(client._flush_pending_agent_logs(ws))
    await asyncio.wait_for(ws.hang_event.wait(), timeout=5)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    await asyncio.sleep(0.1)
    remaining = {t for t in asyncio.all_tasks() if t is not asyncio.current_task()} - baseline
    stats_after_cancel = {
        "count": spool.count(),
        "sent_marked": len(spool.pending(retry_after_seconds=0)),
    }
    check(
        "cancel_flush_no_task_leak",
        remaining == set(),
        len(remaining),
    )
    check(
        "cancel_flush_no_unhandled_exception",
        loop_exceptions == [],
        len(loop_exceptions),
    )
    check(
        "cancel_flush_keeps_all_rows",
        spool.count() == 20,
        stats_after_cancel,
    )

    # 2) 取消后再次补传（reset_inflight）应完整发完
    spool.reset_inflight()
    ws2 = FakeWS()
    await client._flush_pending_agent_logs(ws2)
    check(
        "resume_flush_sends_all_remaining",
        len(ws2.sent) == 20 and spool.count() == 20,
        {"sent": len(ws2.sent), "spool": spool.count()},
    )
    # ACK 全部删除
    for lid in ids:
        spool.acknowledge(lid)
    check("spool_cleared_after_ack", spool.count() == 0, spool.count())

    # 3) 并发两次 flush（模拟竞态）：云端按 log_id 去重，但观察是否重复发送
    ids2 = [
        spool.append(
            task_id="task_c", run_id="run_c", subtask_id="sub_c", agent_id="hermes",
            kind="agent_log", message=f"conc-{i}",
        )
        for i in range(20)
    ]
    ws3 = FakeWS()
    ws4 = FakeWS()
    await asyncio.gather(
        client._flush_pending_agent_logs(ws3),
        client._flush_pending_agent_logs(ws4),
    )
    sent_ids = [item["payload"]["log_id"] for item in ws3.sent] + [
        item["payload"]["log_id"] for item in ws4.sent
    ]
    duplicates = len(sent_ids) - len(set(sent_ids))
    RESULTS["concurrent_flush_observation"] = {
        "pass": None,
        "status": "OBSERVATION",
        "total_sent": len(sent_ids),
        "distinct": len(set(sent_ids)),
        "duplicate_sends": duplicates,
        "note": "两次并发 flush 可能各自读到同一批 pending 并重复发送；云端按 source_event_id 幂等去重，不影响最终一致性",
    }

    # 4) 重复调用 acknowledge / mark_sent 幂等
    check("acknowledge_idempotent", spool.acknowledge("not-exist") is False and spool.acknowledge(ids2[0]) is True and spool.acknowledge(ids2[0]) is False)


if __name__ == "__main__":
    asyncio.run(main())
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "concurrency.json").write_text(json.dumps(RESULTS, ensure_ascii=False, indent=2), encoding="utf-8")
    for k, v in RESULTS.items():
        print(k, "=>", json.dumps(v, ensure_ascii=False)[:400])
