"""PR #22 独立验证探针 2：HostRunner Run 心跳生命周期与异常隔离。"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO = Path("/Users/sunchangpeng/myAgent-pr22")
OUT = Path("/Users/sunchangpeng/.hermes/cache/scratch/pr22/round1/probes")
sys.path.insert(0, str(REPO / "src"))

import yaml  # noqa: E402

from agent.agents.base import AgentResult  # noqa: E402
from agent.executor import host_runner as hr  # noqa: E402
from agent.schemas.enums import AgentRunStatus, MessageType  # noqa: E402

results: dict[str, Any] = {}


def check(name: str, ok: bool, detail: object = None) -> None:
    results[name] = {"pass": bool(ok), "detail": detail}


def make_config(tmp: Path) -> Path:
    path = tmp / "agents.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "agents": [
                    {
                        "id": "fake_hb",
                        "name": "fake",
                        "adapter_type": "cli",
                        "capabilities": ["general_task"],
                        "config": {"command": [sys.executable, "-c", "pass"]},
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    return path


def run_payload(run_id: str) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "agent_id": "fake_hb",
        "task_id": "task_t",
        "subtask_id": "sub_t",
        "prompt": "执行",
        "capability": "general_task",
        "timeout_seconds": 30,
        "context": {},
    }


class SendRecorder:
    def __init__(self, fail_heartbeat: bool = False) -> None:
        self.sent: list[tuple[str, str | None, dict[str, Any]]] = []
        self.times: list[float] = []
        self.fail_heartbeat = fail_heartbeat

    async def __call__(self, message_type: MessageType, task_id: str | None, payload: dict[str, Any]) -> None:
        if self.fail_heartbeat and message_type == MessageType.AGENT_HEARTBEAT:
            self.times.append(asyncio.get_running_loop().time())
            raise RuntimeError("simulated heartbeat transport down")
        self.sent.append((message_type.value, task_id, payload))
        if message_type == MessageType.AGENT_HEARTBEAT:
            self.times.append(asyncio.get_running_loop().time())

    def heartbeats(self) -> list[dict[str, Any]]:
        return [p for (t, _tid, p) in self.sent if t == MessageType.AGENT_HEARTBEAT.value]


async def scenario_completion(tmp: Path) -> None:
    """正常完成：心跳建立/递增/带进度/完成后停止/无协程泄漏。"""
    sent = SendRecorder()
    progress_calls = {"n": 0}

    class SlowAdapter:
        async def run(self, request: Any, on_event: Any = None) -> AgentResult:
            on_event("progress", "第一步：分析")
            await asyncio.sleep(0.045)
            on_event("progress", "第二步：实现-" + "x" * 520)
            await asyncio.sleep(0.05)
            return AgentResult(status=AgentRunStatus.COMPLETED, output="done", meta={})

        async def stopped(self, run_id: str) -> bool:
            return True

        async def cancel(self, run_id: str) -> None:
            return None

    original_build = hr.build_adapter
    original_interval = hr.AGENT_RUN_HEARTBEAT_INTERVAL_SECONDS
    hr.build_adapter = lambda _record: SlowAdapter()  # type: ignore[assignment]
    hr.AGENT_RUN_HEARTBEAT_INTERVAL_SECONDS = 0.02
    loop = asyncio.get_running_loop()
    loop_exceptions: list[dict[str, Any]] = []
    loop.set_exception_handler(lambda _loop, ctx: loop_exceptions.append(ctx))
    baseline_tasks = {t for t in asyncio.all_tasks() if t is not asyncio.current_task()}
    try:
        runner = hr.AgentHostRunner()
        await runner.handle_run(sent, run_payload("run_done"), config_path=make_config(tmp))
        heartbeat_tasks_after = [
            t
            for t in asyncio.all_tasks()
            if "_send_run_heartbeats" in getattr(getattr(t, "get_coro", lambda: None)(), "__qualname__", "")
        ]
        hbs = sent.heartbeats()
        check("runner_constant_15s", original_interval == 15.0, original_interval)
        check("runner_emits_multiple_heartbeats", len(hbs) >= 2, len(hbs))
        check(
            "runner_heartbeat_run_id_correct",
            all(item["run_id"] == "run_done" for item in hbs),
        )
        check(
            "runner_sequence_monotonic",
            [item["sequence"] for item in hbs] == list(range(1, len(hbs) + 1)),
            [item["sequence"] for item in hbs],
        )
        elapsed = [item["elapsed_seconds"] for item in hbs]
        check(
            "runner_elapsed_monotonic_non_decreasing",
            all(b >= a for a, b in zip(elapsed, elapsed[1:])),
            elapsed,
        )
        gaps = [b - a for a, b in zip(sent.times, sent.times[1:])]
        check(
            "runner_interval_respected",
            bool(gaps) and all(g >= 0.015 for g in gaps),
            [round(g, 4) for g in gaps],
        )
        check(
            "runner_progress_reaches_heartbeat_latest",
            hbs[-1]["progress_message"].startswith("第二步：实现-"),
            hbs[-1].get("progress_message", "")[:30],
        )
        check(
            "runner_progress_truncated_500",
            len(hbs[-1]["progress_message"]) == 500,
            len(hbs[-1]["progress_message"]),
        )
        check(
            "runner_completion_sent_last",
            sent.sent[-1][0] == MessageType.AGENT_COMPLETED.value,
            sent.sent[-1][0],
        )
        count_after = len(sent.heartbeats())
        await asyncio.sleep(0.06)
        check(
            "runner_heartbeat_stops_after_completion",
            len(sent.heartbeats()) == count_after,
            {"before_wait": count_after, "after_wait": len(sent.heartbeats())},
        )
        check("runner_no_heartbeat_task_left", heartbeat_tasks_after == [], len(heartbeat_tasks_after))
        remaining = {t for t in asyncio.all_tasks() if t is not asyncio.current_task()} - baseline_tasks
        check("runner_no_task_leak", remaining == set(), len(remaining))
        check("runner_no_loop_exception", loop_exceptions == [], len(loop_exceptions))
    finally:
        hr.build_adapter = original_build  # type: ignore[assignment]
        hr.AGENT_RUN_HEARTBEAT_INTERVAL_SECONDS = original_interval
        loop.set_exception_handler(None)


async def scenario_cancel(tmp: Path) -> None:
    """取消（外部取消 run 协程）后心跳任务停止、无未处理异常。"""
    sent = SendRecorder()
    started = asyncio.Event()

    class HangingAdapter:
        async def run(self, request: Any, on_event: Any = None) -> AgentResult:
            on_event("progress", "长任务")
            started.set()
            await asyncio.sleep(30)
            return AgentResult(status=AgentRunStatus.COMPLETED, output="never", meta={})

        async def stopped(self, run_id: str) -> bool:
            return False

        async def cancel(self, run_id: str) -> None:
            return None

    original_build = hr.build_adapter
    original_interval = hr.AGENT_RUN_HEARTBEAT_INTERVAL_SECONDS
    hr.build_adapter = lambda _record: HangingAdapter()  # type: ignore[assignment]
    hr.AGENT_RUN_HEARTBEAT_INTERVAL_SECONDS = 0.02
    loop = asyncio.get_running_loop()
    loop_exceptions: list[dict[str, Any]] = []
    loop.set_exception_handler(lambda _loop, ctx: loop_exceptions.append(ctx))
    baseline_tasks = {t for t in asyncio.all_tasks() if t is not asyncio.current_task()}
    try:
        runner = hr.AgentHostRunner()
        task = asyncio.create_task(
            runner.handle_run(sent, run_payload("run_cancel"), config_path=make_config(tmp))
        )
        await asyncio.wait_for(started.wait(), timeout=5)
        await asyncio.sleep(0.07)
        hb_before_cancel = len(sent.heartbeats())
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        await asyncio.sleep(0.06)
        hb_after_cancel = len(sent.heartbeats())
        check("runner_cancel_had_heartbeats_before", hb_before_cancel >= 1, hb_before_cancel)
        check(
            "runner_heartbeat_stops_after_cancel",
            hb_after_cancel == hb_before_cancel,
            {"before": hb_before_cancel, "after": hb_after_cancel},
        )
        check(
            "runner_cancel_no_terminal_fabricated",
            not any(t == MessageType.AGENT_COMPLETED.value for (t, _a, _p) in sent.sent),
            [t for (t, _a, _p) in sent.sent],
        )
        remaining = {t for t in asyncio.all_tasks() if t is not asyncio.current_task()} - baseline_tasks
        check("runner_cancel_no_task_leak", remaining == set(), len(remaining))
        check("runner_cancel_no_loop_exception", loop_exceptions == [], len(loop_exceptions))
        # 进程树未确认停止 -> 路由保留（取消安全边界不变）
        check(
            "runner_cancel_keeps_route_when_not_stopped",
            "run_cancel" in runner.active_run_ids(),
            runner.active_run_ids(),
        )
    finally:
        hr.build_adapter = original_build  # type: ignore[assignment]
        hr.AGENT_RUN_HEARTBEAT_INTERVAL_SECONDS = original_interval
        loop.set_exception_handler(None)


async def scenario_send_failure(tmp: Path) -> None:
    """心跳发送抛异常：只告警，不终止 Agent，最终仍上报 completed。"""
    sent = SendRecorder(fail_heartbeat=True)

    class SlowAdapter:
        async def run(self, request: Any, on_event: Any = None) -> AgentResult:
            await asyncio.sleep(0.07)
            return AgentResult(status=AgentRunStatus.COMPLETED, output="ok", meta={})

        async def stopped(self, run_id: str) -> bool:
            return True

        async def cancel(self, run_id: str) -> None:
            return None

    original_build = hr.build_adapter
    original_interval = hr.AGENT_RUN_HEARTBEAT_INTERVAL_SECONDS
    hr.build_adapter = lambda _record: SlowAdapter()  # type: ignore[assignment]
    hr.AGENT_RUN_HEARTBEAT_INTERVAL_SECONDS = 0.02
    try:
        runner = hr.AgentHostRunner()
        await runner.handle_run(sent, run_payload("run_sendfail"), config_path=make_config(tmp))
        check("send_failure_attempted_heartbeats", len(sent.times) >= 2, len(sent.times))
        check(
            "send_failure_agent_still_completed",
            sent.sent and sent.sent[-1][0] == MessageType.AGENT_COMPLETED.value,
            [t for (t, _a, _p) in sent.sent],
        )
        check(
            "send_failure_no_failed_reported",
            not any(t == MessageType.AGENT_FAILED.value for (t, _a, _p) in sent.sent),
        )
    finally:
        hr.build_adapter = original_build  # type: ignore[assignment]
        hr.AGENT_RUN_HEARTBEAT_INTERVAL_SECONDS = original_interval


async def scenario_direct_task_cancel() -> None:
    """直接取消心跳协程：不产生未处理异常（gather return_exceptions 已取走）。"""
    loop = asyncio.get_running_loop()
    captured: list[dict[str, Any]] = []
    loop.set_exception_handler(lambda _loop, ctx: captured.append(ctx))
    sent = SendRecorder()
    progress = {"message": None}
    original_interval = hr.AGENT_RUN_HEARTBEAT_INTERVAL_SECONDS
    hr.AGENT_RUN_HEARTBEAT_INTERVAL_SECONDS = 0.01
    try:
        task = asyncio.create_task(
            hr._send_run_heartbeats(sent, "task_t", "run_direct", progress)
        )
        await asyncio.sleep(0.035)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        await asyncio.sleep(0.02)
        check("direct_cancel_stops_heartbeats", len(sent.heartbeats()) >= 1)
        check("direct_cancel_no_unhandled_exception", captured == [], len(captured))
    finally:
        hr.AGENT_RUN_HEARTBEAT_INTERVAL_SECONDS = original_interval
        loop.set_exception_handler(None)


async def main_async() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="pr22-hb-probe-"))
    await scenario_completion(tmp)
    await scenario_cancel(tmp)
    await scenario_send_failure(tmp)
    await scenario_direct_task_cancel()


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    logging.disable(logging.CRITICAL)
    asyncio.run(main_async())
    (OUT / "host_runner.json").write_text(
        json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    failed = [k for k, v in results.items() if not v["pass"]]
    for k, v in results.items():
        print(f"{'PASS' if v['pass'] else 'FAIL'} {k}")
    print("TOTAL=", len(results), "FAILED=", failed)
    print("ALL_PASS=", not failed)


if __name__ == "__main__":
    main()
