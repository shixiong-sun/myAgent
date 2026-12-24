"""P6 集成测试：Agents 模式独立结果验证层（真实本地 FastAPI + FakeAdapter）。

不调用真实 LLM / 付费 Agent；走完整 /api/chat → 子任务规划 → 调度 → 收口 → 汇总链路。
覆盖任务书要求的 6 个场景：
1) exit 0 但无有效产出 → 子任务 failed、下游 blocked、任务不得 succeeded；
2) exit 0 且磁盘产出有效 → 验证通过、正常完成；
3) exit 0 且 Git 状态有效 → 验证通过、正常完成；
4) exit_code 非 0 → 验证失败、不能 completed；
5) 重复调度/重复收口幂等、不产生重复事件；
6) AgentRun 执行成功但结果验证失败 → 两者状态不混淆。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from agent.agents.base import AgentResult
from agent.schemas.enums import AgentRunStatus
from agent.services.task_service import TaskService
from tests.fakes.fake_adapter import FakeAdapter

pytestmark = pytest.mark.anyio

TERMINAL = {"succeeded", "partial", "failed", "rejected", "cancelled"}
DISK_OK = (
    "Filesystem      Size   Used  Avail Capacity  Mounted on\n"
    "/dev/disk3s1s1  234Gi  120Gi  54Gi    69%   /\n"
)
GIT_OK = "On branch main\nworking tree clean\n"


@pytest.fixture
async def agents_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[tuple[AsyncClient, dict[str, FakeAdapter]]]:
    """独立 SQLite + agents 模式应用 + 已播种 Agent 注册表 + 假适配器。"""
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'p6_verify.db'}")
    monkeypatch.setenv("API_TOKEN", "test_token")
    monkeypatch.setenv("ALLOWED_ROOTS", str(tmp_path))
    monkeypatch.setenv("NOTIFY_CHANNEL", "log")
    monkeypatch.setenv("ORCHESTRATOR_MODE", "agents")
    from tests.conftest import write_cli_agents_config

    config_path = write_cli_agents_config(tmp_path)
    # 集成场景需要 disk_usage / system_info / git_status 能力；
    # 给本机 cli Agent 补上这些能力（仍由 monkeypatch 的 FakeAdapter 执行）。
    config_data = yaml.safe_load(config_path.read_text())
    for agent_cfg in config_data.get("agents", []):
        if agent_cfg.get("id") == "claude_code":
            caps = list(agent_cfg.get("capabilities") or [])
            for cap in ("disk_usage", "system_info", "git_status", "file_read"):
                if cap not in caps:
                    caps.append(cap)
            agent_cfg["capabilities"] = caps
    config_path.write_text(yaml.safe_dump(config_data, allow_unicode=True))
    monkeypatch.setenv("AGENT_CONFIG_PATH", str(config_path))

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


_CAPABILITY_HINTS: dict[str, str] = {
    "disk_usage": "查看磁盘剩余空间与容量使用率",
    "system_info": "查看系统信息、系统版本、CPU 与内存占用",
    "git_status": "查看 git status 仓库状态与工作区状态",
    "file_read": "读取文件内容",
}


def _subtask_plan(
    capability: str, depends_on: list[str] | None = None
) -> dict[str, Any]:
    """构造 FakeLLM 的子任务规划 JSON。"""
    hint = _CAPABILITY_HINTS.get(capability, f"执行 {capability} 任务")
    return {
        "subtasks": [
            {
                "id": "s1",
                "title": hint,
                "description": hint,
                "capability": capability,
                "depends_on": [],
                "requires_approval": False,
            }
        ]
        + (
            [
                {
                    "id": "s2",
                    "title": "分析代码实现",
                    "description": "根据上游结果分析代码实现并给出结论",
                    "capability": "code_analysis",
                    "depends_on": depends_on or ["s1"],
                    "requires_approval": False,
                }
            ]
            if depends_on
            else []
        )
    }


def _force_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """禁用模型报告，强制走代码兜底以断言「结果验证」固定段落。"""

    def _no_real_llm(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("测试强制代码兜底报告")

    monkeypatch.setattr("agent.workflow.aggregator.build_llm", _no_real_llm)


async def _rows(task_id: str) -> tuple[list[Any], list[Any]]:
    from agent.db.models import AgentRun
    from agent.db.session import get_session_factory

    async with get_session_factory()() as session:
        subtasks = await TaskService(session).list_subtasks(task_id)
        runs = list(
            (
                await session.scalars(
                    select(AgentRun).where(AgentRun.task_id == task_id)
                )
            ).all()
        )
    return subtasks, runs


async def test_invalid_output_exit0_fails_and_blocks_downstream(
    agents_client: tuple[AsyncClient, dict[str, FakeAdapter]],
    fake_llm: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """场景一：exit_code=0 但没有有效 system_info 产出 → failed + blocked。"""
    client, holder = agents_client
    fake_llm.subtask_json = _subtask_plan("system_info", depends_on=["s1"])
    holder["adapter"] = FakeAdapter(
        results=[
            AgentResult(
                status=AgentRunStatus.COMPLETED,
                output="OK",
                exit_code=0,
            )
        ],
        delay=0.01,
    )
    _force_fallback(monkeypatch)

    response = await client.post("/api/chat", json={"message": "检查系统状态"})
    assert response.status_code == 200, response.text
    task_id = response.json()["task_id"]

    final = await _wait_status(client, task_id, TERMINAL)
    assert final["status"] == "failed", final
    assert final["status"] != "succeeded"

    subtasks, runs = await _rows(task_id)
    assert [row.status for row in subtasks] == ["failed", "blocked"]
    assert subtasks[0].error is not None
    assert "结果验证失败（检查项 capability.system.info）" in subtasks[0].error
    assert len(holder["adapter"].calls) == 1, "下游不得被执行"
    assert runs[0].status == AgentRunStatus.COMPLETED.value
    assert runs[0].exit_code == 0

    report = await client.get(f"/api/tasks/{task_id}/report")
    assert report.status_code == 200, report.text
    data = report.json()
    assert "## 结果验证" in data["markdown"]
    assert "被阻止交付" in data["markdown"]
    assert "Agent 执行成功" in data["markdown"]
    assert "capability.system.info" in data["markdown"]
    timeline = data["structured"]["timeline"]
    assert timeline[0]["id"] == subtasks[0].id
    assert timeline[0]["verification"]["passed"] is False
    assert timeline[0]["verification"]["check_name"] == "capability.system.info"
    assert timeline[1]["status"] == "blocked"
    assert timeline[1]["verification"]["passed"] is False
    assert data["structured"]["verification"]["passed"] is False


async def test_valid_disk_output_passes(
    agents_client: tuple[AsyncClient, dict[str, FakeAdapter]],
    fake_llm: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """场景二：exit 0 + 有效磁盘信息 → 验证通过，正常 succeeded。"""
    client, holder = agents_client
    fake_llm.subtask_json = _subtask_plan("disk_usage")
    holder["adapter"] = FakeAdapter(
        results=[
            AgentResult(
                status=AgentRunStatus.COMPLETED,
                output=DISK_OK,
                exit_code=0,
            )
        ],
        delay=0.01,
    )
    _force_fallback(monkeypatch)

    response = await client.post("/api/chat", json={"message": "查看磁盘使用率"})
    task_id = response.json()["task_id"]
    final = await _wait_status(client, task_id, TERMINAL)
    assert final["status"] == "succeeded", final

    subtasks, runs = await _rows(task_id)
    assert [row.status for row in subtasks] == ["completed"]
    assert runs[0].status == AgentRunStatus.COMPLETED.value
    assert runs[0].exit_code == 0

    report = await client.get(f"/api/tasks/{task_id}/report")
    data = report.json()
    timeline = data["structured"]["timeline"]
    assert timeline[0]["verification"] == {
        "passed": True,
        "reason": "通过",
        "check_name": "capability.disk.usage",
    }
    for section in (
        "## 总体结论",
        "## 执行时间线",
        "## 各 Agent 结果要点",
        "## 改动文件",
        "## 结果验证",
        "## 未解决与失败项",
        "## 建议下一步",
    ):
        assert section in data["markdown"]


async def test_valid_git_output_passes(
    agents_client: tuple[AsyncClient, dict[str, FakeAdapter]],
    fake_llm: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """场景三：exit 0 + 有效 Git 状态 → 验证通过，正常 succeeded。"""
    client, holder = agents_client
    fake_llm.subtask_json = _subtask_plan("git_status")
    holder["adapter"] = FakeAdapter(
        results=[
            AgentResult(
                status=AgentRunStatus.COMPLETED,
                output=GIT_OK,
                exit_code=0,
            )
        ],
        delay=0.01,
    )
    _force_fallback(monkeypatch)

    response = await client.post("/api/chat", json={"message": "查看 git 状态"})
    task_id = response.json()["task_id"]
    final = await _wait_status(client, task_id, TERMINAL)
    assert final["status"] == "succeeded", final

    subtasks, runs = await _rows(task_id)
    assert [row.status for row in subtasks] == ["completed"]
    assert runs[0].status == AgentRunStatus.COMPLETED.value
    report = await client.get(f"/api/tasks/{task_id}/report")
    assert report.json()["structured"]["timeline"][0]["verification"] == {
        "passed": True,
        "reason": "通过",
        "check_name": "capability.git.status",
    }


async def test_nonzero_exit_code_never_completed(
    agents_client: tuple[AsyncClient, dict[str, FakeAdapter]],
    fake_llm: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """场景四：exit_code 非 0 → 验证失败，不能标记 completed。"""
    client, holder = agents_client
    fake_llm.subtask_json = _subtask_plan("disk_usage")
    holder["adapter"] = FakeAdapter(
        results=[
            AgentResult(
                status=AgentRunStatus.COMPLETED,
                output=DISK_OK,
                exit_code=2,
            )
        ],
        delay=0.01,
    )
    _force_fallback(monkeypatch)

    response = await client.post("/api/chat", json={"message": "查看磁盘使用率"})
    task_id = response.json()["task_id"]
    final = await _wait_status(client, task_id, TERMINAL)
    assert final["status"] == "failed", final

    subtasks, runs = await _rows(task_id)
    assert [row.status for row in subtasks] == ["failed"]
    assert subtasks[0].error is not None
    assert "交付验收失败" in subtasks[0].error or "结果验证失败" in subtasks[0].error
    assert "非 0" in subtasks[0].error or "退出码 2" in subtasks[0].error
    # run 保留真实进程结果（AgentRunStatus.COMPLETED + exit_code=2）
    assert runs[0].status == AgentRunStatus.COMPLETED.value
    assert runs[0].exit_code == 2
    report = await client.get(f"/api/tasks/{task_id}/report")
    data = report.json()
    assert data["structured"]["verification"]["passed"] is False
    assert data["structured"]["timeline"][0]["verification"]["passed"] is False


async def test_duplicate_dispatch_idempotent_no_duplicate_events(
    agents_client: tuple[AsyncClient, dict[str, FakeAdapter]],
    fake_llm: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """场景五：重复调度/收口幂等，不重复执行、不产生重复事件。"""
    from agent.services.dispatcher import dispatcher
    from agent.services.monitor import task_event_bus

    client, holder = agents_client
    fake_llm.subtask_json = _subtask_plan("disk_usage")
    holder["adapter"] = FakeAdapter(
        results=[
            AgentResult(
                status=AgentRunStatus.COMPLETED,
                output=DISK_OK,
                exit_code=0,
            )
        ],
        delay=0.01,
    )
    _force_fallback(monkeypatch)

    response = await client.post("/api/chat", json={"message": "查看磁盘使用率"})
    task_id = response.json()["task_id"]
    final = await _wait_status(client, task_id, TERMINAL)
    assert final["status"] == "succeeded", final
    subtasks_before, runs_before = await _rows(task_id)
    calls_before = len(holder["adapter"].calls)
    assert len(runs_before) == 1

    events: list[tuple[str, str]] = []
    original_publish = task_event_bus.publish

    def _spy(task_id: str, kind: str, message: str = "", **kwargs: Any) -> None:
        events.append((kind, message))
        original_publish(task_id, kind, message, **kwargs)

    monkeypatch.setattr(task_event_bus, "publish", _spy)

    await asyncio.gather(
        dispatcher.dispatch_orchestrated(task_id),
        dispatcher.dispatch_orchestrated(task_id),
    )

    subtasks_after, runs_after = await _rows(task_id)
    assert [row.status for row in subtasks_after] == ["completed"]
    assert len(runs_after) == len(runs_before) == 1
    assert len(holder["adapter"].calls) == calls_before
    assert events == [], "终态任务重复调度不得再发布任何事件"
    task_after = await _wait_status(client, task_id, TERMINAL)
    assert task_after["status"] == "succeeded"


async def test_agent_run_success_but_verification_failed(
    agents_client: tuple[AsyncClient, dict[str, FakeAdapter]],
    fake_llm: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """场景六：AgentRun 真实执行成功（exit 0），但结果验证失败 → 状态不混淆。"""
    client, holder = agents_client
    fake_llm.subtask_json = _subtask_plan("disk_usage")
    holder["adapter"] = FakeAdapter(
        results=[
            AgentResult(
                status=AgentRunStatus.COMPLETED,
                output="命令已执行完成",
                exit_code=0,
            )
        ],
        delay=0.01,
    )
    _force_fallback(monkeypatch)

    response = await client.post("/api/chat", json={"message": "查看磁盘使用率"})
    task_id = response.json()["task_id"]
    final = await _wait_status(client, task_id, TERMINAL)
    assert final["status"] == "failed", final

    subtasks, runs = await _rows(task_id)
    assert [row.status for row in subtasks] == ["failed"]
    assert runs and len(runs) == 1
    assert runs[0].status == AgentRunStatus.COMPLETED.value
    assert runs[0].exit_code == 0
    assert subtasks[0].status != "completed"

    report = await client.get(f"/api/tasks/{task_id}/report")
    data = report.json()
    item = data["structured"]["timeline"][0]
    assert item["status"] == "failed"
    assert item["verification"]["passed"] is False
    assert item["verification"]["check_name"] == "capability.disk.usage"
    assert data["structured"]["verification"]["passed"] is False
    assert "## 结果验证" in data["markdown"]
    assert "capability.disk.usage" in data["markdown"]

async def test_unverified_artifact_path_cannot_bypass_empty_delivery_check(
    agents_client: tuple[AsyncClient, dict[str, FakeAdapter]],
    fake_llm: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """伪造/不存在的 artifact 路径不能让空输出的通用任务通过验收。"""
    client, holder = agents_client
    fake_llm.subtask_json = _subtask_plan("code_analysis")
    holder["adapter"] = FakeAdapter(
        results=[
            AgentResult(
                status=AgentRunStatus.COMPLETED,
                output="",
                exit_code=0,
                artifacts=["src/does-not-exist.py"],
            )
        ],
        delay=0.01,
    )
    _force_fallback(monkeypatch)

    response = await client.post("/api/chat", json={"message": "分析项目代码"})
    assert response.status_code == 200, response.text
    task_id = response.json()["task_id"]

    final = await _wait_status(client, task_id, TERMINAL)
    assert final["status"] == "failed", final

    subtasks, runs = await _rows(task_id)
    assert len(subtasks) == 1
    assert subtasks[0].status == "failed"
    assert "output.empty" in (subtasks[0].error or "")
    assert len(runs) == 1
    assert runs[0].status == AgentRunStatus.COMPLETED.value
    assert runs[0].exit_code == 0
