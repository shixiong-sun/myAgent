"""场景 D：云端已提交 Receipt、ACK 尚未发出时被 kill -9（可控故障注入，不改 src/）。

故障注入方式：测试云端启动器（cloud_with_ack_gate.py）把 `_send_result_ack` 包一层闸门，
在「Receipt 事务已提交」之后、`registry.send(ACK)` 之前写出拦截标记并永久阻塞；
测试侧读到标记 + 证据后对云端进程发真实 SIGKILL，再重启云端与执行器重连重传。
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
    CloudProc,
    db_snapshot,
    http_call,
    outbox_rows,
    pg_query,
    wait_until,
)


def run() -> dict:
    """执行场景 D。"""
    art = Artifacts.create("D_crash_before_ack")
    gate_dir = art.dir / "gate"
    cloud, executor = prepare(art, gate_mode="hold", gate_dir=gate_dir)
    cloud2: CloudProc | None = None
    try:
        workdir = make_workdir(art)
        task_id = submit_task(art, f"只读分析 {workdir}/sample.py 的实现逻辑并给出结论，不要修改文件。", workdir)
        approve_task(art, task_id)

        marker = wait_until(
            lambda: list(gate_dir.glob("ack_intercept_*.json")) != [],
            timeout=180,
            interval=0.2,
            what="ACK 被闸门拦截（Receipt 已提交、ACK 未发出）",
        )
        markers = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(gate_dir.glob("ack_intercept_*.json"))]
        art.write_json("ack_intercept_markers.json", markers)
        art.check("ACK 在发送前被拦截（窗口已固定）", marker and bool(markers), json.dumps(markers, ensure_ascii=False)[:300])
        result_id = str(markers[0]["result_id"])
        run_id = str(markers[0]["run_id"])
        art.write("ids.txt", f"task_id={task_id}\nrun_id={run_id}\nresult_id={result_id}\n")

        # Receipt 必须已经提交（事务落库），但 acked_at 必须为空（ACK 尚未发出）
        rc_before = pg_query("select result_id,acked_at,reconciled_at,status from agent_result_receipts where result_id=%s", (result_id,))
        art.write_json("receipt_before_kill.json", [
            {"result_id": r[0], "acked_at": str(r[1]), "reconciled_at": str(r[2]), "status": r[3]} for r in rc_before
        ])
        art.check("Receipt 已在 PG 中提交（事务完成）", len(rc_before) == 1, f"rows={rc_before}")
        art.check("Receipt 尚未 ACK（acked_at 为空）", len(rc_before) == 1 and rc_before[0][1] is None, f"acked_at={rc_before[0][1] if rc_before else None}")
        art.check("执行器此刻仍持有待确认 Outbox 行（没收到 ACK）", len(outbox_rows()) >= 1, f"rows={len(outbox_rows())}")

        # 真杀云端
        rc = cloud.kill9()
        art.check("对云端测试进程执行 kill -9", rc == -9, f"pid={cloud.proc.pid if cloud.proc else '?'} exit={rc}")
        art.check("云端进程确实消失（端口不可连）",
                  wait_until(lambda: not _healthy(), timeout=20, interval=0.2, what="云端端口关闭"), "curl /health 失败")
        # 杀后确认 Receipt 仍在（已提交状态 durable）
        rc_after_kill = pg_query("select result_id,acked_at from agent_result_receipts where result_id=%s", (result_id,))
        art.check("杀云端后 Receipt 仍在库中且 acked_at 仍为空", len(rc_after_kill) == 1 and rc_after_kill[0][1] is None,
                  f"rows={rc_after_kill}")
        art.check("杀云端后执行器仍持有 Outbox 行", len(outbox_rows()) >= 1, f"rows={len(outbox_rows())}")

        # 重启云端（同库、不走闸门）
        cloud2 = CloudProc(art, name="cloud_restarted")
        cloud2.start(gate_mode="none")
        art.check("云端重启并就绪", cloud2.wait_healthy(60), "uvicorn 重启后 /health 200")
        art.check("执行器自动重连（devices_online 回到 1）", executor.wait_registered(60), "重连成功")

        cleared = wait_until(lambda: outbox_rows() == [], timeout=180, interval=0.5, what="Outbox 清空")
        art.check("重传后收到 ACK、Outbox 清空", cleared, f"outbox_now={len(outbox_rows())}")
        status = wait_terminal(art, task_id, timeout=120)
        art.check("任务最终成功", status in {"succeeded", "partial"}, f"status={status}")

        rows = task_ids(art, task_id)
        receipt = pg_query(
            "select result_id,status,duplicate_count,acked_at,reconciled_at from agent_result_receipts where task_id=%s",
            (task_id,),
        )
        art.write_json("db_after.json", db_snapshot())
        art.write_json("ids_after.json", rows)
        art.write_json("outbox_after.json", outbox_rows())
        art.check("同一 result_id 只有一条 Receipt（重传幂等）", len(receipt) == 1 and receipt[0][0] == result_id,
                  f"receipts={receipt}")
        art.check("重传被识别为重复并重新 ACK", bool(receipt) and (receipt[0][2] or 0) >= 1 and receipt[0][3] is not None,
                  f"duplicate_count={receipt[0][2] if receipt else None} acked_at={receipt[0][3] if receipt else None}")
        art.check("没有重复结算（1 个 run、1 条 Receipt、无 RetryIntent）",
                  len(rows["runs"]) == 1 and len(receipt) == 1 and rows["retry_intents"] == [],
                  f"runs={len(rows['runs'])} receipts={len(receipt)} intents={rows['retry_intents']}")
        art.check("没有重复扣预算", int(pg_query("select retry_count from tasks where id=%s", (task_id,))[0][0]) == 0,
                  f"retry_count={pg_query('select retry_count from tasks where id=%s', (task_id,))[0][0]}")
        art.check("活动名额归还", int(pg_query("select coalesce(sum(active_runs),0) from agents")[0][0]) == 0,
                  f"active_sum={pg_query('select coalesce(sum(active_runs),0) from agents')[0][0]}")

        failed = [c["name"] for c in art.checks if not c["ok"] and not c["name"].startswith("_")]
        return art.summary("PASS" if not failed else "FAIL", {
            "task_id": task_id, "task_status": status, "result_id": result_id, "run_id": run_id,
            "cloud_pid_killed": cloud.proc.pid if cloud.proc else None,
        })
    finally:
        # cloud 已 kill，stop 是幂等的；cloud2 单独停
        if cloud2 is not None:
            cloud2.stop()
        teardown(art, cloud, executor)


def _healthy() -> bool:
    code, _ = http_call("GET", "/health", timeout=2)
    return code == 200


if __name__ == "__main__":
    result = run()
    print(json.dumps(result, ensure_ascii=False, indent=1))
    raise SystemExit(0 if result["status"] == "PASS" else 1)
