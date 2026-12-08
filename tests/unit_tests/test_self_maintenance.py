"""自我维护单元测试（阶段 8）。

覆盖：只读扫描口径、提案生成逻辑、真实门禁子进程、报告渲染、
提案生命周期（批准/驳回）与「默认不建分支」的护栏。
不 mock 子进程：门禁用真实命令（git --version / 故意失败的命令）。
"""

from __future__ import annotations

import subprocess
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agent.db.models import Base
from agent.services.self_maintenance import (
    MaintenanceService,
    build_plan,
    gate_env,
    render_report,
    run_gates,
    scan_repository,
)

pytestmark = pytest.mark.anyio


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """独立临时库（提案表）。"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'maint.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


@pytest.fixture
def fake_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """造一个待体检的小仓库，并把配置指向它。"""
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "pyproject.toml").write_text("[project]\nname = 'x'\n", encoding="utf-8")
    (root / "src" / "app.py").write_text(
        "def run():\n"
        "    # TODO: 这里还没接缓存\n"
        "    return 1\n",
        encoding="utf-8",
    )
    (root / "src" / "big.py").write_text("x = 1\n" * 900, encoding="utf-8")
    (root / "tests" / "test_app.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    # 跳过目录里塞文件，验证扫描会跳过
    (root / "__pycache__").mkdir()
    (root / "__pycache__" / "junk.py").write_text("TODO\n", encoding="utf-8")

    monkeypatch.setenv("MAINTENANCE_REPO_PATH", str(root))
    from agent.config.settings import get_settings

    get_settings.cache_clear()
    return root


def test_scan_counts_files_and_todos(fake_repo: Path) -> None:
    """扫描统计 Python 文件/测试/行数，并抓出 TODO（跳过 __pycache__）。"""
    scan = scan_repository(fake_repo)

    assert scan["files"]["python"] == 3  # app.py, big.py, test_app.py
    assert scan["files"]["tests"] == 1
    assert scan["todo_count"] == 1  # __pycache__ 里的不算
    assert scan["todos"][0]["path"] == "src/app.py"
    assert scan["large_files"][0]["path"] == "src/big.py"
    assert scan["has_pyproject"] is True
    assert scan["has_tests_dir"] is True


def test_scan_skips_worktrees_and_site_packages(fake_repo: Path) -> None:
    """git worktree 副本与依赖目录不能被算进规模（否则数字失真、告警指错文件）。"""
    copy = fake_repo / ".worktrees" / "r1" / "src"
    copy.mkdir(parents=True)
    (copy / "clone.py").write_text("TODO\n", encoding="utf-8")
    deps = fake_repo / ".venv" / "lib" / "site-packages" / "pkg"
    deps.mkdir(parents=True)
    (deps / "dep.py").write_text("x = 1\n", encoding="utf-8")

    scan = scan_repository(fake_repo)

    assert scan["files"]["python"] == 3  # 仍是 app.py / big.py / test_app.py
    paths = {item["path"] for item in scan["large_files"]}
    assert all(".worktrees" not in path and "site-packages" not in path for path in paths)
    assert scan["todo_count"] == 1


def test_scan_flags_missing_tests_dir(tmp_path: Path) -> None:
    """没有 tests/ 与 pyproject 时如实反映（用于后续提案）。"""
    root = tmp_path / "bare"
    root.mkdir()
    (root / "a.py").write_text("print(1)\n", encoding="utf-8")

    scan = scan_repository(root)

    assert scan["has_tests_dir"] is False
    assert scan["has_pyproject"] is False


def test_build_plan_actions_follow_findings(fake_repo: Path) -> None:
    """提案动作由扫描结论推导：TODO → 清理动作，大文件 → 拆分，门禁失败 → 修复。"""
    scan = scan_repository(fake_repo)
    gates = {"gates": [{"name": "ruff", "ok": False}, {"name": "pytest", "ok": True}]}

    plan = build_plan(scan, gates)

    ids = {action["id"] for action in plan["actions"]}
    assert {"a3", "a4", "a5"} <= ids
    assert plan["risk_level"] == "medium"  # 有拆分/门禁动作就不算 low
    assert plan["auto_execute"] is False
    assert plan["branch"].startswith("chore/self-maintenance-")


def test_build_plan_clean_repo_is_low_risk(tmp_path: Path) -> None:
    """干净仓库：没有动作、风险 low。"""
    root = tmp_path / "clean"
    (root / "tests").mkdir(parents=True)
    (root / "pyproject.toml").write_text("", encoding="utf-8")
    (root / "mod.py").write_text("print(1)\n", encoding="utf-8")

    plan = build_plan(scan_repository(root), {"gates": [{"name": "ruff", "ok": True}]})

    assert plan["actions"] == []
    assert plan["risk_level"] == "low"


def test_render_report_contains_gate_and_actions(fake_repo: Path) -> None:
    """报告是给人看的 Markdown：含门禁结论与建议动作。"""
    scan = scan_repository(fake_repo)
    gates = {"gates": [{"name": "ruff", "ok": False, "duration_ms": 12, "command": "ruff check"}]}
    plan = build_plan(scan, gates)

    report = render_report(scan, gates, plan)

    assert report.startswith("# 自我维护报告")
    assert "## 门禁结果" in report
    assert "ruff：失败" in report
    assert "## 建议动作" in report


def test_gate_env_strips_service_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """门禁子进程不能继承服务运行期配置（否则同一仓库红绿随部署配置变）。"""
    monkeypatch.setenv("ALLOWED_ROOTS", "/tmp")
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite:////tmp/x.db")
    monkeypatch.setenv("MAINTENANCE_ALLOW_BRANCH", "true")

    env = gate_env()

    assert "ALLOWED_ROOTS" not in env
    assert "DATABASE_URL" not in env
    assert "MAINTENANCE_ALLOW_BRANCH" not in env
    assert "PATH" in env  # 基础执行环境要保留


async def test_run_gates_real_subprocess(fake_repo: Path) -> None:
    result = await run_gates(
        fake_repo,
        gates=[
            ("ok", "git --version"),
            ("bad", "git --definitely-not-a-flag"),
        ],
    )

    by_name = {item["name"]: item for item in result["gates"]}
    assert by_name["ok"]["ok"] is True
    assert by_name["ok"]["exit_code"] == 0
    assert by_name["bad"]["ok"] is False
    assert by_name["bad"]["exit_code"] != 0
    assert result["ok"] is False


async def test_propose_persists_plan(
    db: async_sessionmaker[AsyncSession], fake_repo: Path
) -> None:
    """提案落库：status=proposed、带报告、带建议分支。"""
    async with db() as session:
        record = await MaintenanceService(session).propose(run_quality_gates=False)
        await session.commit()
        plan_id = record.id

    async with db() as session:
        saved = await MaintenanceService(session).get(plan_id)

    assert saved is not None
    assert saved.status == "proposed"
    assert saved.branch.startswith("chore/self-maintenance-")
    assert "自我维护报告" in saved.report
    assert saved.findings["scan"]["files"]["python"] == 3


async def test_approve_blocked_without_flag(
    db: async_sessionmaker[AsyncSession], fake_repo: Path
) -> None:
    """默认开关关闭：批准只标记状态，不真的建 git 分支。"""
    async with db() as session:
        record = await MaintenanceService(session).propose(run_quality_gates=False)
        await session.commit()
        result = await MaintenanceService(session).approve(record.id, comment="看起来可以")
        await session.commit()
        saved = await MaintenanceService(session).get(record.id)

    assert result["branch_result"]["blocked"] is True
    assert saved is not None
    assert saved.status == "approved"
    assert saved.findings["approval"]["comment"] == "看起来可以"


async def test_approve_creates_real_branch_when_allowed(
    db: async_sessionmaker[AsyncSession], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """开关打开时真的建分支引用（git branch，不切工作区）。"""
    repo = tmp_path / "gitrepo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-q", "--allow-empty", "-m", "init"], cwd=repo, check=True)
    (repo / "a.py").write_text("print(1)\n", encoding="utf-8")

    monkeypatch.setenv("MAINTENANCE_REPO_PATH", str(repo))
    monkeypatch.setenv("MAINTENANCE_ALLOW_BRANCH", "true")
    from agent.config.settings import get_settings

    get_settings.cache_clear()

    async with db() as session:
        record = await MaintenanceService(session).propose(run_quality_gates=False)
        await session.commit()
        result = await MaintenanceService(session).approve(record.id)
        await session.commit()

    assert result["branch_result"]["ok"] is True
    listed = subprocess.run(
        ["git", "branch", "--list", result["branch"]],
        cwd=repo, capture_output=True, text=True, check=True,
    ).stdout
    assert result["branch"] in listed
    # 工作区仍在原分支（没被切走）
    current = subprocess.run(
        ["git", "branch", "--show-current"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()
    assert current != result["branch"]


async def test_reject_marks_terminal(
    db: async_sessionmaker[AsyncSession], fake_repo: Path
) -> None:
    """驳回是终态，重复批准会被拒。"""
    async with db() as session:
        record = await MaintenanceService(session).propose(run_quality_gates=False)
        await session.commit()
        await MaintenanceService(session).reject(record.id, comment="不做")
        await session.commit()
        with pytest.raises(ValueError, match="不能重复批准"):
            await MaintenanceService(session).approve(record.id)


async def test_propose_missing_plan_raises(
    db: async_sessionmaker[AsyncSession], fake_repo: Path
) -> None:
    """不存在的提案：明确报错。"""
    async with db() as session:
        service = MaintenanceService(session)
        with pytest.raises(ValueError, match="提案不存在"):
            await service.approve("maint_missing")


async def test_gates_endpoint_returns_429_while_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """门禁互斥：上一轮还在跑时，第二次调用必须 429，而不是再起一份 pytest。"""
    import asyncio

    from fastapi import HTTPException

    from agent.api.routes import maintenance

    async def slow_gates(root: Path) -> dict[str, object]:
        await asyncio.sleep(0.2)
        return {"ok": True}

    monkeypatch.setattr(maintenance, "run_gates", slow_gates)

    first = asyncio.create_task(maintenance.gates(None))
    await asyncio.sleep(0.05)  # 让第一个调用拿到锁
    with pytest.raises(HTTPException) as caught:
        await maintenance.gates(None)
    assert caught.value.status_code == 429
    assert await first == {"ok": True}


async def test_gates_endpoint_recovers_after_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """锁释放后必须能正常跑（拒绝不是永久的）。"""
    from agent.api.routes import maintenance

    async def fast_gates(root: Path) -> dict[str, object]:
        return {"ok": True}

    monkeypatch.setattr(maintenance, "run_gates", fast_gates)
    assert await maintenance.gates(None) == {"ok": True}
    assert await maintenance.gates(None) == {"ok": True}
