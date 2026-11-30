"""调度中心 CLI 命令：agents --all / runs / subtasks / report / watch。

用 httpx.MockTransport 冒充云端 API，验证 CLI 只依赖公开接口，
并且 agents 模式的 watch 会画子任务树、local 模式退回步骤进度。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

import agent.cli.main as cli

runner = CliRunner()


def _invoke(args: list[str]) -> Any:
    """以固定终端宽度调用 CLI，避免 Rich 在 80 列下把断言用的文字折没。"""
    return runner.invoke(cli.app, args, env={"COLUMNS": "200"})


def _patch_client(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx.Request], httpx.Response],
) -> None:
    """把 CLI 的 _client() 换成 MockTransport 客户端。"""
    transport = httpx.MockTransport(handler)

    def _client() -> httpx.Client:
        return httpx.Client(transport=transport, base_url="http://test", timeout=5.0)

    monkeypatch.setattr(cli, "_client", _client)


def _json(payload: Any, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=payload)


AGENT_ONLINE: dict[str, Any] = {
    "id": "demo_a",
    "name": "演示 A",
    "adapter_type": "cli",
    "capabilities": ["code_analysis"],
    "capability_descriptions": {"code_analysis": "读代码"},
    "enabled": True,
    "status": "online",
    "max_concurrency": 2,
    "timeout_seconds": 60,
    "last_health_at": "2026-12-01T10:00:00+00:00",
    "last_error": None,
    "load": {"running": 1, "max_concurrency": 2},
}
AGENT_DISABLED: dict[str, Any] = {
    **AGENT_ONLINE,
    "id": "demo_b",
    "name": "演示 B",
    "enabled": False,
    "status": "offline",
    "load": {"running": 0, "max_concurrency": 1},
}


def test_agents_list_shows_health_and_all_filter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """默认只列启用 Agent；--all 才包含禁用项；表格含并发与最近健康。"""
    _patch_client(monkeypatch, lambda request: _json([AGENT_ONLINE, AGENT_DISABLED]))

    result = _invoke(["agents"])
    assert result.exit_code == 0, result.output
    assert "最近健康" in result.output
    assert "2026-12-01 10:00" in result.output
    assert "1/2" in result.output
    assert "code_analysis" in result.output
    assert "demo_a" in result.output
    assert "demo_b" not in result.output

    result_all = _invoke(["agents", "--all"])
    assert result_all.exit_code == 0, result_all.output
    assert "demo_b" in result_all.output
    assert "已禁用" in result_all.output


def test_runs_shows_agent_attempt_status_duration_exit_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """runs 表格展示 Agent / 尝试 / 状态 / 耗时 / 退出码。"""
    row = {
        "id": "run_1",
        "subtask_id": "sub_1",
        "subtask_title": "分析现状",
        "agent_id": "demo_agent",
        "attempt": 1,
        "status": "completed",
        "exit_code": 0,
        "duration_seconds": 1.2,
        "duration": "1.2 秒",
        "started_at": None,
        "finished_at": None,
        "output_tail": "",
        "error": None,
        "artifacts": [],
    }
    _patch_client(monkeypatch, lambda request: _json([row]))

    result = _invoke(["runs", "task_1"])
    assert result.exit_code == 0, result.output
    assert "运行记录" in result.output
    assert "demo_agent" in result.output
    assert "分析现状" in result.output
    assert "成功" in result.output
    assert "1.2 秒" in result.output


def test_subtasks_shows_dependencies(monkeypatch: pytest.MonkeyPatch) -> None:
    """subtasks 把全局子任务 ID 映射回 s1/s2 展示依赖。"""
    rows = [
        {
            "id": "sub_1",
            "seq": 1,
            "title": "分析现状",
            "description": "",
            "capability": "code_analysis",
            "status": "completed",
            "agent_id": "demo_agent",
            "dependencies": [],
            "requires_approval": False,
            "approved_at": None,
            "started_at": None,
            "finished_at": None,
            "duration_seconds": 1.0,
            "duration": "1.0 秒",
            "result_summary": "完成",
            "error": None,
        },
        {
            **{
                "id": "sub_2",
                "seq": 2,
                "title": "整理建议",
                "description": "",
                "capability": "general_task",
                "status": "running",
                "agent_id": None,
                "dependencies": ["sub_1"],
                "requires_approval": False,
                "approved_at": None,
                "started_at": None,
                "finished_at": None,
                "duration_seconds": None,
                "duration": "—",
                "result_summary": "",
                "error": None,
            }
        },
    ]
    _patch_client(monkeypatch, lambda request: _json(rows))

    result = _invoke(["subtasks", "task_1"])
    assert result.exit_code == 0, result.output
    assert "子任务：task_1" in result.output
    assert "分析现状" in result.output
    assert "整理建议" in result.output
    assert "成功" in result.output
    assert "执行中" in result.output
    assert "s1" in result.output


def test_report_renders_markdown_and_404_gives_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """report 用 Markdown 渲染；未汇总时给可执行的下一步。"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/report"):
            return _json(
                {
                    "markdown": "## 总体结论\n全部完成。\n\n## 改动文件\n- `a.py`",
                    "structured": {
                        "completed_count": 1,
                        "total": 2,
                        "files": ["a.py"],
                        "total_duration": "1.0 秒",
                    },
                    "status": "succeeded",
                }
            )
        return _json([], status=404)

    _patch_client(monkeypatch, handler)
    result = _invoke(["report", "task_1"])
    assert result.exit_code == 0, result.output
    assert "任务报告 task_1" in result.output
    assert "总体结论" in result.output
    assert "全部完成" in result.output
    assert "1/2 成功" in result.output

    _patch_client(
        monkeypatch,
        lambda request: _json(
            {"detail": "任务尚未完成汇总，报告暂不可用（当前状态：running）"}, status=404
        ),
    )
    result_404 = _invoke(["report", "task_2"])
    assert result_404.exit_code == 1
    assert "xiaoxiao watch task_2" in result_404.output


