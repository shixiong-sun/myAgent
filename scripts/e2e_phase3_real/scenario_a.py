"""场景 A：正常执行与结果确认（真实 planner + codex + PostgreSQL + Outbox + ACK）。"""

from __future__ import annotations

import json
import time
from typing import Any

from flow import (
    approve_task,
    make_workdir,
    prepare,
    submit_task,
    task_ids,
    teardown,
)
from harness import Artifacts, db_snapshot, http_call, outbox_rows, pg_query


def wait_with_outbox_timeline(art: Artifacts, task_id: str, timeout: float = 240) -> tuple[str, list[dict[str, Any]]]:
    """等任务终态，同时按时间记录 Outbox 行的出现/消失（证明先落本地 Outbox）。"""
    timeline: list[dict[str, Any]] = []
    seen: dict[str, dict[str, Any]] = {}
    status = "?"
    deadline = time.time() + timeout
    while time.time() < deadline:
        for row in outbox_rows():
            rid = str(row.get("result_id"))
            if rid not in seen:
                entry = {
                    "first_seen_at": time.time(),
                    "result_id": rid,
                    "run_id": row.get("run_id"),
                    "status": row.get("status"),
                    "sent_at": row.get("sent_at"),
                    "dead_letter_at": row.get("dead_letter_at"),
                    "row": row,
                }
                seen[rid] = entry
                timeline.append(entry)
        code, detail = http_call("GET", f"/api/tasks/{task_id}")
        if code == 200 and isinstance(detail, dict):
            status = str(detail.get("status"))
            if status in {"succeeded", "failed", "partial", "cancelled", "rejected"}:
                break
        time.sleep(0.1)
    for rid, entry in seen.items():
        entry["gone_after_ack"] = not any(str(r.get("result_id")) == rid for r in outbox_rows())
    art.write_json("outbox_timeline.json", timeline)
    return status, timeline


def run() -> dict[str, Any]:
    """执行场景 A 并返回结果字典。"""
    art = Artifacts.create("A_normal_execution")
    # ACK 延迟 1s 仅用于观测窗口（真实链路不变），让 Outbox 行可被采样到
    cloud, executor = prepare(art, gate_mode="delay:1.0")
    try:
        workdir = make_workdir(art)
        message = (
            f"请读取工作目录 {workdir} 下的 sample.py，分析它的实现逻辑并给出结论。"
            "只读分析，不要修改任何文件。"
        )
        task_id = submit_task(art, message, workdir)
        art.write("task_id.txt", task_id + "\n")
        approve_task(art, task_id)
        status, timeline = wait_with_outbox_timeline(art, task_id)
        art.check("任务进入成功终态", status in {"succeeded", "partial"}, f"status={status}")

        rows = task_ids(art, task_id)
        art.write_json("db_ids.json", rows)
        art.write_json("db_after.json", db_snapshot())
        art.write_json("outbox_after.json", outbox_rows())

        runs = rows["runs"]
        art.check("子任务/run 成功", any(r[4] == "completed" for r in runs), f"runs={runs}")
        receipts = rows["receipts"]
        art.check("Receipt 恰好一条", len(receipts) == 1, f"receipts={receipts}")
        if receipts:
            rid, run_id, rstatus, dup, acked_at, received_at, reconciled_at, rec_err = receipts[0]
            art.check("Receipt 已 ACK（acked_at 非空且不早于 received_at）", acked_at is not None and received_at is not None and acked_at >= received_at, f"received_at={received_at} acked_at={acked_at} duplicate_count={dup}")
            art.check("死信区为空（正常结果不进死信）", outbox_rows() == [], f"outbox_now={len(outbox_rows())}")
            art.write("result_ids.txt", f"task_id={task_id}\nrun_id={run_id}\nresult_id={rid}\n")
        art.check("终态结果先写本地 Outbox（时间线里出现过该行）", bool(timeline), f"timeline_rows={len(timeline)}")
        art.check("ACK 后 Outbox 记录被删除", all(e.get("gone_after_ack") for e in timeline) and outbox_rows() == [],
                  f"outbox_now={len(outbox_rows())}")
        # 名额归还
        active = pg_query("select coalesce(sum(active_runs),0) from agents")
        open_runs = pg_query("select count(*) from agent_runs where task_id=%s and status in ('running','pending')", (task_id,))
        art.check("活动 Agent 名额归还", int(active[0][0]) == 0 and int(open_runs[0][0]) == 0,
                  f"agents.active_runs_sum={active[0][0]} open_runs={open_runs[0][0]}")

        # 日志串联 task_id / run_id / result_id
        exec_log = executor.log.read_text(encoding="utf-8", errors="replace")
        cloud_log = cloud.log.read_text(encoding="utf-8", errors="replace")
        rid = receipts[0][0] if receipts else ""
        run_id = receipts[0][1] if receipts else ""
        art.check("执行器日志含 run_id 与 result_id", run_id in exec_log and rid in exec_log, f"run={run_id} result={rid}")
        art.check("云端日志含 task_id 与 run_id", task_id in cloud_log and run_id in cloud_log, f"task={task_id}")
        art.check("执行器日志记录了真实的 codex 执行", "codex" in exec_log.lower(), "executor.log 命中 codex")

        failed = [c["name"] for c in art.checks if not c["ok"] and not c["name"].startswith("_")]
        status_label = "PASS" if not failed else "FAIL"
        return art.summary(status_label, {"task_id": task_id, "task_status": status, "result_ids": {"run_id": run_id, "result_id": rid}})
    except Exception as exc:  # noqa: BLE001 - 失败也要留证据
        art.write("exception.txt", f"{type(exc).__name__}: {exc}\n")
        raise
    finally:
        teardown(art, cloud, executor)


if __name__ == "__main__":
    result = run()
    print(json.dumps(result, ensure_ascii=False, indent=1))
    raise SystemExit(0 if result["status"] == "PASS" else 1)
