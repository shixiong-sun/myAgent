"""agents 模式端到端：chat → 计划审批 → 子任务级审批 → 调度 → 汇总。

只用假模型（FakeLLM 产出 JSON 子任务计划）+ 假适配器，不联网、不起真实 Agent。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from agent.services.task_service import TaskService
from tests.fakes.fake_adapter import FakeAdapter

pytestmark = pytest.mark.anyio

TERMINAL = {"succeeded", "partial", "failed", "rejected", "cancelled"}


@pytest.fixture
async def agents_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[AsyncClient, dict[str, FakeAdapter]]]:
    """独立 SQLite + agents 模式应用 + 已播种 Agent 注册表 + 假适配器。"""
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'agents_e2e.db'}")
    monkeypatch.setenv("API_TOKEN", "test_token")
    monkeypatch.setenv("ALLOWED_ROOTS", str(tmp_path))
    monkeypatch.setenv("NOTIFY_CHANNEL", "log")
    monkeypatch.setenv("ORCHESTRATOR_MODE", "agents")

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

    holder: dict[str, FakeAdapter] = {"adapter": FakeAdapter(delay=0.02)}
    monkeypatch.setattr(
        "agent.services.dispatcher.build_adapter",
        lambda record: holder["adapter"],
    )

    from agent.api.main import create_app

    app = create_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(
        transport=transport,
        base_url="http://test",
        headers={"X-API-Token": "test_token"},
        timeout=30.0,
    ) as client:
        yield client, holder

    from agent.services.dispatcher import _active_runs

    _active_runs.clear()
    agent_registry._agents.clear()
    await db.close_db()
    db._engine = None
    db._session_factory = None
    get_settings.cache_clear()


async def _wait_status(
    client: AsyncClient, task_id: str, statuses: set[str], timeout: float = 10.0
) -> dict[str, Any]:
    """轮询任务直到达到指定状态。"""
    deadline = asyncio.get_running_loop().time() + timeout
    last: dict[str, Any] = {}
    while asyncio.get_running_loop().time() < deadline:
        response = await client.get(f"/api/tasks/{task_id}")
        assert response.status_code == 200
        last = response.json()
        if last.get("status") in statuses:
            return last
        await asyncio.sleep(0.02)
    raise AssertionError(f"任务 {task_id} 未达到 {statuses}，最后状态：{last.get('status')}")


async def test_chat_approve_orchestrate_end_to_end(
    agents_client: tuple[AsyncClient, dict[str, FakeAdapter]],
    fake_llm: Any,
) -> None:
    """一句话 → 子任务 DAG → 计划审批 → 子任务审批 → 全部成功。"""
    client, holder = agents_client

    response = await client.post("/api/chat", json={"message": "帮我分析并修改代码"})
    assert response.status_code == 200, response.text
    data = response.json()

    assert data["intent"] == "execute_task"
    assert data["status"] == "awaiting_approval"
    assert data["task_id"]
    # agents 模式返回子任务摘要，而不是 ExecutionPlan
    assert data["plan"] is None
    assert [item["id"] for item in data["subtasks"]] == ["s1", "s2"]
    assert data["subtasks"][1]["depends_on"] == ["s1"]
    task_id = data["task_id"]

    approved = await client.post(f"/api/tasks/{task_id}/approve", json={"comment": "可以"})
    assert approved.status_code == 200, approved.text

    # s2 需要单独审批：调度器跑完 s1 后会把任务暂停在 awaiting_approval
    paused = await _wait_status(client, task_id, {"awaiting_approval"})
    assert paused["status"] == "awaiting_approval"

    from agent.db.session import get_session_factory

    async with get_session_factory()() as session:
        subtasks = await TaskService(session).list_subtasks(task_id)
    waiting = [row for row in subtasks if row.requires_approval and row.approved_at is None]
    assert len(waiting) == 1
    subtask_id = waiting[0].id

    subtask_approved = await client.post(
        f"/api/tasks/{task_id}/subtasks/{subtask_id}/approve"
    )
    assert subtask_approved.status_code == 200, subtask_approved.text

    final = await _wait_status(client, task_id, TERMINAL)
    assert final["status"] == "succeeded", final

    async with get_session_factory()() as session:
        rows = await TaskService(session).list_subtasks(task_id)
    assert [row.status for row in rows] == ["completed", "completed"]
    assert holder["adapter"].calls, "调度器必须真的调用过适配器"
    assert len(holder["adapter"].calls) == 2


async def test_chat_persists_planned_working_directory(
    agents_client: tuple[AsyncClient, dict[str, FakeAdapter]],
    fake_llm: Any,
    tmp_path: Path,
) -> None:
    """规划器识别出的工作目录：chat 响应与任务详情里都能看到，且已落库。"""
    client, _holder = agents_client
    workdir = tmp_path / "repo"
    workdir.mkdir()
    fake_llm.subtask_json = {
        "working_directory": str(workdir),
        "subtasks": [
            {
                "id": "s1",
                "title": "审查代码",
                "description": "阅读并审查 demo.py",
                "capability": "code_analysis",
                "depends_on": [],
                "requires_approval": False,
            }
        ],
    }

    response = await client.post(
        "/api/chat", json={"message": f"审查 {workdir}/demo.py"}
    )
    assert response.status_code == 200, response.text
    data = response.json()
    expected = str(workdir.resolve())
    assert data["working_directory"] == expected

    detail = await client.get(f"/api/tasks/{data['task_id']}")
    assert detail.status_code == 200
    assert detail.json()["working_directory"] == expected


async def test_chat_degrades_unsafe_working_directory(
    agents_client: tuple[AsyncClient, dict[str, FakeAdapter]],
    fake_llm: Any,
) -> None:
    """越界工作目录：降级为 None，任务照常创建（停等审批）。"""
    client, _holder = agents_client
    fake_llm.subtask_json = {
        "working_directory": "/etc",
        "subtasks": [
            {
                "id": "s1",
                "title": "审查代码",
                "description": "阅读并审查目标文件",
                "capability": "code_analysis",
                "depends_on": [],
                "requires_approval": False,
            }
        ],
    }

    response = await client.post("/api/chat", json={"message": "审查 /etc/hosts"})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["task_id"]
    assert data["working_directory"] is None
    assert data["status"] == "awaiting_approval"

    detail = await client.get(f"/api/tasks/{data['task_id']}")
    assert detail.status_code == 200
    assert detail.json()["working_directory"] is None


async def test_chat_explicit_working_directory_overrides_planner(
    agents_client: tuple[AsyncClient, dict[str, FakeAdapter]],
    fake_llm: Any,
    tmp_path: Path,
) -> None:
    """请求体显式传 working_directory：落库，并且优先于规划器的结果。"""
    client, _holder = agents_client
    explicit = tmp_path / "explicit"
    explicit.mkdir()
    planned = tmp_path / "planned"
    planned.mkdir()
    fake_llm.subtask_json = {
        "working_directory": str(planned),
        "subtasks": [
            {
                "id": "s1",
                "title": "审查代码",
                "description": "阅读并审查目标文件",
                "capability": "code_analysis",
                "depends_on": [],
                "requires_approval": False,
            }
        ],
    }

    response = await client.post(
        "/api/chat",
        json={"message": "审查代码", "working_directory": str(explicit)},
    )
    assert response.status_code == 200, response.text
    data = response.json()
    expected = str(explicit.resolve())
    assert data["working_directory"] == expected

    detail = await client.get(f"/api/tasks/{data['task_id']}")
    assert detail.status_code == 200
    assert detail.json()["working_directory"] == expected


async def test_chat_rejects_unsafe_explicit_working_directory(
    agents_client: tuple[AsyncClient, dict[str, FakeAdapter]],
    fake_llm: Any,
) -> None:
    """显式传越界工作目录：400 + 中文说明，不建任务、不留会话。"""
    client, _holder = agents_client

    response = await client.post(
        "/api/chat",
        json={"message": "审查代码", "working_directory": "/etc"},
    )
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "工作目录" in detail
    assert "越界" in detail

    tasks = (await client.get("/api/tasks")).json()
    assert tasks == []


async def test_chat_agents_mode_without_agents_gives_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_llm: Any
) -> None:
    """agents 模式但没有可用 Agent：直接给出提示，不建一个注定失败的任务。"""
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'no_agents.db'}")
    monkeypatch.setenv("API_TOKEN", "test_token")
    monkeypatch.setenv("ORCHESTRATOR_MODE", "agents")

    from agent.config.settings import get_settings

    get_settings.cache_clear()

    from agent.db import session as db

    await db.close_db()
    db._engine = None
    db._session_factory = None
    await db.init_db()

    from agent.agents.registry import agent_registry

    agent_registry._agents.clear()

    from agent.api.main import create_app

    app = create_app()
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"X-API-Token": "test_token"},
    ) as client:
        response = await client.post("/api/chat", json={"message": "帮我改代码"})
        data = response.json()
        assert data["task_id"] is None
        assert "Agent" in data["reply"]
        tasks = (await client.get("/api/tasks")).json()
        assert tasks == []

    await db.close_db()
    db._engine = None
    db._session_factory = None
    get_settings.cache_clear()
