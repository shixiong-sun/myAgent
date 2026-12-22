"""场景 B：真实网络断开期间产生终态结果（pfctl 包过滤真实阻断 127.0.0.1:8899）。

流程：
  1) 建真实任务并让 codex 开始执行；
  2) 由管理员权限的 osascript 启动 netblock_pf.sh：pfctl 加载规则 drop 8899 端口 TCP 包；
  3) 从本机确认端口不可达（curl / nc 超时）并留证据；
  4) 断网期间 codex 跑完，终态结果只写进执行器本地 SQLite Outbox；
  5) 直连 PG 确认云端没有收到该结果（Receipt 数为 0）；
  6) 放行（写 release 文件）→ pfctl 恢复默认 → 确认可达；
  7) 执行器自动补传（不重新提交任务）→ 云端 Receipt + ACK → Outbox 清空。
"""

from __future__ import annotations

import json
import subprocess
import time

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
    ROOT,
    Artifacts,
    db_snapshot,
    outbox_rows,
    pg_query,
    port_open,
    wait_until,
)


class BlockedError(RuntimeError):
    """环境不具备（例如未通过管理员授权）时抛出，标记 BLOCKED。"""


def _net_probe(art: Artifacts, label: str) -> dict:
    """从本机探测 8899 端口可达性（curl + TCP connect），返回证据 dict。"""
    tcp = port_open(8899, timeout=1.0)
    curl = art.run(["curl", "-s", "-m", "3", "-o", "/dev/null", "-w", "%{http_code}", "http://127.0.0.1:8899/health"],
                   timeout=15, label=f"{label} curl probe")
    ev = {"ts": time.time(), "tcp_connect": tcp, "curl_exit": curl.returncode, "curl_http": curl.stdout.strip(),
          "curl_stderr": curl.stderr.strip()[:200]}
    return ev


