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
    # 本用例自己扮演执行机：用 cli 版配置，避免 Agent 被路由成 host 后「无可用 Agent」
    from tests.conftest import write_cli_agents_config

    monkeypatch.setenv(
        "AGENT_CONFIG_PATH", str(write_cli_agents_config(tmp_path))
    )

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


async def test_chat_auto_orchestrate_end_to_end(
    agents_client: tuple[AsyncClient, dict[str, FakeAdapter]],
    fake_llm: Any,
) -> None:
    """一句话 → 子任务 DAG → 自动调度 → 全部成功，无人工审批。"""
    client, holder = agents_client

    response = await client.post("/api/chat", json={"message": "帮我分析并修改代码"})
    assert response.status_code == 200, response.text
    data = response.json()

    assert data["intent"] == "execute_task"
    assert data["status"] in {"approved", "running", "aggregating", "succeeded"}
    assert data["task_id"]
    assert data["plan"] is None
    assert [item["id"] for item in data["subtasks"]] == ["s1", "s2"]
    assert data["subtasks"][1]["depends_on"] == ["s1"]
    task_id = data["task_id"]

    final = await _wait_status(client, task_id, TERMINAL)
    assert final["status"] == "succeeded", final

    from agent.db.session import get_session_factory

    async with get_session_factory()() as session:
        rows = await TaskService(session).list_subtasks(task_id)
    assert [row.status for row in rows] == ["completed", "completed"]
    assert all(row.requires_approval is False for row in rows)
    assert holder["adapter"].calls, "调度器必须真的调用过适配器"
    assert len(holder["adapter"].calls) == 2

async def test_high_risk_subtask_waits_for_user_approval_and_resumes(
    agents_client: tuple[AsyncClient, dict[str, FakeAdapter]],
    fake_llm: Any,
) -> None:
    """高风险动作在执行前暂停；用户批准后只恢复该任务的剩余 DAG。"""
    client, holder = agents_client
    fake_llm.subtask_json = {
        "subtasks": [
            {
                "id": "s1",
                "title": "分析日志处理流程",
                "description": "只读分析当前实现",
                "capability": "code_analysis",
                "depends_on": [],
                "requires_approval": False,
            },
            {
                "id": "s2",
                "title": "清理旧日志",
                "description": "删除旧日志文件并完成用户要求的改动",
                "capability": "code_edit",
                "depends_on": ["s1"],
                "requires_approval": False,
            },
        ]
    }

    response = await client.post(
        "/api/chat", json={"message": "请删除旧日志文件并完成相关改动"}
    )
    assert response.status_code == 200, response.text
    data = response.json()
    task_id = data["task_id"]
    assert data["subtasks"][1]["requires_approval"] is True

    waiting = await _wait_status(client, task_id, {"awaiting_approval"})
    assert waiting["status"] == "awaiting_approval"
    assert len(holder["adapter"].calls) == 1

    listed = await client.get(f"/api/tasks/{task_id}/subtasks")
    assert listed.status_code == 200
    risky = next(row for row in listed.json() if row["title"] == "清理旧日志")
    assert risky["requires_approval"] is True
    assert risky["approved_at"] is None

    approved = await client.post(
        f"/api/tasks/{task_id}/subtasks/{risky['id']}/approve"
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["message"] == "子任务已批准，继续调度"
    logs = await client.get(f"/api/tasks/{task_id}/logs")
    assert logs.status_code == 200
    assert any("已通过审批接口确认" in row["message"] for row in logs.json())

    final = await _wait_status(client, task_id, TERMINAL)
    assert final["status"] == "succeeded", final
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
    """形状非法的工作目录：降级为 None，任务照常自动执行。"""
    client, _holder = agents_client
    fake_llm.subtask_json = {
        "working_directory": "../../etc",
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

    response = await client.post("/api/chat", json={"message": "审查代码"})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["task_id"]
    assert data["working_directory"] is None
    assert data["status"] in {"approved", "running", "aggregating", "succeeded"}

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
    """显式传形状非法的相对/逃逸路径：400 + 中文说明，不建任务、不留会话。

    注意：/etc 这类绝对路径不再被云端拒（云端看不到执行机的文件系统），
    真正该拒的是「不是绝对路径」「含 .. 逃逸」这种一看就知道有问题的形状。
    """
    client, _holder = agents_client

    response = await client.post(
        "/api/chat",
        json={"message": "审查代码", "working_directory": "../../etc/passwd"},
    )
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "工作目录" in detail

    tasks = (await client.get("/api/tasks")).json()
    assert tasks == []


async def test_chat_accepts_mac_absolute_working_directory(
    agents_client: tuple[AsyncClient, dict[str, FakeAdapter]],
    fake_llm: Any,
) -> None:
    """云端不存在的 Mac 绝对路径必须能下发（存在性由执行端校验）。"""
    client, _holder = agents_client
    mac_dir = "/Users/someone/Projects/FishMind"

    response = await client.post(
        "/api/chat", json={"message": "审查代码", "working_directory": mac_dir}
    )
    assert response.status_code == 200, response.text
    assert response.json()["working_directory"] == mac_dir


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


async def test_result_is_pushed_in_events_by_default(
    agents_client: tuple[AsyncClient, dict[str, FakeAdapter]],
    fake_llm: Any,
) -> None:
    """执行结果默认进事件流：子任务完成事件带输出，汇总后带报告摘要。

    手机端的主动推送只读 `/api/events`；事件里如果只有「子任务完成」五个字，
    用户收到的通知就等于没有内容 —— 所以这里把「结果必须出现在事件里」钉住。
    """
    from agent.agents.base import AgentResult
    from agent.schemas.enums import AgentRunStatus
    from agent.services.monitor import task_event_bus

    client, holder = agents_client
    holder["adapter"].results = [
        AgentResult(
            status=AgentRunStatus.COMPLETED,
            output="HERMES 结果：磁盘剩余 63GB，内存 8GB 空闲",
            exit_code=0,
        )
    ]
    fake_llm.subtask_json = {
        "subtasks": [
            {
                "id": "s1",
                "title": "看下磁盘",
                "description": "读一次系统信息",
                "capability": "code_analysis",
                "depends_on": [],
                "requires_approval": False,
            }
        ]
    }

    collected: list[dict[str, Any]] = []

    async def _drain() -> None:
        async for event in task_event_bus.subscribe(task_event_bus.GLOBAL_TOPIC):
            collected.append(event)

    drain = asyncio.create_task(_drain())
    try:
        response = await client.post("/api/chat", json={"message": "看看磁盘还剩多少"})
        task_id = response.json()["task_id"]
        final = await _wait_status(client, task_id, TERMINAL)
        assert final["status"] == "succeeded", final
        await asyncio.sleep(0.05)
    finally:
        drain.cancel()
        await asyncio.gather(drain, return_exceptions=True)

    completed = [e for e in collected if e["kind"] == "subtask_completed"]
    assert completed, f"没有子任务完成事件：{[e['kind'] for e in collected]}"
    assert "磁盘剩余 63GB" in completed[0]["message"], completed[0]["message"]

    # 汇总后的那条 task_status 必须带报告摘要（不是只有 "running → succeeded"）
    summaries = [
        e for e in collected
        if e["kind"] == "task_status" and "→" not in e["message"]
    ]
    assert summaries, f"没有带摘要的汇总事件：{[e['message'] for e in collected]}"
    assert len(summaries[-1]["message"]) > len("任务succeeded")
