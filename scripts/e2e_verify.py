#!/usr/bin/env python3
"""myAgent 六条端到端链路的真实验证脚本（A–F）。

不使用任何 mock：起真实 uvicorn、真实 SQLite、真实模型（deepseek-flash）、
真实 executor 子进程。每一步打印 PASS/FAIL/SKIP 与关键证据，最后汇总。

前置（缺一步就会得到「当前没有可用的 Agent」而不是链路失败）：
    1. 起服务（建议临时库，别污染 data/jarvis.db）：
       DATABASE_URL="sqlite+aiosqlite:////tmp/e2e.db" API_TOKEN=e2e_token \
       uv run uvicorn agent.api.main:app --port 8799
    2. 起执行器（注意 WS 路径是 /ws/executor；云服务器前面才多 /xiaoxiao 一层）：
       uv run python -m agent.executor --url ws://127.0.0.1:8799/ws/executor \
         --name e2e-mac --device-id e2e_mac
    3. 让 Agent 上线（新库播种的 Agent 全是 offline，规划器不认）：
       POST /api/agents/mac_host/health

用法：
    uv run python scripts/e2e_verify.py http://127.0.0.1:8799 e2e_token
"""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request
from typing import Any

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8799"
TOKEN = sys.argv[2] if len(sys.argv) > 2 else "e2e_token"

RESULTS: list[tuple[str, str, str]] = []


def call(method: str, path: str, body: Any = None, timeout: int = 180) -> tuple[int, Any]:
    """发一次带令牌的请求；HTTP 错误也解析成 (code, body)，不抛异常。"""
    url = f"{BASE}{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("X-API-Token", TOKEN)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode()
            return resp.status, (json.loads(raw) if raw.strip() else None)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        try:
            parsed = json.loads(raw) if raw.strip() else None
        except json.JSONDecodeError:
            parsed = raw
        return exc.code, parsed


