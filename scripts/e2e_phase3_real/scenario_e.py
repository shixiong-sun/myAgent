"""场景 E：云端重启后恢复 RetryIntent（真实 codex 超时 → 回执未结算崩溃 → 重启生成意图 → 意图未启动再杀 → 重启续跑）。

真实链路：
  1) ACK 闸门把「Receipt 已提交、尚未结算」的窗口固定住；codex 以 4s 超时被真实终止（可重试失败）；
  2) kill -9 云端 → 重启 → 执行器重传 → 云端用回执做恢复结算并持久化 RetryIntent（pending，15s 退避）；
  3) 在退避窗口内再次 kill -9 云端（意图尚未启动）→ 重启 → 恢复流程启动该意图，新建 attempt=2 的 run；
  4) 验证 retry_count 只扣一次、新 run 正常跑完、原意图被更新/结束。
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
    pg_exec,
    pg_query,
    wait_until,
)


def set_codex_timeout(art: Artifacts, seconds: int) -> None:
    """在测试库里改 codex 超时（测试配置，非改代码），并让注册表重载。"""
    pg_exec("update agents set timeout_seconds=%s where id='codex'", (seconds,))
    code, data = http_call("POST", "/api/agents/codex/health", {})
    art.check(f"测试配置：codex timeout_seconds={seconds}", code == 200, json.dumps(data, ensure_ascii=False)[:160])


def _healthy() -> bool:
    """测试云端是否可达。"""
    return http_call("GET", "/health", timeout=2)[0] == 200


def run() -> dict:
    """执行场景 E。"""
    art = Artifacts.create("E_retry_intent_after_restart")
    gate_dir = art.dir / "gate"
    cloud, executor = prepare(art, gate_mode="hold", gate_dir=gate_dir)
    clouds: list[CloudProc] = []
    try:
        # ---- 阶段 1：可重试失败（codex 真实超时），窗口固定
        set_codex_timeout(art, 4)
        workdir = make_workdir(art)
        (workdir / "sample.py").write_text(
            "\n\n".join(
                f'def fn_{i}(a: int, b: int) -> int:\n    """第 {i} 个函数：返回 a*Σk + {i}。"""\n    total = 0\n    for k in range(b):\n        total += a * k\n    return total + {i}\n'
                for i in range(1, 40)
            ),
            encoding="utf-8",
        )
        task_id = submit_task(
            art,
            f"请完整分析 {workdir}/sample.py 里 39 个函数的实现逻辑、调用关系与风险点，给出详细结论。只读，不要改文件。",
            workdir,
        )
        approve_task(art, task_id)
        got_gate = wait_until(
            lambda: list(gate_dir.glob("ack_intercept_*.json")) != [],
            timeout=180, interval=0.2, what="超时结果已被云端落回执（ACK 闸门拦截）",
        )
        markers = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(gate_dir.glob("ack_intercept_*.json"))]
        art.write_json("ack_intercept_markers.json", markers)
        art.check("可重试失败结果已被云端落回执（ACK 前固定窗口）", got_gate and bool(markers), json.dumps(markers, ensure_ascii=False)[:260])
        result_id = str(markers[0]["result_id"])
        run1_id = str(markers[0]["run_id"])
        art.write("ids.txt", f"task_id={task_id}\nrun1_id={run1_id}\nresult1_id={result_id}\n")
        rc_payload = pg_query(
            "select status, payload #>> '{meta,status}', payload->>'error' from agent_result_receipts where result_id=%s",
            (result_id,),
        )
        art.check(
            "可重试失败来源是真实超时（回执 payload meta.status=timeout；此刻 run 行尚未结算）",
            bool(rc_payload) and rc_payload[0][1] == "timeout",
            f"receipt={rc_payload}",
        )
        rc1 = cloud.kill9()
        art.check("阶段1：Receipt 已提交、ACK/结算未完成时 kill -9 云端", rc1 == -9, f"exit={rc1}")

        # ---- 阶段 2：重启 → 重传 → 回执恢复结算 → 生成 RetryIntent（pending）
        pg_exec("update agents set timeout_seconds=900 where id='codex'")
        art.check("测试配置：重启前把 codex 超时恢复 900s（新云端从 DB 读取）", True, "agents.timeout_seconds=900")
        cloud2 = CloudProc(art, name="cloud_restarted_1")
        clouds.append(cloud2)
        cloud2.start(gate_mode="none")
        art.check("阶段2：云端重启并就绪", cloud2.wait_healthy(60), "/health 200")
        art.check("阶段2：执行器自动重连", executor.wait_registered(60), "devices_online=1")
        got_intent = wait_until(
            lambda: len(pg_query("select 1 from agent_retry_intents where task_id=%s", (task_id,))) >= 1,
            timeout=120, interval=0.05, what="恢复结算生成 RetryIntent",
        )
        intents = pg_query(
            "select id,result_id,status,source_run_id,attempt,new_run_id,not_before,budget_remaining "
            "from agent_retry_intents where task_id=%s order by created_at",
            (task_id,),
        )
        art.write_json("intent_before_kill.json", [list(r) for r in intents])
        intent_id = intents[0][0] if intents else ""
        budget_after_settle = int(pg_query("select retry_count from tasks where id=%s", (task_id,))[0][0])
        art.check("真实超时结果经恢复结算持久化 RetryIntent（pending，未启动）",
                  got_intent and bool(intents) and intents[0][2] == "pending" and not intents[0][5],
                  f"intent={intent_id} status={intents[0][2] if intents else None} not_before={intents[0][6] if intents else None}")
        art.check("决策时已扣 1 次预算", budget_after_settle == 1, f"retry_count={budget_after_settle}")
        rc2 = cloud2.kill9()
        art.check("阶段2：在意图启动前再 kill -9 云端", rc2 == -9, f"exit={rc2}")
        art.check("阶段2：云端确实停止", wait_until(lambda: not _healthy(), timeout=20, interval=0.2, what="云端不可达"), "端口关闭")
        still = pg_query("select id,status,new_run_id from agent_retry_intents where task_id=%s", (task_id,))
        art.check("杀云端后 RetryIntent 仍在 PG 中（pending 不丢）",
                  len(still) == 1 and still[0][1] == "pending" and still[0][2] is None, f"intent_after_kill={still}")

        # ---- 阶段 3：再重启 → 恢复流程发现并启动该意图
        cloud3 = CloudProc(art, name="cloud_restarted_2")
        clouds.append(cloud3)
        cloud3.start(gate_mode="none")
        art.check("阶段3：云端重启并就绪", cloud3.wait_healthy(60), "/health 200")
        art.check("阶段3：执行器自动重连", executor.wait_registered(60), "devices_online=1")

        def intent_launched() -> bool:
            rows = pg_query("select status,new_run_id from agent_retry_intents where id=%s", (intent_id,))
            return bool(rows) and rows[0][0] in {"launched", "done"} and bool(rows[0][1])

        got_launch = wait_until(intent_launched, timeout=180, interval=0.4, what="重启后恢复流程启动 RetryIntent")
        intent_row = pg_query("select id,status,new_run_id,attempt,error from agent_retry_intents where id=%s", (intent_id,))
        runs_after = pg_query("select id,agent_id,attempt,status from agent_runs where task_id=%s order by attempt", (task_id,))
        art.write_json("intent_after_restart.json", [list(r) for r in intent_row])
        art.write_json("runs_after_restart.json", [list(r) for r in runs_after])
        art.check("恢复流程发现意图并启动（launched，new_run_id 落库）",
                  got_launch and bool(intent_row) and intent_row[0][1] in {"launched", "done"} and bool(intent_row[0][2]),
                  f"intent={intent_row}")
        art.check("新 run 被创建（attempt=2，同一子任务）",
                  len(runs_after) >= 2 and any(r[2] == 2 for r in runs_after),
                  f"runs={runs_after}")
        if intent_row and intent_row[0][2]:
            art.check("意图的 new_run_id 指向真实存在的新 run",
                      any(r[0] == intent_row[0][2] for r in runs_after), f"new_run_id={intent_row[0][2]}")

        status = wait_terminal(art, task_id, timeout=180)
        art.check("恢复后任务最终成功（新 run 正常跑完）", status in {"succeeded", "partial"}, f"status={status}")
        rows = task_ids(art, task_id)
        intent_final = pg_query("select id,status,new_run_id,error from agent_retry_intents where task_id=%s", (task_id,))
        retry_count = int(pg_query("select retry_count from tasks where id=%s", (task_id,))[0][0])
        art.write_json("db_after.json", db_snapshot())
        art.write_json("ids_after.json", rows)
        art.write_json("outbox_after.json", outbox_rows())
        art.check("原 RetryIntent 被正确更新/结束（launched/done）",
                  len(intent_final) == 1 and intent_final[0][1] in {"launched", "done"},
                  f"intent_final={intent_final}")
        art.check("只有 1 条 RetryIntent（没有重复决策）", len(intent_final) == 1, f"intents={intent_final}")
        art.check("retry_count 没有重复扣减（=1）", retry_count == 1, f"retry_count={retry_count}")
        art.check("新 run 结果成功", any(r[4] == "completed" for r in rows["runs"]), f"runs={rows['runs']}")
        art.check("活动名额归还", int(pg_query("select coalesce(sum(active_runs),0) from agents")[0][0]) == 0,
                  f"active_sum={pg_query('select coalesce(sum(active_runs),0) from agents')[0][0]}")
        art.check("Outbox 最终清空", outbox_rows() == [], f"outbox_now={len(outbox_rows())}")

        restart_log = clouds[-1].log.read_text(encoding="utf-8", errors="replace")
        art.check("云端日志记录了意图恢复启动（含 intent_id 与 new_run_id）",
                  intent_id in restart_log and any(r[0] in restart_log for r in runs_after if r[2] == 2),
                  f"intent={intent_id}")

        failed = [c["name"] for c in art.checks if not c["ok"] and not c["name"].startswith("_")]
        return art.summary("PASS" if not failed else "FAIL", {
            "task_id": task_id, "task_status": status, "intent_id": intent_id, "retry_count": retry_count,
            "runs": [list(r) for r in runs_after],
        })
    finally:
        for extra in clouds:
            extra.stop()
        teardown(art, cloud, executor)


if __name__ == "__main__":
    result = run()
    print(json.dumps(result, ensure_ascii=False, indent=1))
    raise SystemExit(0 if result["status"] == "PASS" else 1)