def run() -> dict:
    """执行场景 B。"""
    art = Artifacts.create("B_real_network_outage")
    cloud, executor = prepare(art)
    block_proc: subprocess.Popen[str] | None = None
    try:
        workdir = make_workdir(art)
        (workdir / "sample.py").write_text(
            "\n\n".join(
                f'def fn_{i}(a: int, b: int) -> int:\n    """第 {i} 个函数。"""\n    total = 0\n    for k in range(b):\n        total += a * k\n    return total + {i}\n'
                for i in range(1, 40)
            ),
            encoding="utf-8",
        )
        task_id = submit_task(
            art,
            f"请完整分析 {workdir}/sample.py 里 39 个函数的实现逻辑与风险点，给出详细结论。只读，不要改文件。",
            workdir,
        )
        approve_task(art, task_id)
        started = wait_until(
            lambda: pg_query("select count(*) from agent_runs where task_id=%s and status='running'", (task_id,))[0][0] >= 1,
            timeout=90, interval=0.2, what="codex 已开始执行",
        )
        art.check("任务已开始执行（codex running）", started, f"task={task_id}")
        time.sleep(2.0)  # 让 codex 真正跑起来再断网

        # ---- 断网：pfctl（管理员授权）
        rule_file = art.dir / "pf_rules.conf"
        ready = art.dir / "pf_blocked.flag"
        release = art.dir / "pf_release.flag"
        done = art.dir / "pf_restored.flag"
        script = ROOT / "scripts/e2e_phase3_real/netblock_pf.sh"
        shell_cmd = f"/bin/zsh {script} {rule_file} {ready} {release} {done}"
        osa = [
            "osascript", "-e",
            f'do shell script "{shell_cmd}" with administrator privileges',
        ]
        block_proc = subprocess.Popen(osa, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)  # noqa: S603
        blocked = wait_until(lambda: ready.exists(), timeout=300, interval=0.3, what="pfctl 规则生效（等待系统管理员授权）")
        if not blocked:
            err = ""
            if block_proc.poll() is not None:
                out, errout = block_proc.communicate(timeout=5)
                err = (errout or out or "").strip()[:400]
            art.write_json("block_failed.json", {"osascript_returncode": block_proc.poll(), "error": err})
            raise BlockedError(f"pfctl 未生效（可能未通过管理员授权）：{err}")
        art.check("pf 包过滤规则已生效（管理员授权通过）", True, f"rules={rule_file.name} ready_ts={ready.read_text().strip()}")

        # ---- 确认真的不可达
        probe_blocked = _net_probe(art, "blocked")
        art.write_json("probe_during_block.json", probe_blocked)
        art.check("断网期间端口不可达（TCP 连接失败 + curl 失败）",
                  probe_blocked["tcp_connect"] is False and probe_blocked["curl_exit"] != 0,
                  json.dumps(probe_blocked, ensure_ascii=False))

        # ---- 断网期间等 codex 跑完：结果只落本地 Outbox
        got_local = wait_until(lambda: len(outbox_rows()) >= 1, timeout=240, interval=0.3, what="断网期间终态结果落入本地 Outbox")
        rows_now = outbox_rows()
        art.write_json("outbox_during_outage.json", rows_now)
        art.check("断网期间终态结果仍落本地 Outbox", got_local and bool(rows_now),
                  json.dumps([{"result_id": r.get("result_id"), "run_id": r.get("run_id"), "status": r.get("status"),
                               "sent_at": r.get("sent_at"), "dead_letter_at": r.get("dead_letter_at")} for r in rows_now], ensure_ascii=False))
        result_id = str(rows_now[0]["result_id"]) if rows_now else ""
        run_id = str(rows_now[0]["run_id"]) if rows_now else ""
        art.write("ids.txt", f"task_id={task_id}\nrun_id={run_id}\nresult_id={result_id}\n")

        # 断网期间云端没有收到（直连 PG 查证）
        rc_during = pg_query("select count(*) from agent_result_receipts where task_id=%s", (task_id,))
        art.check("断网期间云端没有收到该结果（Receipt 数为 0）", int(rc_during[0][0]) == 0, f"receipts={rc_during[0][0]}")
        probe_still_blocked = _net_probe(art, "blocked_again")
        art.write_json("probe_during_block_2.json", probe_still_blocked)
        art.check("此刻网络仍处于阻断状态", probe_still_blocked["tcp_connect"] is False,
                  f"tcp={probe_still_blocked['tcp_connect']} curl_exit={probe_still_blocked['curl_exit']}")
        art.write("executor_outage_log_tail.txt",
                  executor.log.read_text(encoding="utf-8", errors="replace")[-4000:] if executor.log.exists() else "")

        # ---- 恢复网络：放行 → pfctl 恢复默认
        release.write_text(str(time.time()), encoding="utf-8")
        restored = wait_until(lambda: done.exists(), timeout=60, interval=0.2, what="pfctl 规则撤销")
        art.check("网络阻断已撤销（pf 恢复默认配置）", restored, f"done_ts={done.read_text().strip() if done.exists() else '?'}")
        if block_proc.poll() is None:
            block_proc.wait(timeout=15)
        art.write_json("osascript_result.json", {"returncode": block_proc.returncode})

        reachable = wait_until(lambda: port_open(8899, timeout=1.0), timeout=20, interval=0.2, what="端口恢复可达")
        probe_after = _net_probe(art, "restored")
        art.write_json("probe_after_restore.json", probe_after)
        art.check("恢复网络后端口重新可达", reachable and probe_after["tcp_connect"] is True,
                  json.dumps(probe_after, ensure_ascii=False))

        # ---- 自动补传：不重新提交任务
        cleared = wait_until(lambda: outbox_rows() == [], timeout=180, interval=0.5, what="断网恢复后自动补传并收到 ACK")
        art.check("恢复后执行器自动补传（不需要重新提交任务）并清空 Outbox", cleared,
                  f"outbox_now={len(outbox_rows())}")
        status = wait_terminal(art, task_id, timeout=120)
        art.check("任务最终成功", status in {"succeeded", "partial"}, f"status={status}")
        rows = task_ids(art, task_id)
        receipts = pg_query("select result_id,status,duplicate_count,acked_at from agent_result_receipts where task_id=%s", (task_id,))
        art.write_json("db_after.json", db_snapshot())
        art.write_json("ids_after.json", rows)
        art.write_json("outbox_after.json", outbox_rows())
        art.check("云端最终收到 Receipt（1 条）并 ACK", len(receipts) == 1 and receipts[0][3] is not None,
                  f"receipts={receipts}")
        art.check("同一个 result_id 未重复建 Receipt",
                  len(receipts) == 1 and receipts[0][0] == result_id, f"result_id={result_id}")
        art.check("没有产生 RetryIntent、没有重复结算",
                  rows["retry_intents"] == [] and len(rows["runs"]) == 1,
                  f"intents={rows['retry_intents']} runs={len(rows['runs'])}")
        art.check("活动名额归还", int(pg_query("select coalesce(sum(active_runs),0) from agents")[0][0]) == 0,
                  f"active_sum={pg_query('select coalesce(sum(active_runs),0) from agents')[0][0]}")

        failed = [c["name"] for c in art.checks if not c["ok"] and not c["name"].startswith("_")]
        return art.summary("PASS" if not failed else "FAIL", {
            "task_id": task_id, "task_status": status, "result_id": result_id, "run_id": run_id,
            "outage_window": {"blocked_flag": str(ready), "released_flag": str(done)},
        })
    finally:
        try:
            if block_proc is not None and block_proc.poll() is None:
                (art.dir / "pf_release.flag").write_text("cleanup", encoding="utf-8")
                block_proc.wait(timeout=30)
        except Exception:
            pass
        teardown(art, cloud, executor)


if __name__ == "__main__":
    try:
        result = run()
    except BlockedError as exc:
        print(f"[BLOCKED] {exc}")
        raise SystemExit(3)
    print(json.dumps(result, ensure_ascii=False, indent=1))
    raise SystemExit(0 if result["status"] == "PASS" else 1)
