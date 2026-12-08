"""工作区管理单元测试（阶段 2）。

覆盖：项目工作区登记、真实 Git Worktree 创建/回收、文件变更追踪、产物清单。
用临时 git 仓库 + 真实 git 命令（非 mock），验证真链路。
"""

from __future__ import annotations

import subprocess
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from agent.config.settings import get_settings
from agent.db.models import Base
from agent.services.workspace_manager import WorkspaceManager

pytestmark = pytest.mark.anyio


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """独立临时库。"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'ws.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


@pytest.fixture
def allow_tmp(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    """把 ALLOWED_ROOTS 限定到本次 tmp_path：白名单是 create_worktree 的硬门槛。"""
    monkeypatch.setenv("ALLOWED_ROOTS", str(tmp_path))
    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


def _git(cwd: Path, *args: str) -> str:
    """同步跑一条 git 命令（测试 fixture 用，非产品代码）。"""
    result = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """建一个有一次提交的临时 git 仓库。"""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "test@local")
    _git(root, "config", "user.name", "Test")
    (root / "README.md").write_text("hello\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "init")
    return root


async def test_create_project_workspace(
    db: async_sessionmaker[AsyncSession], repo: Path, allow_tmp: Path
) -> None:
    """项目工作区只是登记，不创建目录。

    `allow_tmp` 是契约要求：项目登记现在也过建树白名单（`workspace_allowed_root_list`）。
    """
    async with db() as session:
        manager = WorkspaceManager(session)
        record = await manager.create_project("ws_1", str(repo), task_id="t1")
        assert record.kind == "project"
        assert record.status == "active"
        assert record.path == str(repo)
        rows = await manager.list_workspaces(task_id="t1")
        assert [row.id for row in rows] == ["ws_1"]


async def test_worktree_create_track_release(
    db: async_sessionmaker[AsyncSession], repo: Path, tmp_path: Path, allow_tmp: Path
) -> None:
    """真实 git worktree：创建 → 改文件追踪 → 回收目录消失。"""
    worktree_path = tmp_path / "wt_branch"
    async with db() as session:
        manager = WorkspaceManager(session)
        record = await manager.create_worktree(
            "ws_2", str(repo), branch="agent/task-2", path=str(worktree_path)
        )
        assert record.kind == "worktree"
        assert record.branch == "agent/task-2"
        assert record.baseline_commit
        assert worktree_path.is_dir()
        assert (worktree_path / "README.md").exists()

        # 在 worktree 里改文件 + 加文件，追踪变更
        (worktree_path / "README.md").write_text("changed\n", encoding="utf-8")
        (worktree_path / "new.py").write_text("print(1)\n", encoding="utf-8")
        changes = await manager.track_changes("ws_2")
        paths = {change.path for change in changes}
        assert "README.md" in paths
        assert "new.py" in paths
        artifacts = await manager.artifacts("ws_2")
        assert artifacts == ["README.md", "new.py"]

        await manager.release("ws_2")
        assert (await manager.get("ws_2")).status == "released"
        assert not worktree_path.exists()


async def test_release_is_idempotent(
    db: async_sessionmaker[AsyncSession], repo: Path, tmp_path: Path, allow_tmp: Path
) -> None:
    """重复 release 不再执行 git 命令（幂等）。"""
    worktree_path = tmp_path / "wt_idem"
    async with db() as session:
        manager = WorkspaceManager(session)
        await manager.create_worktree(
            "ws_3", str(repo), branch="agent/idem", path=str(worktree_path)
        )
        await manager.release("ws_3")
        record = await manager.release("ws_3")
        assert record.status == "released"
        assert record.released_at is not None


async def test_create_worktree_missing_repo_rejected(
    db: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """仓库目录不存在时抛 ValueError，不留半登记记录。"""
    async with db() as session:
        manager = WorkspaceManager(session)
        with pytest.raises(ValueError, match="不存在"):
            await manager.create_worktree(
                "ws_4",
                str(tmp_path / "no_repo"),
                branch="agent/x",
                path=str(tmp_path / "wt_x"),
            )


async def test_create_worktree_target_outside_allowed_roots_rejected(
    db: async_sessionmaker[AsyncSession], repo: Path, tmp_path: Path
) -> None:
    """P0：目标目录落在 ALLOWED_ROOTS 之外必须拒绝，且不落地任何目录。

    这就是「持 token 的调用方传任意 path，就能在那儿 checkout 一份完整仓库」那条洞。
    """
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    repo_inside = allowed / "repo"
    repo_inside.mkdir()
    _git(repo_inside, "init", "-q")
    _git(repo_inside, "config", "user.email", "test@local")
    _git(repo_inside, "config", "user.name", "Test")
    (repo_inside / "README.md").write_text("x\n", encoding="utf-8")
    _git(repo_inside, "add", ".")
    _git(repo_inside, "commit", "-qm", "init")

    outside = tmp_path / "OUTSIDE-target"

    import os

    os.environ["ALLOWED_ROOTS"] = str(allowed)
    get_settings.cache_clear()
    try:
        async with db() as session:
            manager = WorkspaceManager(session)
            with pytest.raises(ValueError, match="不在允许范围"):
                await manager.create_worktree(
                    "ws_outside",
                    str(repo_inside),
                    branch="agent/outside",
                    path=str(outside),
                )
        assert not outside.exists(), "越界目标目录被创建了"
    finally:
        os.environ.pop("ALLOWED_ROOTS", None)
        get_settings.cache_clear()


async def test_create_worktree_repo_outside_allowed_roots_rejected(
    db: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    """P0：仓库根目录本身不在白名单内也必须拒绝（防止拿系统里任意 git 仓当 root）。"""
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    repo_outside = tmp_path / "repo_outside"
    repo_outside.mkdir()
    _git(repo_outside, "init", "-q")
    _git(repo_outside, "config", "user.email", "test@local")
    _git(repo_outside, "config", "user.name", "Test")
    (repo_outside / "README.md").write_text("x\n", encoding="utf-8")
    _git(repo_outside, "add", ".")
    _git(repo_outside, "commit", "-qm", "init")

    import os

    os.environ["ALLOWED_ROOTS"] = str(allowed)
    get_settings.cache_clear()
    try:
        async with db() as session:
            manager = WorkspaceManager(session)
            with pytest.raises(ValueError, match="不在允许范围"):
                await manager.create_worktree(
                    "ws_repo_outside",
                    str(repo_outside),
                    branch="agent/ro",
                    path=str(allowed / "wt_ro"),
                )
    finally:
        os.environ.pop("ALLOWED_ROOTS", None)
        get_settings.cache_clear()


# ------------------------------------- 建树白名单与执行器白名单分离（WORKSPACE_ALLOWED_ROOTS）


@pytest.fixture
def split_roots(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[tuple[Path, Path]]:
    """宽白名单（执行器 `ALLOWED_ROOTS`）/ 窄白名单（建树 `WORKSPACE_ALLOWED_ROOTS`）。"""
    wide = tmp_path / "wide"
    wide.mkdir()
    narrow = wide / "narrow"
    narrow.mkdir()
    monkeypatch.setenv("ALLOWED_ROOTS", str(wide))
    monkeypatch.setenv("WORKSPACE_ALLOWED_ROOTS", str(narrow))
    get_settings.cache_clear()
    yield wide, narrow
    monkeypatch.delenv("WORKSPACE_ALLOWED_ROOTS", raising=False)
    get_settings.cache_clear()


def _init_repo(root: Path) -> Path:
    """建一个有一次提交的临时仓库（本文件的 `_git` 辅助函数）。"""
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "test@local")
    _git(root, "config", "user.name", "Test")
    (root / "README.md").write_text("x\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "init")
    return root


async def test_worktree_target_limited_by_workspace_roots(
    db: async_sessionmaker[AsyncSession],
    split_roots: tuple[Path, Path],
) -> None:
    """在执行器白名单内、但不在建树白名单内的目标必须拒绝。

    这条守着「拆白名单」的核心承诺：收紧建树面不能靠掐执行器。
    """
    wide, narrow = split_roots
    repo = _init_repo(narrow / "repo")
    target = wide / "outside-narrow"
    async with db() as session:
        manager = WorkspaceManager(session)
        with pytest.raises(ValueError, match="不在允许范围"):
            await manager.create_worktree(
                "ws_split", str(repo), branch="agent/split", path=str(target)
            )
    assert not target.exists(), "被拒的目标目录仍然被创建了"


async def test_worktree_target_inside_workspace_roots_ok(
    db: async_sessionmaker[AsyncSession],
    split_roots: tuple[Path, Path],
) -> None:
    """建树白名单内的目标照样能建：收紧不等于关掉。"""
    _wide, narrow = split_roots
    repo = _init_repo(narrow / "repo2")
    target = narrow / "wt_ok"
    async with db() as session:
        record = await WorkspaceManager(session).create_worktree(
            "ws_ok", str(repo), branch="agent/ok", path=str(target)
        )
    assert record.status == "active"
    assert target.is_dir()


async def test_create_project_outside_workspace_roots_rejected(
    db: async_sessionmaker[AsyncSession],
    split_roots: tuple[Path, Path],
) -> None:
    """项目登记同样过建树白名单——登记后的 workspace 会被 release/track_changes 拿去跑 git。"""
    wide, _narrow = split_roots
    async with db() as session:
        manager = WorkspaceManager(session)
        with pytest.raises(ValueError, match="不在允许范围"):
            await manager.create_project("ws_p", str(wide / "proj"))


def test_workspace_roots_fall_back_to_allowed_roots(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """没配 `WORKSPACE_ALLOWED_ROOTS` 时与拆分前完全一致（复用 ALLOWED_ROOTS）。"""
    monkeypatch.delenv("WORKSPACE_ALLOWED_ROOTS", raising=False)
    monkeypatch.setenv("ALLOWED_ROOTS", str(tmp_path))
    get_settings.cache_clear()
    try:
        settings = get_settings()
        assert settings.workspace_allowed_root_list == settings.allowed_root_list
    finally:
        get_settings.cache_clear()
