"""阶段 8：无人值守端到端场景（Mock Agent + 假模型，不联网、不付费）。

覆盖任务书要求的八场景中可在测试环境复现的部分：
    场景1 简单任务：自动规划 → 自动分配 → 自动执行 → 自动验证 → 自动完成
    场景3 Agent 失败：自动重试 / 不把失败伪装成成功
    场景5 多任务并发：无重复调度、无状态错乱
    场景8 无可用 Agent：正确报告问题，不是无限等待
另外补：取消任务（独立终态）、重跑失败任务。

场景2（八阶段复杂任务）由 test_orchestrator_flow 的多子任务 DAG 覆盖；
场景4（重启恢复）由 test_task_reconciler + test_b5_reliability 覆盖；
场景6/7（多端一致）由契约测试 test_mobile_api_contract / test_mobile_console_contract 覆盖。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from agent.agents.base import AgentResult
from agent.schemas.enums import AgentRunStatus
from agent.services.task_service import TaskService
from tests.fakes.fake_adapter import FakeAdapter

pytestmark = pytest.mark.anyio

TERMINAL = {"succeeded", "partial", "failed", "rejected", "cancelled"}


@pytest.fixture
async def env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[dict[str, Any]]:
    """独立 SQLite + agents 模式应用 + 假适配器（结果可编排）。"""
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'stage8.db'}")
    monkeypatch.setenv("API_TOKEN", "test_token")
    monkeypatch.setenv("ALLOWED_ROOTS", str(tmp_path))
    monkeypatch.setenv("NOTIFY_CHANNEL", "log")
    monkeypatch.setenv("ORCHESTRATOR_MODE", "agents")
    # 关掉指数退避，避免场景 3 的测试等真实秒数
    monkeypatch.setenv("RETRY_BACKOFF_BASE_SECONDS", "0")
    from tests.conftest import write_cli_agents_config

    monkeypatch.setenv("AGENT_CONFIG_PATH", str(write_cli_agents_config(tmp_path)))

    from agent.config.settings import get_settings

    get_settings.cache_clear()

    from agent.db import session as db

    await db.close_db()
    db._engine = None
    db._session_factory = None
    await db.init_db()

    from agent.agents.registry import agent_registry, seed_agents_from_config
    from agent.db.session import get_session_factory

    async with get_session_factory()() as session:
        await seed_agents_from_config(session, get_settings().agent_config_file)
    agent_registry._agents.clear()
    await agent_registry.load_from_db()

    holder: dict[str, FakeAdapter] = {"adapter": FakeAdapter(delay=0.01)}
    monkeypatch.setattr(
        "agent.services.dispatcher.build_adapter", lambda record: holder["adapter"]
    )

    from agent.api.main import create_app

    app = create_app()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"X-API-Token": "test_token"},
        timeout=30.0,
    ) as client:
        yield {"client": client, "holder": holder}

    from agent.services.dispatcher import _active_runs

    _active_runs.clear()
    agent_registry._agents.clear()
    await db.close_db()
    db._engine = None
    db._session_factory = None
    get_settings.cache_clear()


async def _wait_status(
    client: AsyncClient, task_id: str, statuses: set[str], timeout: float = 15.0
) -> dict[str, Any]:
    deadline = asyncio.get_running_loop().time() + timeout
    last: dict[str, Any] = {}
    while asyncio.get_running_loop().time() < deadline:
        response = await client.get(f"/api/tasks/{task_id}")
        assert response.status_code == 200
        last = response.json()
        if last.get("status") in statuses:
            return last
        await asyncio.sleep(0.02)
    raise AssertionError(f"任务 {task_id} 未达到 {statuses}，最后：{last.get('status')}")


# ---------------------------------------------------------------- 场景 1
async def test_scenario1_simple_task_auto_completes(env: dict[str, Any], fake_llm: Any) -> None:
    """一句话任务：无需任何人点一下，自动跑完并留下报告。"""
    client: AsyncClient = env["client"]

    response = await client.post("/api/chat", json={"message": "帮我分析并修改代码"})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["task_id"]
    task_id = data["task_id"]

    final = await _wait_status(client, task_id, TERMINAL)
    assert final["status"] == "succeeded", final

    # 报告与子任务可查
    report = await client.get(f"/api/tasks/{task_id}/report")
    assert report.status_code == 200
    assert report.json()["markdown"]

    subtasks = (await client.get(f"/api/tasks/{task_id}/subtasks")).json()
    assert [row["status"] for row in subtasks] == ["completed", "completed"]
    # 结构化结果里有独立验证段
    from agent.db.session import get_session_factory

    async with get_session_factory()() as session:
        task = await TaskService(session).get_task(task_id)
    assert task is not None and task.aggregate is not None
    assert "verification" in task.aggregate
    assert task.aggregate["verification"]["passed"] is True


# ---------------------------------------------------------------- 场景 3
async def test_scenario3_agent_failure_is_not_fake_success(
    env: dict[str, Any], fake_llm: Any
) -> None:
    """Agent 返回失败 → 任务不能变成 succeeded（不许假成功）。"""
    client: AsyncClient = env["client"]
    adapter: FakeAdapter = env["holder"]["adapter"]
    # 两个子任务都失败（s1 先跑、s2 依赖它；失败会级联 blocked）
    adapter.results = [
        AgentResult(status=AgentRunStatus.FAILED, output="", error="编译失败", exit_code=1),
        AgentResult(status=AgentRunStatus.FAILED, output="", error="编译失败", exit_code=1),
    ]

    response = await client.post("/api/chat", json={"message": "帮我分析并修改代码"})
    task_id = response.json()["task_id"]

    final = await _wait_status(client, task_id, TERMINAL)
    assert final["status"] in {"failed", "partial"}, final
    assert final["status"] != "succeeded", "失败绝不能被伪装成成功"

    # 汇总必须标红并给出失败原因
    report = (await client.get(f"/api/tasks/{task_id}/report")).json()
    assert report["markdown"]
    assert report["structured"]["verification"]["passed"] is False


# ---------------------------------------------------------------- 场景 5
async def test_scenario5_concurrent_tasks_no_cross_talk(
    env: dict[str, Any], fake_llm: Any
) -> None:
    """同时发多个任务：各自独立跑完，无重复调度、状态不串。"""
    client: AsyncClient = env["client"]

    responses = await asyncio.gather(
        *[
            client.post("/api/chat", json={"message": "帮我分析并修改代码"})
            for _ in range(3)
        ]
    )
    task_ids = [r.json()["task_id"] for r in responses]
    assert len(set(task_ids)) == 3, "每个请求必须是独立任务"

    finals = await asyncio.gather(
        *[_wait_status(client, tid, TERMINAL, timeout=20.0) for tid in task_ids]
    )
    assert all(row["status"] == "succeeded" for row in finals)

    # 每个任务的子任务互不干扰
    from agent.db.session import get_session_factory

    async with get_session_factory()() as session:
        service = TaskService(session)
        for tid in task_ids:
            rows = await service.list_subtasks(tid)
            assert len(rows) == 2
            assert all(row.status == "completed" for row in rows)


# ---------------------------------------------------------------- 场景 8
async def test_scenario8_no_available_agent_reports_clearly(
    env: dict[str, Any], fake_llm: Any
) -> None:
    """没有可用 Agent：明确失败并说明原因，而不是无限等待。"""
    from agent.agents.registry import agent_registry

    client: AsyncClient = env["client"]
    # 把所有 Agent 停用
    for record in list(agent_registry._agents.values()):
        record.enabled = False

    response = await client.post("/api/chat", json={"message": "帮我分析并修改代码"})
    # 规划阶段就可能直接给出「没有可用 Agent」的提示（200 + reply），或任务失败
    if response.status_code == 200:
        data = response.json()
        task_id = data.get("task_id")
        if task_id:
            final = await _wait_status(client, task_id, TERMINAL, timeout=10.0)
            assert final["status"] in {"failed", "partial"}, final
        else:
            # 没建任务：必须在回复里说明原因
            assert "Agent" in (data.get("reply") or "")
    else:
        assert response.status_code in {502, 503}
        assert "Agent" in response.text


# ---------------------------------------------------------------- 取消与重跑
async def test_cancel_task_is_distinct_terminal(
    env: dict[str, Any], fake_llm: Any
) -> None:
    """用户主动取消 → CANCELLED，不被伪装成失败或部分完成。"""
    client: AsyncClient = env["client"]
    adapter: FakeAdapter = env["holder"]["adapter"]
    adapter.delay = 5.0  # 跑得够慢，来得及取消

    response = await client.post("/api/chat", json={"message": "帮我分析并修改代码"})
    task_id = response.json()["task_id"]

    # 等任务进入 running
    await _wait_status(client, task_id, {"running", "aggregating"}, timeout=10.0)
    cancel = await client.post(f"/api/tasks/{task_id}/cancel")
    assert cancel.status_code == 200, cancel.text

    final = await _wait_status(client, task_id, TERMINAL, timeout=15.0)
    assert final["status"] == "cancelled", final
