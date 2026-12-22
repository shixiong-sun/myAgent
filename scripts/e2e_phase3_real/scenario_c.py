"""场景 C：Mac Agent 真正被 kill -9（真实进程 + 真实 SQLite Outbox 恢复）。

流程：ACK 被闸门延迟（窗口拉宽，不改链路）→ 确认 Outbox 存在待确认结果 →
记录 PID → `kill -9` → 证据落盘 → 重启执行器 → 从 SQLite 补传 → 云端 Receipt + ACK → Outbox 清空。
"""

from __future__ import annotations

import json

from flow import (
    approve_task,
    make_workdir,
    prepare,
    submit_task,
    task_ids,
    teardown,
    wait_terminal,
)
from harness import (
    Artifacts,
    db_snapshot,
    http_call,
    outbox_rows,
    pg_query,
    wait_until,
)


def run() -> dict:
    """执行场景 C。"""
    art = Artifacts.create("C_kill9_executor")
    # 首条 ACK 延迟 20s：拉宽「结果已写 Outbox 但未 ACK」的窗口（真实链路不变）
    cloud, executor = prepare(art, gate_mode="delay:20")
    try:
        workdir = make_workdir(art)
        task_id = submit_task(art, f"只读分析 {workdir}/sample.py 的实现逻辑并给出结论，不要修改文件。", workdir)
        approve_task(art, task_id)

        got = wait_until(lambda: len(outbox_rows()) >= 1, timeout=180, interval=0.3, what="Outbox 出现待确认结果")
        rows_before = outbox_rows()
        art.check("本地 Outbox 已存在待确认结果", got and bool(rows_before), json.dumps([{
            "result_id": r.get("result_id"), "run_id": r.get("run_id"), "status": r.get("status"),
            "sent_at": r.get("sent_at"), "dead_letter_at": r.get("dead_letter_at"),
        } for r in rows_before], ensure_ascii=False))
        art.write_json("outbox_before_kill.json", rows_before)
        result_id = str(rows_before[0]["result_id"])
        run_id = str(rows_before[0]["run_id"])
        art.write("ids.txt", f"task_id={task_id}\nrun_id={run_id}\nresult_id={result_id}\n")

        # 云端此刻可能已落回执（ACK 被闸门扣着）——记录窗口状态
        mid = pg_query("select result_id,acked_at,reconciled_at from agent_result_receipts where result_id=%s", (result_id,))
        art.write_json("receipt_at_kill_window.json", [
            {"result_id": r[0], "acked_at": str(r[1]), "reconciled_at": str(r[2])} for r in mid
        ])

        # 真杀执行器
        ev = executor.kill9()
        art.check("对真实执行器进程执行 kill -9", ev["exit_code"] == -9, f"pid={ev['pid']} exit={ev['exit_code']} ps_after_rc={ev['ps_after_exit']}")
        alive = http_call("GET", "/health")
        art.check("执行器已消失（云端设备数归零）", wait_until(
            lambda: int((http_call("GET", "/health")[1] or {}).get("devices_online") or 0) == 0, timeout=30, what="devices_online=0"),
            f"health={alive[1] if alive[0] == 200 else alive}")
        art.check("杀进程后 Outbox 记录仍在（未 ACK 不删）", len(outbox_rows()) == len(rows_before),
                  f"rows_now={len(outbox_rows())}")

        # 重启执行器（同一个 SQLite 状态文件）
        executor.start()
        art.check("重启后执行器重新注册", executor.wait_registered(40), f"new_pid={executor.pid}")

        cleared = wait_until(lambda: outbox_rows() == [], timeout=150, interval=0.5, what="Outbox 清空")
        art.check("重启后的执行器从 SQLite Outbox 恢复补传并收到 ACK", cleared, f"outbox_now={len(outbox_rows())}")

        status = wait_terminal(art, task_id, timeout=120)
        art.check("任务最终成功", status in {"succeeded", "partial"}, f"status={status}")

        rows = task_ids(art, task_id)
        art.write_json("db_after.json", db_snapshot())
        art.write_json("ids_after.json", rows)
        art.write_json("outbox_after.json", outbox_rows())
        receipts = pg_query("select result_id,status,duplicate_count,acked_at,reconciled_at from agent_result_receipts where task_id=%s", (task_id,))
        art.check("同一 result_id 只有一条 Receipt", len(receipts) == 1 and receipts[0][0] == result_id, f"receipts={receipts}")
        art.check("Receipt 已 ACK 且无重复结算", bool(receipts) and receipts[0][3] is not None and len(rows["receipts"]) == 1,
                  f"acked_at={receipts[0][3] if receipts else None} dup={receipts[0][2] if receipts else None}")
        art.check("没有重复创建 run / 任务", len(rows["runs"]) == 1 and len(pg_query("select 1 from tasks")) == 1,
                  f"runs={len(rows['runs'])} tasks={len(pg_query('select 1 from tasks'))}")
        art.check("没有产生 RetryIntent（无重复扣预算）",
                  rows["retry_intents"] == [] and int(pg_query("select retry_count from tasks where id=%s", (task_id,))[0][0]) == 0,
                  f"intents={rows['retry_intents']} retry_count={pg_query('select retry_count from tasks where id=%s', (task_id,))[0][0]}")
        art.check("活动名额归还", int(pg_query("select coalesce(sum(active_runs),0) from agents")[0][0]) == 0,
                  f"active_sum={pg_query('select coalesce(sum(active_runs),0) from agents')[0][0]}")

        failed = [c["name"] for c in art.checks if not c["ok"] and not c["name"].startswith("_")]
        return art.summary("PASS" if not failed else "FAIL", {
            "task_id": task_id, "task_status": status, "pid_killed": ev["pid"], "result_id": result_id, "run_id": run_id,
        })
    finally:
        teardown(art, cloud, executor)


if __name__ == "__main__":
    result = run()
    print(json.dumps(result, ensure_ascii=False, indent=1))
    raise SystemExit(0 if result["status"] == "PASS" else 1)
