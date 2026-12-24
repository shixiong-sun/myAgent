"""PR #11 真实链路场景 A / A2 / B1 / B2 / B3。

用法：PYTHONPATH=src python scenarios_pr11.py A|A2|B1|B2|B3
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness_pr11 as h  # noqa: E402

OUT_ROOT = h.SCRATCH / "scenarios"


def expected_stdout(tag: str, lines: int) -> list[str]:
    return [f"[stdout] STDOUT[{tag}] line {i}" for i in range(1, lines + 1)]


def expected_stderr(tag: str, lines: int) -> list[str]:
    return [f"[stderr] STDERR[{tag}] err {i}" for i in range(1, lines + 1)]


def scenario_a() -> dict[str, Any]:
    """A. 正常多行 stdout/stderr 持久化 + 顺序 + 关联字段 + API。"""
    out = OUT_ROOT / "A_normal"
    root = h.clean_dir(h.SCRATCH / "A11")
    stack = h.Stack(root)
    result: dict[str, Any] = {"scenario": "A_normal_agent_log_persistence"}
    try:
        stack.start()
        task_id = "task_pr11_a"
        directive = "PR11[tag=A,lines=6,stderr=3,exit=0]"
        stack.seed_and_approve(
            task_id,
            [
                {
                    "id": "sub_a",
                    "title": "输出多行日志",
                    "description": f"按指令输出日志：{directive}",
                    "capability": h.CAPABILITY,
                    "depends_on": [],
                }
            ],
            user_input="PR11 正常日志持久化验证",
        )
        final = stack.wait_terminal(task_id, timeout=60)
        meta = stack.task_meta(task_id)
        db_rows = stack.logs_of_task(task_id)
        code, api_rows = stack.api_logs(task_id)
        # SSE/事件回放不应包含 agent_log/agent_progress（只回放进度事件）
        replay_probe = stack.db_rows(
            "SELECT kind, COUNT(*) FROM execution_logs WHERE task_id=? GROUP BY kind ORDER BY kind",
            (task_id,),
        )
        agent_logs = [r for r in db_rows if r["kind"] == "agent_log"]
        messages = [r["message"] for r in agent_logs]
        expected = expected_stdout("A", 6) + expected_stderr("A", 3)
        run_id = meta["runs"][0]["id"] if meta["runs"] else None
        subtask_id = meta["subtasks"][0]["id"] if meta["subtasks"] else None
        api_messages = [row.get("message") for row in api_rows] if isinstance(api_rows, list) else None
        api_agent_logs = (
            [row for row in api_rows if row.get("kind") == "agent_log"] if isinstance(api_rows, list) else []
        )
        result.update(
            {
                "task_id": task_id,
                "final_status": final.get("status"),
                "task_meta": meta,
                "db_rows_count": len(db_rows),
                "db_kinds": [list(x) for x in replay_probe],
                "agent_log_count": len(agent_logs),
                "agent_log_messages": messages,
                "expected_messages": expected,
                "order_matches": messages == expected,
                "associations": {
                    "run_ids": sorted({r["run_id"] for r in agent_logs}),
                    "subtask_ids": sorted({r["subtask_id"] for r in agent_logs}),
                    "agent_ids": sorted({r["agent_id"] for r in agent_logs}),
                    "device_ids": sorted({r["device_id"] for r in agent_logs}),
                    "expected_run_id": run_id,
                    "expected_subtask_id": subtask_id,
                    "expected_agent_id": h.AGENT_ID,
                },
                "log_levels": sorted({r["level"] for r in agent_logs}),
                "api_status": code,
                "api_rows_count": len(api_rows) if isinstance(api_rows, list) else None,
                "api_fields_present": sorted(api_rows[0].keys()) if isinstance(api_rows, list) and api_rows else None,
                "api_kinds": sorted({row.get("kind") for row in api_rows}) if isinstance(api_rows, list) else None,
                "api_agent_log_messages": [row.get("message") for row in api_agent_logs],
                "pass": bool(
                    final.get("status") == "succeeded"
                    and messages == expected
                    and len(agent_logs) == len(expected)
                    and {r["run_id"] for r in agent_logs} == {run_id}
                    and {r["subtask_id"] for r in agent_logs} == {subtask_id}
                    and {r["agent_id"] for r in agent_logs} == {h.AGENT_ID}
                    and code == 200
                    and [row.get("message") for row in api_agent_logs] == expected
                ),
            }
        )
    finally:
        stack.write_logs_to(out)
        stack.stop()
    h.write_json(out / "result.json", result)
    summary = {k: result.get(k) for k in ("scenario", "pass", "final_status", "agent_log_count", "order_matches", "associations", "api_status")}
    print(json.dumps(summary, ensure_ascii=False)[:1800])
    return result


def scenario_a2() -> dict[str, Any]:
    """A2/C. >200 条日志分页 + 服务重启后日志仍在。"""
    out = OUT_ROOT / "A2_bulk_pagination_restart"
    root = h.clean_dir(h.SCRATCH / "A211")
    stack = h.Stack(root)
    result: dict[str, Any] = {"scenario": "A2_bulk_pagination_and_restart"}
    try:
        stack.start()
        task_id = "task_pr11_a2"
        directive = "PR11[tag=BULK,lines=215,stderr=10,exit=0]"
        stack.seed_and_approve(
            task_id,
            [
                {
                    "id": "sub_bulk",
                    "title": "输出大量日志",
                    "description": f"按指令输出日志：{directive}",
                    "capability": h.CAPABILITY,
                    "depends_on": [],
                }
            ],
            user_input="PR11 批量日志分页验证",
        )
        final = stack.wait_terminal(task_id, timeout=90)
        db_rows = stack.logs_of_task(task_id)
        total_db = len(db_rows)
        # 1) 默认 limit=200
        code_first, first_page = stack.api_logs(task_id)
        # 2) after_id 游标连续读取直到为空
        collected: list[dict[str, Any]] = []
        cursor = 0
        pages = 0
        code_all = 0
        while True:
            code, page = stack.api_logs(task_id, limit=200, after_id=cursor)
            code_all = code
            pages += 1
            if code != 200 or not isinstance(page, list):
                break
            if not page:
                break
            collected.extend(page)
            cursor = int(page[-1]["id"])
            if len(collected) > 2000:
                break
        ids = [int(row["id"]) for row in collected]
        agent_log_rows = [r for r in db_rows if r["kind"] == "agent_log"]
        messages = [r["message"] for r in agent_log_rows]
        expected = expected_stdout("BULK", 215) + expected_stderr("BULK", 10)
        # 3) 重启云端（同 DB）后日志仍在
        stack.stop_executor()
        stack.stop_cloud()
        stack.cloud = h.start_uvicorn(stack.port, stack.env, stack.root / "cloud_restart.log")
        h.wait_for_health(stack.cloud, stack.base_url, h.E2E_API_TOKEN, timeout=40.0)
        code_after_restart, after_restart = stack.api_logs(task_id, limit=1000)
        result.update(
            {
                "task_id": task_id,
                "final_status": final.get("status"),
                "db_total_rows": total_db,
                "db_kinds": [list(x) for x in stack.db_rows(
                    "SELECT kind, COUNT(*) FROM execution_logs WHERE task_id=? GROUP BY kind ORDER BY kind",
                    (task_id,),
                )],
                "agent_log_count": len(agent_log_rows),
                "expected_agent_log_count": len(expected),
                "messages_match_expected": messages == expected,
                "first_page_status": code_first,
                "first_page_len": len(first_page) if isinstance(first_page, list) else None,
                "cursor_pages": pages,
                "cursor_collected": len(collected),
                "cursor_status": code_all,
                "cursor_ids_strictly_increasing": all(a < b for a, b in zip(ids, ids[1:])),
                "cursor_matches_db_total": len(collected) == total_db,
                "restart_api_status": code_after_restart,
                "restart_rows": len(after_restart) if isinstance(after_restart, list) else None,
                "restart_preserves_all_rows": isinstance(after_restart, list) and len(after_restart) == total_db,
                "restart_preserves_agent_logs": isinstance(after_restart, list)
                and [r["message"] for r in after_restart if r.get("kind") == "agent_log"] == expected,
                "pass": bool(
                    final.get("status") == "succeeded"
                    and len(agent_log_rows) == len(expected)
                    and messages == expected
                    and code_first == 200
                    and isinstance(first_page, list)
                    and len(first_page) == min(200, total_db)
                    and code_all == 200
                    and len(collected) == total_db
                    and all(a < b for a, b in zip(ids, ids[1:]))
                    and code_after_restart == 200
                    and isinstance(after_restart, list)
                    and len(after_restart) == total_db
                ),
            }
        )
    finally:
        stack.write_logs_to(out)
        stack.stop()
    h.write_json(out / "result.json", result)
    summary = {k: result.get(k) for k in ("scenario", "pass", "final_status", "db_total_rows", "agent_log_count", "first_page_len", "cursor_pages", "cursor_collected", "restart_rows")}
    print(json.dumps(summary, ensure_ascii=False)[:1200])
    return result


def scenario_b1() -> dict[str, Any]:
    """B1. Agent 中途失败：stderr/stdout 仍持久化，终态失败不被伪造为成功。"""
    out = OUT_ROOT / "B1_failed_agent"
    root = h.clean_dir(h.SCRATCH / "B111")
    stack = h.Stack(root)
    result: dict[str, Any] = {"scenario": "B1_agent_failed_still_persists_logs"}
    try:
        stack.start()
        task_id = "task_pr11_b1"
        directive = "PR11[tag=FAIL,lines=4,stderr=3,exit=1]"
        stack.seed_and_approve(
            task_id,
            [
                {
                    "id": "sub_fail",
                    "title": "失败任务输出日志",
                    "description": f"按指令输出并失败：{directive}",
                    "capability": h.CAPABILITY,
                    "depends_on": [],
                }
            ],
            user_input="PR11 失败场景",
        )
        final = stack.wait_terminal(task_id, timeout=60)
        meta = stack.task_meta(task_id)
        db_rows = stack.logs_of_task(task_id)
        agent_logs = [r for r in db_rows if r["kind"] == "agent_log"]
        messages = [r["message"] for r in agent_logs]
        expected = expected_stdout("FAIL", 4) + expected_stderr("FAIL", 3)
        code, api_rows = stack.api_logs(task_id)
        result.update(
            {
                "task_id": task_id,
                "final_status": final.get("status"),
                "api_task_status": final.get("status"),
                "task_meta": meta,
                "agent_log_count": len(agent_logs),
                "agent_log_messages": messages,
                "expected_messages": expected,
                "order_matches": messages == expected,
                "error_logs_present": any(
                    r["kind"] == "agent_log" and r["message"].startswith("[stderr]") for r in db_rows
                ),
                "api_status": code,
                "api_has_stderr": isinstance(api_rows, list)
                and any(row.get("message", "").startswith("[stderr]") for row in api_rows),
                "pass": bool(
                    final.get("status") == "failed"
                    and messages == expected
                    and meta["runs"]
                    and meta["runs"][0]["status"] == "failed"
                    and meta["runs"][0]["exit_code"] == 1
                    and meta["subtasks"]
                    and meta["subtasks"][0]["status"] == "failed"
                ),
            }
        )
    finally:
        stack.write_logs_to(out)
        stack.stop()
    h.write_json(out / "result.json", result)
    summary = {k: result.get(k) for k in ("scenario", "pass", "final_status", "agent_log_count", "order_matches")}
    print(json.dumps(summary, ensure_ascii=False)[:1200])
    return result


def scenario_b2() -> dict[str, Any]:
    """B2. Agent 被取消：取消前日志保留，终态为 cancelled，不伪造成功。"""
    out = OUT_ROOT / "B2_cancelled_agent"
    root = h.clean_dir(h.SCRATCH / "B211")
    stack = h.Stack(root)
    result: dict[str, Any] = {"scenario": "B2_agent_cancelled_logs_persisted"}
    try:
        stack.start()
        task_id = "task_pr11_b2"
        directive = "PR11[tag=CANCEL,lines=400,stderr=2,exit=0,interval=0.12]"
        stack.seed_and_approve(
            task_id,
            [
                {
                    "id": "sub_cancel",
                    "title": "长任务用于取消",
                    "description": f"按指令持续输出：{directive}",
                    "capability": h.CAPABILITY,
                    "depends_on": [],
                }
            ],
            user_input="PR11 取消场景",
        )
        deadline = time.monotonic() + 40
        log_rows: list[dict[str, Any]] = []
        while time.monotonic() < deadline:
            log_rows = [r for r in stack.logs_of_task(task_id) if r["kind"] == "agent_log"]
            if len(log_rows) >= 4:
                break
            time.sleep(0.2)
        t0 = time.monotonic()
        with stack.http() as client:
            cancel_resp = client.post(f"/api/tasks/{task_id}/cancel")
        final = stack.wait_terminal(task_id, timeout=45)
        cancel_latency = round(time.monotonic() - t0, 2)
        meta = stack.task_meta(task_id)
        db_rows = stack.logs_of_task(task_id)
        agent_logs = [r for r in db_rows if r["kind"] == "agent_log"]
        messages = [r["message"] for r in agent_logs]
        result.update(
            {
                "task_id": task_id,
                "cancel_http_status": cancel_resp.status_code,
                "cancel_latency_seconds": cancel_latency,
                "final_status": final.get("status"),
                "task_meta": meta,
                "agent_log_count_at_cancel": len(messages),
                "agent_log_count": len(agent_logs),
                "first_messages": messages[:6],
                "messages_sequential": messages == expected_stdout("CANCEL", len(messages))[: len(messages)],
                "pass": bool(
                    cancel_resp.status_code == 200
                    and final.get("status") == "cancelled"
                    and len(agent_logs) >= 4
                    and messages == expected_stdout("CANCEL", len(messages))[: len(messages)]
                    and meta["runs"]
                    and meta["runs"][0]["status"] == "cancelled"
                ),
            }
        )
    finally:
        stack.write_logs_to(out)
        stack.stop()
    h.write_json(out / "result.json", result)
    summary = {k: result.get(k) for k in ("scenario", "pass", "final_status", "agent_log_count", "cancel_latency_seconds")}
    print(json.dumps(summary, ensure_ascii=False)[:1200])
    return result


def scenario_b3() -> dict[str, Any]:
    """B3. 并行两个任务的日志不能串任务（tag ALPHA / BRAVO）。"""
    out = OUT_ROOT / "B3_parallel_tasks_isolation"
    root = h.clean_dir(h.SCRATCH / "B311")
    stack = h.Stack(root)
    result: dict[str, Any] = {"scenario": "B3_parallel_tasks_logs_isolated"}
    try:
        stack.start()
        specs = {
            "task_pr11_p1": ("ALPHA", "sub_p1"),
            "task_pr11_p2": ("BRAVO", "sub_p2"),
        }
        for task_id, (tag, sub_id) in specs.items():
            stack.seed_and_approve(
                task_id,
                [
                    {
                        "id": sub_id,
                        "title": f"并行任务 {tag}",
                        "description": f"按指令输出：PR11[tag={tag},lines=8,stderr=2,exit=0,interval=0.04]",
                        "capability": h.CAPABILITY,
                        "depends_on": [],
                    }
                ],
                user_input=f"PR11 并行验证 {tag}",
            )
        results: dict[str, Any] = {}
        for task_id, (tag, sub_id) in specs.items():
            final = stack.wait_terminal(task_id, timeout=90)
            meta = stack.task_meta(task_id)
            db_rows = stack.logs_of_task(task_id)
            agent_logs = [r for r in db_rows if r["kind"] == "agent_log"]
            messages = [r["message"] for r in agent_logs]
            expected = expected_stdout(tag, 8) + expected_stderr(tag, 2)
            other_tag = "BRAVO" if tag == "ALPHA" else "ALPHA"
            results[task_id] = {
                "tag": tag,
                "final_status": final.get("status"),
                "agent_log_count": len(agent_logs),
                "messages": messages,
                "matches_expected": messages == expected,
                "contains_other_tag": any(other_tag in m for m in messages),
                "run_ids": sorted({r["run_id"] for r in agent_logs}),
                "expected_run_ids": [r["id"] for r in meta["runs"]],
                "subtask_ids": sorted({r["subtask_id"] for r in agent_logs}),
                "agent_ids": sorted({r["agent_id"] for r in agent_logs}),
            }
        all_ok = True
        for task_id, (tag, _sub) in specs.items():
            entry = results[task_id]
            all_ok = all_ok and (
                entry["final_status"] == "succeeded"
                and entry["matches_expected"]
                and entry["contains_other_tag"] is False
                and entry["run_ids"] == entry["expected_run_ids"]
                and entry["subtask_ids"] == [specs[task_id][1]]
                and entry["agent_ids"] == [h.AGENT_ID]
            )
        result["tasks"] = results
        result["pass"] = bool(all_ok)
    finally:
        stack.write_logs_to(out)
        stack.stop()
    h.write_json(out / "result.json", result)
    summary = {"scenario": result["scenario"], "pass": result["pass"], "tasks": {k: {kk: v.get(kk) for kk in ("final_status", "agent_log_count", "matches_expected", "contains_other_tag")} for k, v in result.get("tasks", {}).items()}}
    print(json.dumps(summary, ensure_ascii=False)[:1200])
    return result


SCEN = {"A": scenario_a, "A2": scenario_a2, "B1": scenario_b1, "B2": scenario_b2, "B3": scenario_b3}

if __name__ == "__main__":
    name = sys.argv[1]
    SCEN[name]()
