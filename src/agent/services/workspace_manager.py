"""工作区管理（阶段 2）。

为什么要有这一层：
    多 Agent 并行时如果都改同一个目录，改动会互相覆盖。WorkspaceManager 提供
    统一的目录隔离：project 型工作区指向固定目录，worktree 型工作区用 git worktree
    拉出临时分支，任务结束 release 回收。同时追踪文件变更、记录执行环境，
    让「谁在哪个目录改了什么」可审计。

安全约定：
    1. 所有 git 操作用 asyncio.create_subprocess_exec，绝不拼 shell 字符串；
    2. worktree 的 repo_root / path 必须存在且是 git 仓库，release 时只删自己创建的目录；
    3. track_changes 用 git status --porcelain，只读，不改文件；
    4. 工作区状态只有 active / released，release 幂等（重复调用不再删目录）。
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agent.config.settings import get_settings
from agent.core.logging import get_logger
from agent.core.utils import utcnow
from agent.db.models import Workspace, WorkspaceChange

logger = get_logger(__name__)

GIT_TIMEOUT_SECONDS = 30


def _is_within(candidate: Path, base: Path) -> bool:
    """判断 candidate 是否等于 base 或位于 base 之下（两边均已 resolve）。"""
    return candidate == base or candidate.is_relative_to(base)


class WorkspaceManager:
    """统一工作区：项目目录 / Git Worktree / 变更追踪 / 产物管理。"""

    def __init__(self, session: AsyncSession) -> None:
        """绑定一个数据库会话。"""
        self.session = session

    async def create_project(
        self,
        workspace_id: str,
        path: str,
        *,
        task_id: str | None = None,
        subtask_id: str | None = None,
        agent_id: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> Workspace:
        """注册一个固定目录的项目工作区（不创建目录，只登记）。"""
        # 与建树同一道白名单：虽然这里不创建目录，但登记后的 workspace 会被
        # release / track_changes 拿去跑 git，放任任意路径等于留了个后门。
        project_path = Path(path).expanduser().resolve()
        allowed_roots = get_settings().workspace_allowed_root_list
        if not any(_is_within(project_path, base) for base in allowed_roots):
            raise ValueError(f"项目目录不在允许范围内：{project_path}")
        record = Workspace(
            id=workspace_id,
            task_id=task_id,
            subtask_id=subtask_id,
            agent_id=agent_id,
            kind="project",
            path=str(project_path),
            status="active",
            meta=dict(meta or {}),
        )
        self.session.add(record)
        await self.session.flush()
        return record

    async def create_worktree(
        self,
        workspace_id: str,
        repo_root: str,
        *,
        branch: str,
        path: str,
        task_id: str | None = None,
        subtask_id: str | None = None,
        agent_id: str | None = None,
        base_ref: str | None = None,
    ) -> Workspace:
        """用 git worktree add 创建隔离分支工作区。

        返回登记好的 Workspace；baseline_commit 记录基线以便回滚。git 失败时
        抛 RuntimeError（带 stderr），不会留下半登记的库记录。
        """
        root = Path(repo_root).expanduser()
        target = Path(path).expanduser()
        if not root.is_dir():
            raise ValueError(f"仓库根目录不存在：{root}")
        if target.exists():
            raise ValueError(f"worktree 目标已存在：{target}")

        # 建树白名单：与执行器沙箱用的 ALLOWED_ROOTS 分开（见 settings.workspace_allowed_roots）。
        # 为什么非做不可：repo_root 与 path 都来自请求体（POST /api/workspaces/worktree），
        # 之前只校验「仓库存在」「目标不存在」，持 token 的调用方可以传任意 root + 任意
        # path，在系统任何可写位置 checkout 一份完整仓库。白名单是唯一一道结构性防线。
        allowed_roots = get_settings().workspace_allowed_root_list
        root_resolved = root.resolve()
        if not any(_is_within(root_resolved, base) for base in allowed_roots):
            raise ValueError(f"仓库根目录不在允许范围内：{root_resolved}")
        target_resolved = target.resolve()
        if not any(_is_within(target_resolved, base) for base in allowed_roots):
            raise ValueError(f"worktree 目标不在允许范围内：{target_resolved}")

        baseline = await self._git(root, "rev-parse", "HEAD")
        ref = base_ref or "HEAD"
        # -b <branch> 从 ref 新建分支；branch 已存在时 git 会报错，由调用方处理
        await self._git(root, "worktree", "add", "-b", branch, str(target), ref)

        record = Workspace(
            id=workspace_id,
            task_id=task_id,
            subtask_id=subtask_id,
            agent_id=agent_id,
            kind="worktree",
            path=str(target),
            repo_root=str(root),
            branch=branch,
            baseline_commit=baseline.strip() or None,
            status="active",
            meta={"base_ref": ref},
        )
        self.session.add(record)
        await self.session.flush()
        logger.info("worktree 工作区就绪：%s（分支 %s，基线 %s）", target, branch, baseline.strip())
        return record

    async def release(self, workspace_id: str) -> Workspace:
        """回收工作区：worktree 型执行 git worktree remove，状态置 released（幂等）。"""
        record = await self.get(workspace_id)
        if record.status == "released":
            return record
        if record.kind == "worktree" and record.repo_root:
            root = Path(record.repo_root)
            if root.is_dir():
                try:
                    await self._git(root, "worktree", "remove", "--force", record.path)
                except RuntimeError as exc:
                    # 目录可能已被手工清掉 —— 只要不在了就视为回收成功
                    if Path(record.path).exists():
                        raise
                    logger.warning("worktree 已不在，跳过 git remove：%s", exc)
        record.status = "released"
        record.released_at = utcnow()
        logger.info("工作区已回收：%s", workspace_id)
        return record

    async def track_changes(self, workspace_id: str) -> list[WorkspaceChange]:
        """用 git status --porcelain 追踪变更，写进 workspace_changes（幂等 upsert）。"""
        record = await self.get(workspace_id)
        path = Path(record.path)
        if not path.is_dir():
            return []
        stdout = await self._git(path, "status", "--porcelain")
        changes: list[WorkspaceChange] = []
        existing = {
            row[0]
            for row in (
                await self.session.execute(
                    select(WorkspaceChange.path).where(
                        WorkspaceChange.workspace_id == workspace_id
                    )
                )
            ).all()
        }
        for line in stdout.splitlines():
            if len(line) < 4:
                continue
            code, raw_path = line[:2], line[3:]
            file_path = raw_path.split(" -> ")[-1].strip().strip('"')
            change_type = self._change_type(code)
            if file_path in existing:
                rows = await self.session.scalars(
                    select(WorkspaceChange).where(
                        WorkspaceChange.workspace_id == workspace_id,
                        WorkspaceChange.path == file_path,
                    )
                )
                row = rows.first()
                if row is not None:
                    row.change_type = change_type
                    changes.append(row)
                continue
            change = WorkspaceChange(
                workspace_id=workspace_id, path=file_path, change_type=change_type
            )
            self.session.add(change)
            existing.add(file_path)
            changes.append(change)
        await self.session.flush()
        return changes

    async def artifacts(self, workspace_id: str) -> list[str]:
        """产物清单：变更过的文件路径（去重、排序）。"""
        rows = await self.session.scalars(
            select(WorkspaceChange.path)
            .where(WorkspaceChange.workspace_id == workspace_id)
            .order_by(WorkspaceChange.path)
        )
        return sorted(set(rows.all()))

    async def get(self, workspace_id: str) -> Workspace:
        """按 id 取工作区，不存在抛 ValueError。"""
        record = await self.session.get(Workspace, workspace_id)
        if record is None:
            raise ValueError(f"工作区不存在：{workspace_id}")
        return record

    async def list_workspaces(
        self, *, task_id: str | None = None, status: str | None = None
    ) -> list[Workspace]:
        """按条件列工作区。"""
        stmt = select(Workspace)
        if task_id is not None:
            stmt = stmt.where(Workspace.task_id == task_id)
        if status is not None:
            stmt = stmt.where(Workspace.status == status)
        stmt = stmt.order_by(Workspace.created_at)
        return list((await self.session.scalars(stmt)).all())

    @staticmethod
    def _change_type(code: str) -> str:
        """Git status 两字符状态码 → 中文类型。"""
        if "?" in code or "A" in code:
            return "added"
        if "D" in code:
            return "deleted"
        return "modified"

    @staticmethod
    async def _git(cwd: Path, *args: str) -> str:
        """执行一条只读 git 命令，返回 stdout；失败抛 RuntimeError。"""
        try:
            git_env = os.environ.copy()
            # 仓库自己的 .git/config 不得通过 core.fsmonitor 或 hooks 执行任意命令。
            git_env.update({
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_COUNT": "2",
                "GIT_CONFIG_KEY_0": "core.fsmonitor",
                "GIT_CONFIG_VALUE_0": "false",
                "GIT_CONFIG_KEY_1": "core.hooksPath",
                "GIT_CONFIG_VALUE_1": os.devnull,
            })
            process = await asyncio.create_subprocess_exec(
                "git",
                *args,
                cwd=str(cwd),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=git_env,
            )
        except FileNotFoundError as exc:
            raise RuntimeError("找不到 git 可执行文件") from exc
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(), timeout=GIT_TIMEOUT_SECONDS
            )
        except asyncio.TimeoutError as exc:
            process.kill()
            await process.wait()
            raise RuntimeError(f"git {args[0]} 超时") from exc
        if process.returncode != 0:
            detail = stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"git {args[0]} 失败（{process.returncode}）：{detail}")
        return stdout.decode("utf-8", errors="replace")
