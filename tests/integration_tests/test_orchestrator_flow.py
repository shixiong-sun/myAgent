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

from agent.db.models import Subtask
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


async def test_rejecting_approval_gated_subtask_cancels_task_without_agent_run(
    agents_client: tuple[AsyncClient, dict[str, FakeAdapter]],
    fake_llm: Any,
) -> None:
    """拒绝需单独审批的子任务会取消父任务，且不会启动任何 Agent。"""
    client, holder = agents_client
    fake_llm.subtask_json = {
        "subtasks": [
            {
                "id": "s1",
                "title": "写入演示文件",
                "description": "只在隔离目录创建演示文件",
                "capability": "code_edit",
                "depends_on": [],
                "requires_approval": True,
            }
        ]
    }

    response = await client.post("/api/chat", json={"message": "创建一个演示文件"})
    assert response.status_code == 200, response.text
    task_id = response.json()["task_id"]

    approved = await client.post(
        f"/api/tasks/{task_id}/approve", json={"comment": "批准任务计划"}
    )
    assert approved.status_code == 200, approved.text
    await _wait_status(client, task_id, {"awaiting_approval"})

    subtasks = (await client.get(f"/api/tasks/{task_id}/subtasks")).json()
    assert len(subtasks) == 1
    subtask_id = subtasks[0]["id"]
    assert subtasks[0]["requires_approval"] is True
    assert subtasks[0]["status"] == "blocked"
    assert subtasks[0]["approved_at"] is None

    rejected = await client.post(
        f"/api/tasks/{task_id}/subtasks/{subtask_id}/reject"
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["status"] == "cancelled"

    final = await _wait_status(client, task_id, {"cancelled"})
    assert final["status"] == "cancelled"
    after = (await client.get(f"/api/tasks/{task_id}/subtasks")).json()
    assert after[0]["status"] == "cancelled"
    assert "用户拒绝子任务审批" in after[0]["error"]
    runs = (await client.get(f"/api/tasks/{task_id}/runs")).json()
    assert runs == []
    assert holder["adapter"].calls == []

    duplicate = await client.post(
        f"/api/tasks/{task_id}/subtasks/{subtask_id}/reject"
    )
    assert duplicate.status_code == 409


async def test_concurrent_subtask_approvals_only_one_request_succeeds(
    agents_client: tuple[AsyncClient, dict[str, FakeAdapter]],
    fake_llm: Any,
) -> None:
    """并发批准同一子任务时，只有一个请求能获得审批权。"""
    client, holder = agents_client
    fake_llm.subtask_json = {
        "subtasks": [
            {
                "id": "s1",
                "title": "并发批准测试",
                "description": "验证原子审批",
                "capability": "code_edit",
                "depends_on": [],
                "requires_approval": True,
            }
        ]
    }
    response = await client.post("/api/chat", json={"message": "并发批准验证"})
    assert response.status_code == 200, response.text
    task_id = response.json()["task_id"]
    approved = await client.post(
        f"/api/tasks/{task_id}/approve", json={"comment": "批准任务计划"}
    )
    assert approved.status_code == 200, approved.text
    await _wait_status(client, task_id, {"awaiting_approval"})
    subtasks = (await client.get(f"/api/tasks/{task_id}/subtasks")).json()
    subtask_id = subtasks[0]["id"]

    responses = await asyncio.gather(
        client.post(f"/api/tasks/{task_id}/subtasks/{subtask_id}/approve"),
        client.post(f"/api/tasks/{task_id}/subtasks/{subtask_id}/approve"),
    )
    assert sorted(response.status_code for response in responses) == [200, 409]
    final = await _wait_status(client, task_id, {"succeeded"})
    assert final["status"] == "succeeded"
    runs = (await client.get(f"/api/tasks/{task_id}/runs")).json()
    assert len(runs) == 1
    assert len(holder["adapter"].calls) == 1


async def test_concurrent_subtask_rejections_only_one_request_succeeds(
    agents_client: tuple[AsyncClient, dict[str, FakeAdapter]],
    fake_llm: Any,
) -> None:
    """并发拒绝同一子任务时，只有一个请求能获得拒绝权。"""
    client, holder = agents_client
    fake_llm.subtask_json = {
        "subtasks": [
            {
                "id": "s1",
                "title": "并发拒绝测试",
                "description": "验证原子拒绝",
                "capability": "code_edit",
                "depends_on": [],
                "requires_approval": True,
            }
        ]
    }
    response = await client.post("/api/chat", json={"message": "并发拒绝验证"})
    assert response.status_code == 200, response.text
    task_id = response.json()["task_id"]
    approved = await client.post(
        f"/api/tasks/{task_id}/approve", json={"comment": "批准任务计划"}
    )
    assert approved.status_code == 200, approved.text
    await _wait_status(client, task_id, {"awaiting_approval"})
    subtasks = (await client.get(f"/api/tasks/{task_id}/subtasks")).json()
    subtask_id = subtasks[0]["id"]

    responses = await asyncio.gather(
        client.post(f"/api/tasks/{task_id}/subtasks/{subtask_id}/reject"),
        client.post(f"/api/tasks/{task_id}/subtasks/{subtask_id}/reject"),
    )
    assert sorted(response.status_code for response in responses) == [200, 409]
    final = await _wait_status(client, task_id, {"cancelled"})
    assert final["status"] == "cancelled"
    runs = (await client.get(f"/api/tasks/{task_id}/runs")).json()
    assert runs == []
    assert holder["adapter"].calls == []


async def test_concurrent_subtask_approve_and_reject_only_one_decision_wins(
    agents_client: tuple[AsyncClient, dict[str, FakeAdapter]],
    fake_llm: Any,
) -> None:
    """批准与拒绝并发到达时只能有一个决策获胜。"""
    client, holder = agents_client
    fake_llm.subtask_json = {
        "subtasks": [
            {
                "id": "s1",
                "title": "并发交叉决策测试",
                "description": "验证批准和拒绝互斥",
                "capability": "code_edit",
                "depends_on": [],
                "requires_approval": True,
            }
        ]
    }
    response = await client.post("/api/chat", json={"message": "并发交叉决策验证"})
    assert response.status_code == 200, response.text
    task_id = response.json()["task_id"]
    approved = await client.post(
        f"/api/tasks/{task_id}/approve", json={"comment": "批准任务计划"}
    )
    assert approved.status_code == 200, approved.text
    await _wait_status(client, task_id, {"awaiting_approval"})
    subtasks = (await client.get(f"/api/tasks/{task_id}/subtasks")).json()
    subtask_id = subtasks[0]["id"]

    responses = await asyncio.gather(
        client.post(f"/api/tasks/{task_id}/subtasks/{subtask_id}/approve"),
        client.post(f"/api/tasks/{task_id}/subtasks/{subtask_id}/reject"),
    )
    assert sorted(response.status_code for response in responses) == [200, 409]

    task = await _wait_status(client, task_id, {"succeeded", "cancelled"})
    subtask = (await client.get(f"/api/tasks/{task_id}/subtasks")).json()[0]
    runs = (await client.get(f"/api/tasks/{task_id}/runs")).json()
    if task["status"] == "succeeded":
        assert subtask["status"] == "completed"
        assert subtask["approved_at"] is not None
        assert len(runs) == 1
        assert len(holder["adapter"].calls) == 1
    else:
        assert subtask["status"] == "cancelled"
        assert subtask["approved_at"] is None
        assert runs == []
        assert holder["adapter"].calls == []


async def test_rejecting_one_subtask_cannot_race_with_approval_to_resume_parent(
    agents_client: tuple[AsyncClient, dict[str, FakeAdapter]],
    fake_llm: Any,
) -> None:
    """拒绝一个子任务与批准另一个并发时，父任务必须取消且不能启动 Agent。"""
    client, holder = agents_client
    fake_llm.subtask_json = {
        "subtasks": [
            {
                "id": "s1",
                "title": "并发批准项",
                "description": "与另一个审批决定并发",
                "capability": "code_edit",
                "depends_on": [],
                "requires_approval": True,
            },
            {
                "id": "s2",
                "title": "并发拒绝项",
                "description": "拒绝后必须取消整个任务",
                "capability": "code_edit",
                "depends_on": [],
                "requires_approval": True,
            },
        ]
    }
    response = await client.post(
        "/api/chat", json={"message": "验证多子任务审批与拒绝竞态"}
    )
    assert response.status_code == 200, response.text
    task_id = response.json()["task_id"]

    plan_approval = await client.post(
        f"/api/tasks/{task_id}/approve", json={"comment": "批准任务计划"}
    )
    assert plan_approval.status_code == 200, plan_approval.text
    await _wait_status(client, task_id, {"awaiting_approval"})
    subtasks = (await client.get(f"/api/tasks/{task_id}/subtasks")).json()
    assert len(subtasks) == 2
    approve_id = next(row["id"] for row in subtasks if row["title"] == "并发批准项")
    reject_id = next(row["id"] for row in subtasks if row["title"] == "并发拒绝项")

    approve_response, reject_response = await asyncio.gather(
        client.post(f"/api/tasks/{task_id}/subtasks/{approve_id}/approve"),
        client.post(f"/api/tasks/{task_id}/subtasks/{reject_id}/reject"),
    )
    assert approve_response.status_code in {200, 409}
    assert reject_response.status_code == 200

    final = await _wait_status(client, task_id, {"cancelled"})
    assert final["status"] == "cancelled"
    final_subtasks = (await client.get(f"/api/tasks/{task_id}/subtasks")).json()
    assert all(row["status"] == "cancelled" for row in final_subtasks)
    runs = (await client.get(f"/api/tasks/{task_id}/runs")).json()
    assert runs == []
    assert holder["adapter"].calls == []


@pytest.mark.parametrize("action", ["approve", "reject"])
async def test_dependency_blocked_gated_subtask_cannot_be_decided(
    agents_client: tuple[AsyncClient, dict[str, FakeAdapter]],
    fake_llm: Any,
    action: str,
) -> None:
    """依赖失败导致的 blocked 不是审批闸门，批准和拒绝都必须返回 409。"""
    client, holder = agents_client
    fake_llm.subtask_json = {
        "subtasks": [
            {
                "id": "s_gate",
                "title": "真正等待审批的步骤",
                "description": "保留父任务审批状态",
                "capability": "code_edit",
                "depends_on": [],
                "requires_approval": True,
            },
            {
                "id": "s_target",
                "title": "依赖失败的步骤",
                "description": "不得被误判为审批闸门",
                "capability": "code_edit",
                "depends_on": [],
                "requires_approval": True,
            },
        ]
    }
    response = await client.post("/api/chat", json={"message": "验证依赖阻塞审批守卫"})
    assert response.status_code == 200, response.text
    task_id = response.json()["task_id"]
    approved = await client.post(
        f"/api/tasks/{task_id}/approve", json={"comment": "批准任务计划"}
    )
    assert approved.status_code == 200, approved.text
    await _wait_status(client, task_id, {"awaiting_approval"})

    from agent.db.session import get_session_factory

    async with get_session_factory()() as session:
        rows = await TaskService(session).list_subtasks(task_id)
        target = next(row for row in rows if row.title == "依赖失败的步骤")
        session.add(
            Subtask(
                id="sub_failed_dependency",
                task_id=task_id,
                seq=3,
                title="失败的上游依赖",
                description="测试构造的终态依赖",
                capability="code_edit",
                dependencies=[],
                requires_approval=False,
                status="failed",
                error="上游执行失败",
            )
        )
        target.dependencies = ["sub_failed_dependency"]
        await session.commit()
        target_id = target.id

    result = await client.post(
        f"/api/tasks/{task_id}/subtasks/{target_id}/{action}"
    )
    assert result.status_code == 409, result.text
    assert "尚未到达审批闸门" in result.json()["detail"]

    task = await client.get(f"/api/tasks/{task_id}")
    assert task.status_code == 200
    assert task.json()["status"] == "awaiting_approval"
    after = (await client.get(f"/api/tasks/{task_id}/subtasks")).json()
    gate = next(row for row in after if row["title"] == "真正等待审批的步骤")
    target_after = next(row for row in after if row["title"] == "依赖失败的步骤")
    assert gate["status"] == "blocked"
    assert target_after["status"] == "blocked"
    assert target_after["approved_at"] is None
    assert (await client.get(f"/api/tasks/{task_id}/runs")).json() == []
    assert holder["adapter"].calls == []


async def test_approved_gate_resumes_when_sibling_gate_is_dependency_blocked(
    agents_client: tuple[AsyncClient, dict[str, FakeAdapter]],
    fake_llm: Any,
) -> None:
    """依赖失败的 gated 子任务不应阻止其他真实审批闸门完成后恢复调度。"""
    client, holder = agents_client
    fake_llm.subtask_json = {
        "subtasks": [
            {
                "id": "s_gate",
                "title": "可正常执行的审批步骤",
                "description": "批准后应继续执行",
                "capability": "code_edit",
                "depends_on": [],
                "requires_approval": True,
            },
            {
                "id": "s_target",
                "title": "依赖失败的审批步骤",
                "description": "不能成为待审批闸门",
                "capability": "code_edit",
                "depends_on": [],
                "requires_approval": True,
            },
        ]
    }
    response = await client.post("/api/chat", json={"message": "验证审批恢复不被依赖失败阻塞"})
    assert response.status_code == 200, response.text
    task_id = response.json()["task_id"]
    approved = await client.post(
        f"/api/tasks/{task_id}/approve", json={"comment": "批准任务计划"}
    )
    assert approved.status_code == 200, approved.text
    await _wait_status(client, task_id, {"awaiting_approval"})

    from agent.db.session import get_session_factory

    async with get_session_factory()() as session:
        rows = await TaskService(session).list_subtasks(task_id)
        target = next(row for row in rows if row.title == "依赖失败的审批步骤")
        gate = next(row for row in rows if row.title == "可正常执行的审批步骤")
        session.add(
            Subtask(
                id="sub_failed_dependency",
                task_id=task_id,
                seq=3,
                title="失败的上游依赖",
                description="测试构造的终态依赖",
                capability="code_edit",
                dependencies=[],
                requires_approval=False,
                status="failed",
                error="上游执行失败",
            )
        )
        target.dependencies = ["sub_failed_dependency"]
        gate_id = gate.id
        target_id = target.id
        await session.commit()

    decision = await client.post(
        f"/api/tasks/{task_id}/subtasks/{gate_id}/approve"
    )
    assert decision.status_code == 200, decision.text
    final = await _wait_status(client, task_id, TERMINAL)
    assert final["status"] in {"partial", "failed"}, final
    after = (await client.get(f"/api/tasks/{task_id}/subtasks")).json()
    target_after = next(row for row in after if row["id"] == target_id)
    assert target_after["status"] == "blocked"
    assert target_after["approved_at"] is None
    runs = (await client.get(f"/api/tasks/{task_id}/runs")).json()
    assert len(runs) == 1
    assert all(run["subtask_id"] != target_id for run in runs)
    assert len(holder["adapter"].calls) == 1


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
    """形状非法的工作目录：降级为 None，任务照常创建（停等审批）。"""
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
        approved = await client.post(f"/api/tasks/{task_id}/approve", json={"comment": "可以"})
        assert approved.status_code == 200, approved.text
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
