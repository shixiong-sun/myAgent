"""阶段 2+3 Runtime API 集成测试：会话 / 工作区 / 设备接口。

用共享的 client fixture（独立 SQLite + 真实应用实例），验证路由注册、令牌鉴权、
状态流转与真实 git worktree 流程。不 mock HTTP，也不 mock git。
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient

pytestmark = pytest.mark.anyio


def _git(cwd: Path, *args: str) -> str:
    """同步 git（测试 fixture 用）。"""
    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True
    ).stdout.strip()


async def test_session_api_lifecycle(client: AsyncClient) -> None:
    """会话 API：创建 → 追加上下文 → 暂停 → 恢复 → 历史。"""
    created = await client.post(
        "/api/sessions",
        json={"id": "s_api_1", "agent_id": "claude_code", "task_id": "t_api"},
    )
    assert created.status_code == 200, created.text
    assert created.json()["status"] == "active"

    patched = await client.post(
        "/api/sessions/s_api_1/context", json={"patch": {"repo": "/tmp/x"}}
    )
    assert patched.status_code == 200
    assert patched.json()["context"]["repo"] == "/tmp/x"

    assert (await client.post("/api/sessions/s_api_1/pause")).json()["status"] == "paused"
    assert (await client.post("/api/sessions/s_api_1/resume")).json()["status"] == "active"

    history = await client.get("/api/sessions/s_api_1/history")
    assert history.status_code == 200
    assert [item["kind"] for item in history.json()] == [
        "created",
        "context_added",
        "paused",
        "resumed",
    ]

    listed = await client.get("/api/sessions", params={"task_id": "t_api"})
    assert [item["id"] for item in listed.json()] == ["s_api_1"]


async def test_workspace_api_worktree(client: AsyncClient, tmp_path: Any) -> None:
    """工作区 API：登记项目 → 创建真实 worktree → 追踪 → 回收。"""
    repo = tmp_path / "api_repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@local")
    _git(repo, "config", "user.name", "T")
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "init")

    project = await client.post(
        "/api/workspaces", json={"id": "ws_api_1", "path": str(repo)}
    )
    assert project.status_code == 200
    assert project.json()["kind"] == "project"

    wt_path = tmp_path / "api_wt"
    created = await client.post(
        "/api/workspaces/worktree",
        json={
            "id": "ws_api_2",
            "repo_root": str(repo),
            "branch": "agent/api-test",
            "path": str(wt_path),
        },
    )
    assert created.status_code == 200, created.text
    assert created.json()["branch"] == "agent/api-test"
    assert wt_path.is_dir()

    (wt_path / "b.txt").write_text("b\n", encoding="utf-8")
    tracked = await client.post("/api/workspaces/ws_api_2/track")
    assert tracked.status_code == 200
    assert "b.txt" in tracked.json()["artifacts"]

    released = await client.post("/api/workspaces/ws_api_2/release")
    assert released.json()["status"] == "released"
    assert not wt_path.exists()


async def test_device_view_and_tasks_api(client: AsyncClient) -> None:
    """阶段 3：设备详情 + 任务追踪 API。"""
    from agent.db.models import Agent, AgentRun
    from agent.db.session import get_session_factory
    from agent.services.task_service import TaskService

    async with get_session_factory()() as session:
        await TaskService(session).upsert_device(
            "mac_api", "API Mac", "api.local", "macOS", [],
            agent_ids=["claude_code"],
            system_info={"cpu": "arm64"},
            permission_ceiling={"writes": True, "bash": False},
        )
        session.add(Agent(id="claude_code", name="Claude", config={"device_id": "mac_api"}))
        await session.flush()
        session.add(
            AgentRun(
                id="r_api_1", task_id="t1", subtask_id="s1",
                agent_id="claude_code", attempt=1, status="completed",
            )
        )
        await session.commit()

    detail = await client.get("/api/devices/mac_api")
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["system_info"] == {"cpu": "arm64"}
    assert body["agent_ids"] == ["claude_code"]
    assert body["permission_ceiling"] == {"writes": True, "bash": False}

    tasks = await client.get("/api/devices/mac_api/tasks")
    assert tasks.status_code == 200
    assert [run["run_id"] for run in tasks.json()] == ["r_api_1"]

    missing = await client.get("/api/devices/no_such_device")
    assert missing.status_code == 404


async def test_memory_api_source_confidence_forget(client: AsyncClient) -> None:
    """阶段 4：记忆来源/置信度/确认/遗忘 API。"""
    created = await client.post(
        "/api/memories",
        json={
            "key": "repo_path", "value": "~/myAgent", "scope": "project:myagent",
            "source": "conversation", "confidence": 0.7,
        },
    )
    assert created.status_code == 200, created.text

    details = await client.get("/api/memories/detail", params={"scope": "project:myagent"})
    assert details.status_code == 200
    assert details.json()[0]["source"] == "conversation"
    assert details.json()[0]["confidence"] == 0.7

    confirmed = await client.post(
        "/api/memories/confirm", params={"key": "repo_path", "scope": "project:myagent"}
    )
    assert confirmed.json()["confidence"] == 1.0

    scopes = await client.get("/api/memories/scopes")
    assert "project:myagent" in scopes.json()

    # 敏感信息被拒
    rejected = await client.post(
        "/api/memories", json={"key": "api_key", "value": "sk-secret"}
    )
    assert rejected.status_code == 422

    # 过期间隙：detail 默认只看未过期，include_expired 可看全部
    all_details = await client.get("/api/memories/detail", params={"scope": "project:myagent", "include_expired": True})
    assert len(all_details.json()) >= 1

    cleaned = await client.post("/api/memories/forget-expired")
    assert cleaned.status_code == 200
    assert "deleted" in cleaned.json()


async def test_automation_api_and_webhook(client: AsyncClient) -> None:
    """阶段 5：规则 CRUD + 入站 webhook 验签 + 失败重规划 API。"""
    import hashlib
    import hmac

    created = await client.post(
        "/api/automations",
        json={
            "name": "github_push", "trigger_type": "webhook", "action": "notify",
            "action_prompt": "收到 {{event}}", "webhook_secret": "s3cr3t",
            "event_filter": "push", "enabled": True,
        },
    )
    assert created.status_code == 200, created.text
    rule_id = created.json()["id"]

    listed = await client.get("/api/automations", params={"enabled_only": True})
    assert any(row["id"] == rule_id for row in listed.json())

    body = b'{"ref": "refs/heads/main"}'
    sig = "sha256=" + hmac.new(b"s3cr3t", body, hashlib.sha256).hexdigest()
    # 错误签名 → 401
    rejected = await client.post(
        "/api/webhooks/github_push", content=body,
        headers={"X-GitHub-Event": "push", "X-Hub-Signature-256": "sha256=bad",
                 "Content-Type": "application/json"},
    )
    assert rejected.status_code == 401
    # 正确签名 → 接受
    accepted = await client.post(
        "/api/webhooks/github_push", content=body,
        headers={"X-GitHub-Event": "push", "X-Hub-Signature-256": sig,
                 "X-GitHub-Delivery": "d1", "Content-Type": "application/json"},
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["accepted"] is True

    runs = await client.get("/api/automations/runs/recent")
    assert any(run["automation_id"] == rule_id for run in runs.json())

    # 禁用 → 删除
    assert (await client.post(f"/api/automations/{rule_id}/disable")).json()["enabled"] is False
    assert (await client.delete(f"/api/automations/{rule_id}")).json()["deleted"] is True


async def test_replan_api(client: AsyncClient) -> None:
    """失败重规划建议 API：只建议不执行。"""
    from agent.db.models import Task
    from agent.db.session import get_session_factory

    async with get_session_factory()() as session:
        session.add(
            Task(id="t_replan", user_input="失败任务", conversation_id="c",
                 user_id="u", status="failed")
        )
        await session.commit()

    report = await client.get("/api/automations/replan/t_replan")
    assert report.status_code == 200
    assert report.json()["auto_execute"] is False
    assert "suggestions" in report.json()


async def test_tools_api_lists_builtins(client: AsyncClient) -> None:
    """工具清单接口返回内置工具与参数说明。"""
    response = await client.get("/api/tools")

    assert response.status_code == 200
    names = {item["name"] for item in response.json()}
    assert {"file_read", "file_write", "shell_command", "http_request"} <= names


async def test_tools_api_invoke_enforces_write_permission(
    client: AsyncClient, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """请求体不能提权；只有服务端配置打开写权限后才允许写盘。"""
    target = tmp_path / "api_tool.txt"

    denied = await client.post(
        "/api/tools/invoke",
        json={"name": "file_write", "params": {"path": str(target), "content": "x"}},
    )
    assert denied.status_code == 200
    assert denied.json()["ok"] is False

    spoofed = await client.post(
        "/api/tools/invoke",
        json={
            "name": "file_write",
            "params": {"path": str(target), "content": "x"},
            "allow_writes": True,
        },
    )
    assert spoofed.json()["ok"] is False
    assert not target.exists()

    monkeypatch.setenv("TOOL_ALLOW_WRITES", "true")
    monkeypatch.setenv("TOOL_ALLOWED_ROOTS", str(tmp_path))
    from agent.config.settings import get_settings

    get_settings.cache_clear()
    allowed = await client.post(
        "/api/tools/invoke",
        json={
            "name": "file_write",
            "params": {"path": str(target), "content": "来自工具中心\n"},
            "allow_writes": False,
        },
    )
    assert allowed.json()["ok"] is True

    read = await client.post(
        "/api/tools/invoke", json={"name": "file_read", "params": {"path": str(target)}}
    )
    assert read.json()["output"] == "来自工具中心\n"
    get_settings.cache_clear()


async def test_tools_api_logs_are_recorded(client: AsyncClient) -> None:
    """调用日志接口能看到刚才的调用（统一审计）。"""
    await client.post("/api/tools/invoke", json={"name": "no_such_tool"})

    response = await client.get("/api/tools/logs?limit=10")

    assert response.status_code == 200
    entries = response.json()
    assert entries
    assert entries[0]["tool"] == "no_such_tool"
    assert entries[0]["ok"] is False


async def test_overview_api_shape(client: AsyncClient, tmp_path: Any) -> None:
    """概览接口：一次返回任务/审批/Agent/设备/自动化/记忆/工具/事件。"""
    from agent.db.models import Task
    from agent.db.session import get_session_factory

    async with get_session_factory()() as session:
        session.add(
            Task(id="t_over", title="概览任务", user_input="看概览", conversation_id="c",
                 user_id="u", status="awaiting_approval")
        )
        await session.commit()

    response = await client.get("/api/overview")

    assert response.status_code == 200
    data = response.json()
    for key in ("runtime", "tasks", "approvals", "agents", "devices",
                "automations", "memories", "tools", "events"):
        assert key in data
    assert [item["task_id"] for item in data["approvals"]] == ["t_over"]
    assert data["tasks"]["by_status"]["awaiting_approval"] == 1


async def test_admin_page_served(client: AsyncClient) -> None:
    """Web 控制中心页面可访问，且不需要令牌（页面壳本身无数据）。"""
    response = await client.get("/admin")

    assert response.status_code == 200
    assert "myAgent 控制中心" in response.text
    assert "/api/overview" in response.text


async def test_overview_requires_token(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """概览是数据接口，必须带令牌。"""
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'noauth_over.db'}")
    monkeypatch.setenv("API_TOKEN", "secret")
    from agent.config.settings import get_settings

    get_settings.cache_clear()
    from agent.db import session as db

    await db.close_db()
    db._engine = None
    db._session_factory = None
    await db.init_db()

    from httpx import ASGITransport, AsyncClient

    from agent.api.main import create_app

    async with AsyncClient(
        transport=ASGITransport(app=create_app()), base_url="http://test"
    ) as no_token:
        response = await no_token.get("/api/overview")
    assert response.status_code in (401, 403)

    await db.close_db()
    db._engine = None
    db._session_factory = None
    get_settings.cache_clear()


async def test_maintenance_scan_and_propose(
    client: AsyncClient, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """自维护：只读扫描 -> 提案 -> 列表 -> 详情 -> 批准（默认不建分支）-> 驳回。"""
    repo = tmp_path / "maint_repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "pyproject.toml").write_text("", encoding="utf-8")
    (repo / "app.py").write_text("# FIXME: 待办\nprint(1)\n", encoding="utf-8")
    monkeypatch.setenv("MAINTENANCE_REPO_PATH", str(repo))
    from agent.config.settings import get_settings

    get_settings.cache_clear()

    scan = await client.get("/api/maintenance/scan")
    assert scan.status_code == 200
    assert scan.json()["scan"]["files"]["python"] == 1
    assert scan.json()["scan"]["todo_count"] == 1

    proposed = await client.post("/api/maintenance/plans", json={"run_gates": False})
    assert proposed.status_code == 200
    body = proposed.json()
    assert body["status"] == "proposed"
    assert "自我维护报告" in body["report"]
    plan_id = body["id"]

    listed = await client.get("/api/maintenance/plans")
    assert [item["id"] for item in listed.json()] == [plan_id]

    detail = await client.get(f"/api/maintenance/plans/{plan_id}")
    assert detail.status_code == 200
    assert detail.json()["findings"]["scan"]["files"]["python"] == 1

    approved = await client.post(
        f"/api/maintenance/plans/{plan_id}/approve", json={"comment": "可以试试"}
    )
    assert approved.status_code == 200
    # 默认开关关闭：只标记，不碰 git
    assert approved.json()["branch_result"]["blocked"] is True

    again = await client.post(
        f"/api/maintenance/plans/{plan_id}/approve", json={"comment": "重复"}
    )
    assert again.status_code == 409

    rejected = await client.post(
        f"/api/maintenance/plans/{plan_id}/reject", json={"comment": "已批准过"}
    )
    # 已批准的提案不能再被驳回（终态不被静默改写）
    assert rejected.status_code == 409


async def test_runtime_api_requires_token(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """未带令牌访问会话接口被拒。"""
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'noauth.db'}")
    monkeypatch.setenv("API_TOKEN", "secret")
    from agent.config.settings import get_settings

    get_settings.cache_clear()
    from httpx import ASGITransport, AsyncClient

    from agent.api.main import create_app

    async with AsyncClient(
        transport=ASGITransport(app=create_app()), base_url="http://test"
    ) as no_token:
        response = await no_token.get("/api/sessions")
    assert response.status_code in (401, 403)
    get_settings.cache_clear()