def test_watch_agents_mode_prints_subtask_tree_and_report_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """agents 模式：画子任务树，完成即打印报告摘要并退出。"""
    subtasks = [
        {
            "id": "sub_1",
            "seq": 1,
            "title": "分析现状",
            "status": "completed",
            "agent_id": "demo_agent",
            "duration": "1.0 秒",
            "requires_approval": False,
            "approved_at": None,
            "error": None,
        }
    ]
    report = {
        "markdown": (
            "## 总体结论\n全部完成。\n\n"
            "## 各 Agent 结果要点\n- 要点一\n- 要点二\n"
        ),
        "structured": {},
        "status": "succeeded",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/subtasks"):
            return _json(subtasks)
        if path.endswith("/report"):
            return _json(report)
        return _json({"id": "task_1", "status": "succeeded", "steps": [], "report": ""})

    _patch_client(monkeypatch, handler)
    sleep_calls: list[float] = []
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: sleep_calls.append(seconds))

    result = _invoke(["watch", "task_1"])
    assert result.exit_code == 0, result.output
    assert "任务 task_1" in result.output
    assert "分析现状" in result.output
    assert "demo_agent" in result.output
    assert "报告摘要" in result.output
    assert "全部完成" in result.output
    assert "要点一" in result.output
    assert "xiaoxiao report task_1" in result.output


def test_watch_local_mode_falls_back_to_step_progress(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """local 模式（没有子任务）：退回原来的步骤进度显示。"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/subtasks"):
            return _json([])
        return _json(
            {
                "id": "task_old",
                "title": "旧任务",
                "status": "succeeded",
                "risk_level": "low",
                "device_id": "mac",
                "steps": [
                    {
                        "seq": 1,
                        "title": "采集系统信息",
                        "status": "done",
                        "exit_code": 0,
                        "duration_ms": 12,
                    }
                ],
                "report": "",
                "error": "",
            }
        )

    _patch_client(monkeypatch, handler)
    result = _invoke(["watch", "task_old"])
    assert result.exit_code == 0, result.output
    assert "步骤执行情况" in result.output
    assert "采集系统信息" in result.output
    assert "12ms" in result.output
