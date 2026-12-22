"""场景 F：取消与终态结果竞争（真实任务 + 真实 codex，10 轮）。

两种真实时序：
  · 第 1–5 轮「按耗时窗口抢取消」：先跑一轮校准得到真实耗时 D，再在 (0.5–1.15)×D 时刻调用取消，
    让取消与结果到达互相竞争（结果赢 → succeeded；取消赢 → cancelled；撞在中间 → cancelling 后收口）。
  · 第 6–10 轮「结果已到、尚未结算时取消」：云端 ACK 闸门延迟 5s（把结算窗口拉宽），
    在确认「终态结果已写本地 Outbox 且云端已落 Receipt」之后调用取消，
    再放行让结算与取消相撞，验证不重复结算、终态一致。

每轮断言：不重复结算（同一子任务不重复建 run、每 run ≤1 Receipt、result_id 唯一）、终态后 6s 内无重新调度，
已取消任务不产生 RetryIntent、retry_count 不被动、cancel_confirmed=False 时不重试、活动名额与真实运行数一致。
"""

from __future__ import annotations

import json
import random
import time

from flow import approve_task, make_workdir, prepare, submit_task, teardown
from harness import (
    Artifacts,
    CloudProc,
    db_snapshot,
    http_call,
    outbox_rows,
    pg_query,
    wait_until,
)

TERMINAL = {"succeeded", "failed", "partial", "cancelled", "rejected"}
GATE_DELAY = 5


def _write_big_sample(art: Artifacts) -> None:
    """写一份让真实 codex 需要十几秒分析的样本文件。"""
    (art.dir / "big_sample.py").write_text(
        "\n\n".join(
            f'def fn_{i}(a: int, b: int) -> int:\n    """第 {i} 个函数。"""\n    total = 0\n    for k in range(b):\n        total += a * k\n    return total + {i}\n'
            for i in range(1, 21)
        ),
        encoding="utf-8",
    )


def _prompt(work: str) -> str:
    """统一的真实任务提示词。"""
    return (
        f"请完整分析 {work}/sample.py 里 20 个函数的实现逻辑、调用关系与风险点，给出详细结论。"
        "只读，不要改文件。"
    )


def _round_state(task_id: str) -> dict:
    """读取该任务当前的库内真相。"""
    tasks = pg_query("select id,status,retry_count,error from tasks where id=%s", (task_id,))
    subs = pg_query("select id,status from subtasks where task_id=%s", (task_id,))
    runs = pg_query("select id,subtask_id,status,exit_code,meta from agent_runs where task_id=%s order by attempt", (task_id,))
    receipts = pg_query(
        "select result_id,run_id,status,duplicate_count,acked_at,reconciled_at,reconcile_error "
        "from agent_result_receipts where task_id=%s order by received_at",
        (task_id,),
    )
    intents = pg_query("select id,status,result_id,new_run_id from agent_retry_intents where task_id=%s", (task_id,))
    return {
        "task": list(tasks[0]) if tasks else None,
        "subtasks": [list(s) for s in subs],
        "runs": [
            {"id": r[0], "subtask_id": r[1], "status": r[2], "exit_code": r[3],
             "cancel_confirmed": (r[4] or {}).get("cancel_confirmed") if isinstance(r[4], dict) else None}
            for r in runs
        ],
        "receipts": [[str(x) for x in r] for r in receipts],
        "intents": [list(i) for i in intents],
    }