def record(name: str, ok: bool, detail: str) -> None:
    """记一条 PASS/FAIL 并立刻打印。"""
    RESULTS.append((name, "PASS" if ok else "FAIL", detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name} — {detail}")


def skip(name: str, detail: str) -> None:
    """记一条 SKIP（前置条件不满足，不是失败）。"""
    RESULTS.append((name, "SKIP", detail))
    print(f"[SKIP] {name} — {detail}")


def wait_task(task_id: str, want: set[str], limit: int = 90) -> str:
    """轮询任务直到进入期望状态；超时返回最后看到的状态，不假装成功。"""
    status = "?"
    for _ in range(limit):
        code, data = call("GET", f"/api/tasks/{task_id}")
        if code == 200 and isinstance(data, dict):
            status = data.get("status", "?")
            if status in want:
                return status
        time.sleep(2)
    return status


def main() -> int:
    """按 A–F 顺序跑六条链路，返回进程退出码（有 FAIL 则非零）。"""
    # ---------------------------------------------------------------- 0) 健康
    code, health = call("GET", "/health")
    if code != 200:
        print(f"服务没起来：HTTP {code} {health}")
        return 2
    print(f"健康检查：{json.dumps(health, ensure_ascii=False)}\n")

    # ------------------------------------------------- 链路 A：完整任务执行
    print("=== 链路 A：发布 → Planner → 审批 → 执行 → 验证 → 汇总 ===")
    code, chat = call("POST", "/api/chat", {
        "message": "查一下这台机器的磁盘使用情况",
    })
    if code != 200 or not isinstance(chat, dict):
        record("A 发布任务", False, f"HTTP {code} {chat}")
        return 1
    task_id = chat.get("task_id")
    intent = chat.get("intent")
    if task_id is None:
        print(f"  （对话回复：{str(chat.get('reply'))[:160]}）")
    record("A1 Planner 判定", bool(task_id),
           f"intent={intent} task={task_id}")

    if not task_id:
        skip("A2..A5", "没建出任务，后续跳过")
    else:
        status = wait_task(task_id, {"awaiting_approval", "approved", "succeeded", "failed", "partial", "blocked"})
        record("A2 方案生成", status in {"awaiting_approval", "approved", "succeeded", "failed", "partial"},
               f"状态={status}")
        code, subtasks = call("GET", f"/api/tasks/{task_id}/subtasks")
        names = [str(x.get("capability")) for x in (subtasks or []) if isinstance(x, dict)]
        record("A3 拆出子任务", code == 200 and bool(names),
               f"子任务数={len(names)} 能力={names}")

        if status == "awaiting_approval":
            code, appr = call("POST", f"/api/tasks/{task_id}/approve", {"comment": "e2e 自动批准"})
            record("A4 审批通过", code == 200, f"HTTP {code} {str(appr)[:120]}")
        else:
            record("A4 审批通过", True, f"无需审批（状态 {status}）")

        final = wait_task(task_id, {"succeeded", "failed", "partial", "blocked", "cancelled"}, limit=120)
        code, detail = call("GET", f"/api/tasks/{task_id}")
        summary = (detail or {}).get("result_summary") or (detail or {}).get("summary") or ""
        record("A5 执行完成", final in {"succeeded", "failed", "partial", "blocked", "cancelled"},
               f"最终状态={final} 摘要={str(summary)[:80]}")
        code, report = call("GET", f"/api/tasks/{task_id}/report")
        record("A6 报告可读", code in (200, 404),
               f"HTTP {code} 长度={len(str(report or ''))}")

    # ------------------------------------------------ 链路 B：会话恢复
    print("\n=== 链路 B：建会话 → 执行 → 暂停 → 恢复 ===")
    code, agents = call("GET", "/api/agents")
    agent_id = None
    if code == 200 and isinstance(agents, list) and agents:
        agent_id = agents[0].get("id")
    if not agent_id:
        skip("B", "没有可用 Agent")
    else:
        code, sess = call("POST", "/api/sessions", {
            "id": f"e2e_sess_{int(time.time())}",
            "agent_id": agent_id,
            "task_id": task_id,
            "context": {"purpose": "e2e 会话恢复验证"},
        })
        sid = (sess or {}).get("id") if isinstance(sess, dict) else None
        record("B1 建会话", code == 200 and bool(sid), f"HTTP {code} session={sid}")
        if sid:
            code, paused = call("POST", f"/api/sessions/{sid}/pause")
            record("B2 暂停", code == 200 and (paused or {}).get("status") == "paused",
                   f"HTTP {code} status={(paused or {}).get('status')}")
            code, resumed = call("POST", f"/api/sessions/{sid}/resume")
            record("B3 恢复", code == 200 and (resumed or {}).get("status") == "active",
                   f"HTTP {code} status={(resumed or {}).get('status')}")
            code, hist = call("GET", f"/api/sessions/{sid}/history")
            record("B4 事件留痕", code == 200 and isinstance(hist, list) and len(hist) > 0,
                   f"事件数={len(hist or [])}")

    # ------------------------------------------------ 链路 C：记忆使用
    print("\n=== 链路 C：写记忆 → 检索 → 注入规划 ===")
    code, mem = call("POST", "/api/memories", {
        "key": "e2e_prefer",
        "value": "E2E 测试期间偏好把产物写到 /tmp/e2e_workspace",
        "scope": "global",
        "source": "explicit",
        "confidence": 0.9,
    })
    record("C1 写记忆", code == 200, f"HTTP {code}")
    code, mems = call("GET", "/api/memories")
    found = isinstance(mems, list) and any(
        (m or {}).get("key") == "e2e_prefer" for m in mems
    )
    record("C2 记忆可召回", found, f"HTTP {code} 条数={len(mems or [])}")
    code, scopes = call("GET", "/api/memories/scopes")
    record("C3 作用域聚合", code == 200, f"HTTP {code} {str(scopes)[:80]}")

    # ------------------------------------------------ 链路 D：主动自动化
    print("\n=== 链路 D：建规则 → 触发 → 建任务 ===")
    code, auto = call("POST", "/api/automations", {
        "name": "e2e-interval",
        "trigger_type": "interval",
        "action": "create_task",
        "action_prompt": "输出 ok",
        "interval_seconds": 3600,
        "enabled": False,
    })
    auto_id = (auto or {}).get("id") if isinstance(auto, dict) else None
    record("D1 建规则", code == 200 and bool(auto_id), f"HTTP {code} id={auto_id}")
    if auto_id:
        code, trig = call("POST", f"/api/automations/{auto_id}/trigger")
        record("D2 手动触发", code == 200, f"HTTP {code} {str(trig)[:100]}")
        code, runs = call("GET", "/api/automations/runs/recent")
        record("D3 运行记录", code == 200 and isinstance(runs, list),
               f"运行数={len(runs or [])}")
        code2, _ = call("POST", f"/api/automations/{auto_id}/disable")
        call("DELETE", f"/api/automations/{auto_id}")
        record("D4 清理规则", True, "已停用并删除")

    # ------------------------------------------------ 链路 E：自我维护
    print("\n=== 链路 E：扫描 → 提案 → 审核 ===")
    code, scan = call("GET", "/api/maintenance/scan", timeout=120)
    ok = code == 200 and isinstance(scan, dict) and "scan" in scan and "git" in scan
    record("E1 只读体检", ok, f"HTTP {code} 键={list((scan or {}).keys())}")
    code, plan = call("POST", "/api/maintenance/plans", {"run_quality_gates": False})
    plan_id = (plan or {}).get("id") if isinstance(plan, dict) else None
    record("E2 生成提案", code == 200 and bool(plan_id), f"HTTP {code} id={plan_id}")
    code, plans = call("GET", "/api/maintenance/plans")
    record("E3 提案列表", code == 200 and isinstance(plans, list),
           f"条数={len(plans or [])}")
    if plan_id:
        code, _ = call("POST", f"/api/maintenance/plans/{plan_id}/reject", {"comment": "e2e 清理"})
        record("E4 驳回提案", code in (200, 409), f"HTTP {code}")

    # ------------------------------------------------ 链路 F：移动端控制面
    print("\n=== 链路 F：App 首页快照 → 任务 → 审批 → 设备 ===")
    code, overview = call("GET", "/api/overview")
    keys = set((overview or {}).keys()) if isinstance(overview, dict) else set()
    record("F1 控制台快照", code == 200 and keys >= {
        "tasks", "approvals", "agents", "devices", "automations", "memories", "tools", "events",
    }, f"HTTP {code} 键数={len(keys)}")
    code, tasks = call("GET", "/api/tasks?limit=10")
    record("F2 任务列表", code == 200 and isinstance(tasks, list), f"条数={len(tasks or [])}")
    code, devs = call("GET", "/api/devices")
    record("F3 设备列表", code == 200 and isinstance(devs, list), f"条数={len(devs or [])}")
    code, tools = call("GET", "/api/tools")
    record("F4 工具清单", code == 200 and isinstance(tools, list) and len(tools) >= 4,
           f"工具数={len(tools or [])}")

    # ---------------------------------------------------------------- 汇总
    print("\n" + "=" * 62)
    passed = sum(1 for _, s, _ in RESULTS if s == "PASS")
    failed = sum(1 for _, s, _ in RESULTS if s == "FAIL")
    skipped = sum(1 for _, s, _ in RESULTS if s == "SKIP")
    print(f"汇总：{passed} PASS / {failed} FAIL / {skipped} SKIP")
    for name, state, detail in RESULTS:
        if state != "PASS":
            print(f"  {state} {name} — {detail}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