def _assert_round(task_id: str, mode: str, delay: float, cancel_http: int, at_cancel: dict) -> dict:
    """等终态并做本轮不变量断言。"""
    settled = wait_until(
        lambda: _round_state(task_id)["task"][1] in TERMINAL, timeout=150, interval=0.4, what="任务进入终态"
    )
    st = _round_state(task_id)
    time.sleep(6)  # 等一个对账周期（3s），确认终态后不会被重新调度
    st_after = _round_state(task_id)
    def _shape(state: dict) -> tuple:
        """终态后的「调度形状」：任务状态 + run/subtask 状态 + 意图数 + 回执数（回执的 reconcile 元数据允许稍后补齐）。"""
        return (
            state["task"][1],
            [(r["id"], r["status"]) for r in state["runs"]],
            [(s[0], s[1]) for s in state["subtasks"]],
            len(state["intents"]),
            len(state["receipts"]),
        )

    checks: dict[str, bool] = {
        "task_terminal": bool(settled) and st_after["task"][1] in TERMINAL,
        "cancel_api_200_or_409": cancel_http in {200, 409},
        "no_duplicate_runs_per_subtask": len({r["subtask_id"] for r in st_after["runs"]}) == len(st_after["runs"])
        and {r["subtask_id"] for r in st_after["runs"]} <= {s0[0] for s0 in st_after["subtasks"]},
        "receipts_unique_per_result": len({r[0] for r in st_after["receipts"]}) == len(st_after["receipts"]),
        "receipts_at_most_one_per_run": len({r[1] for r in st_after["receipts"]}) == len(st_after["receipts"]),
        "no_reschedule_after_terminal": _shape(st_after) == _shape(st),
        "slots_balanced": int(pg_query("select coalesce(sum(active_runs),0) from agents")[0][0])
        == int(pg_query("select count(*) from agent_runs where status in ('running','pending','cancelling')")[0][0]),
    }
    if st_after["task"][1] == "cancelled":
        checks["cancelled_no_retry_intent"] = st_after["intents"] == []
        checks["cancelled_budget_untouched"] = int(st_after["task"][2] or 0) == 0
    if any(r.get("cancel_confirmed") is False for r in st_after["runs"]):
        checks["cancel_unconfirmed_no_retry"] = st_after["intents"] == []
    return {
        "mode": mode,
        "cancel_delay_s": round(delay, 2),
        "cancel_http": cancel_http,
        "outcome": st_after["task"][1],
        "state_at_cancel": {
            "task_status": at_cancel["task"][1] if at_cancel["task"] else None,
            "runs": [r["status"] for r in at_cancel["runs"]],
            "receipts": len(at_cancel["receipts"]),
        },
        "checks": checks,
        "all_ok": all(checks.values()),
        "state_diff_after_terminal": {
            "before": _shape(st),
            "after": _shape(st_after),
        },
        "state": st_after,
    }


def one_round(art: Artifacts, index: int, mode: str, delay: float = 0.0) -> dict:
    """跑一轮取消竞争。"""
    work = make_workdir(art, name=f"r{index}")
    (work / "sample.py").write_text((art.dir / "big_sample.py").read_text(encoding="utf-8"), encoding="utf-8")
    task_id = submit_task(art, _prompt(work), work)
    approve_task(art, task_id)
    running = wait_until(
        lambda: pg_query("select count(*) from agent_runs where task_id=%s and status='running'", (task_id,))[0][0] >= 1,
        timeout=90, interval=0.2, what="run 进入 running",
    )
    if not running:
        return {"round": index, "mode": mode, "task_id": task_id, "all_ok": False,
                "checks": {"run_started": False}, "error": "run 未进入 running"}

    if mode == "gate_window":
        ready = wait_until(
            lambda: len(outbox_rows()) >= 1
            and pg_query("select count(*) from agent_result_receipts where task_id=%s", (task_id,))[0][0] >= 1,
            timeout=180, interval=0.2, what="结果已到云端但结算未完成（闸门窗口）",
        )
        if not ready:
            return {"round": index, "mode": mode, "task_id": task_id, "all_ok": False,
                    "checks": {"gate_window_ready": False}}
        at_cancel = _round_state(task_id)
        delay_used = 0.0
    else:
        time.sleep(delay)
        at_cancel = _round_state(task_id)
        delay_used = delay

    cancel_started = time.time()
    c_code, _ = http_call("POST", f"/api/tasks/{task_id}/cancel", {})
    cancel_latency = time.time() - cancel_started
    result = _assert_round(task_id, mode, delay_used, c_code, at_cancel)
    result.update({"round": index, "task_id": task_id, "cancel_latency_s": round(cancel_latency, 3)})
    return result


def calibrate(art: Artifacts) -> float:
    """跑一轮不取消的真实任务，量出 codex 的典型耗时 D（秒）。"""
    work = make_workdir(art, name="calib")
    (work / "sample.py").write_text((art.dir / "big_sample.py").read_text(encoding="utf-8"), encoding="utf-8")
    task_id = submit_task(art, _prompt(work), work)
    approve_task(art, task_id)
    started = time.time()
    ended = wait_until(
        lambda: _round_state(task_id)["task"][1] in TERMINAL, timeout=180, interval=0.4, what="校准任务完成"
    )
    duration = time.time() - started
    art.check("校准轮：真实任务完成，得到典型耗时", ended,
              f"duration={duration:.1f}s task={task_id} status={_round_state(task_id)['task'][1]}")
    art.write_json("calibration.json", {"task_id": task_id, "duration_seconds": round(duration, 2)})
    return max(5.0, duration)


def run() -> dict:
    """执行场景 F（5 轮耗时窗口 + 5 轮闸门窗口，共 10 轮）。"""
    art = Artifacts.create("F_cancel_vs_result_race")
    cloud, executor = prepare(art)
    gate_cloud: CloudProc | None = None
    try:
        _write_big_sample(art)
        art.write_json("db_before.json", db_snapshot())
        duration = calibrate(art)
        rounds: list[dict] = []

        for index in range(1, 6):
            print(f"--- 第 {index}/10 轮（耗时窗口）---", flush=True)
            delay = random.uniform(0.5, 1.15) * duration
            try:
                result = one_round(art, index, "timing_window", delay=delay)
            except Exception as exc:  # noqa: BLE001 - 单轮异常记录后继续
                result = {"round": index, "mode": "timing_window", "all_ok": False,
                          "error": f"{type(exc).__name__}: {exc}", "checks": {}}
            rounds.append(result)
            art.write_json(f"round_{index:02d}.json", result)
            art.check(f"第 {index} 轮（耗时窗口）取消竞争不变量", bool(result.get("all_ok")),
                      f"delay={result.get('cancel_delay_s')} http={result.get('cancel_http')} "
                      f"outcome={result.get('outcome')} at_cancel={result.get('state_at_cancel')} checks={result.get('checks')}")

        # 后 5 轮：换一个带 ACK 延迟闸门的云端（同库，不重建），把「结果已到、结算未完成」窗口固定住
        cloud.stop()
        gate_cloud = CloudProc(art, name="cloud_ack_gate")
        gate_cloud.start(gate_mode=f"delay:{GATE_DELAY}")
        art.check("闸门云端就绪（ACK 延迟 5s，同库）", gate_cloud.wait_healthy(60), "/health 200")
        art.check("执行器重连闸门云端", executor.wait_registered(60), "devices_online=1")

        for index in range(6, 11):
            print(f"--- 第 {index}/10 轮（闸门窗口）---", flush=True)
            try:
                result = one_round(art, index, "gate_window")
            except Exception as exc:  # noqa: BLE001
                result = {"round": index, "mode": "gate_window", "all_ok": False,
                          "error": f"{type(exc).__name__}: {exc}", "checks": {}}
            rounds.append(result)
            art.write_json(f"round_{index:02d}.json", result)
            art.check(f"第 {index} 轮（闸门窗口）取消竞争不变量", bool(result.get("all_ok")),
                      f"http={result.get('cancel_http')} outcome={result.get('outcome')} "
                      f"at_cancel={result.get('state_at_cancel')} checks={result.get('checks')}")

        art.write_json("rounds.json", rounds)
        art.write_json("db_after.json", db_snapshot())
        art.write_json("outbox_after.json", outbox_rows())
        ok_rounds = sum(1 for r in rounds if r.get("all_ok"))
        outcomes: dict[str, int] = {}
        for r in rounds:
            key = str(r.get("outcome"))
            outcomes[key] = outcomes.get(key, 0) + 1
        art.write_json("outcome_distribution.json", outcomes)
        art.check("10 轮全部满足不变量", ok_rounds == 10, f"ok_rounds={ok_rounds}/10 outcomes={outcomes}")
        leftover = outbox_rows()
        pending_left = [r for r in leftover if r.get("dead_letter_at") is None]
        dead_left = [r for r in leftover if r.get("dead_letter_at") is not None]
        art.check("终态后无遗留待确认 Outbox（死信行按 F6/F7 语义隔离，单独计数）",
                  pending_left == [], f"pending={len(pending_left)} dead_letter={len(dead_left)}")
        art.write_json("outbox_leftover_dead_letters.json", [
            {"result_id": r.get("result_id"), "run_id": r.get("run_id"), "status": r.get("status"),
             "dead_letter_at": r.get("dead_letter_at"), "dead_letter_reason": r.get("dead_letter_reason")}
            for r in dead_left
        ])
        failed = [c["name"] for c in art.checks if not c["ok"] and not c["name"].startswith("_")]
        return art.summary("PASS" if not failed else "FAIL",
                           {"rounds": 10, "ok_rounds": ok_rounds, "outcomes": outcomes,
                            "calibration_duration_s": round(duration, 2)})
    finally:
        if gate_cloud is not None:
            gate_cloud.stop()
        teardown(art, cloud, executor)


if __name__ == "__main__":
    result = run()
    print(json.dumps(result, ensure_ascii=False, indent=1))
    raise SystemExit(0 if result["status"] == "PASS" else 1)
