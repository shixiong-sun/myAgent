"""工作区接口：/api/workspaces（阶段 2）。

项目目录 / Git Worktree 的统一登记、回收与变更追踪。
创建 worktree 是写操作（会拉分支、建目录），必须持令牌。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from agent.api.deps import require_token
from agent.db.session import session_dep
from agent.schemas.runtime import (
    WorkspaceCreate,
    WorkspaceItem,
    WorktreeCreate,
)
from agent.services.workspace_manager import WorkspaceManager

router = APIRouter(prefix="/api/workspaces", tags=["runtime-workspaces"])


def _manager(session: AsyncSession) -> WorkspaceManager:
    """构造工作区管理器。"""
    return WorkspaceManager(session)


@router.post("", response_model=WorkspaceItem)
async def create_workspace(
    request: WorkspaceCreate,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> WorkspaceItem:
    """登记一个项目工作区。"""
    try:
        record = await _manager(session).create_project(
            request.id,
            request.path,
            task_id=request.task_id,
            subtask_id=request.subtask_id,
            agent_id=request.agent_id,
            meta=request.meta,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await session.commit()
    return WorkspaceItem.from_model(record)


@router.post("/worktree", response_model=WorkspaceItem)
async def create_worktree(
    request: WorktreeCreate,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> WorkspaceItem:
    """创建一个 Git Worktree 隔离工作区。"""
    try:
        record = await _manager(session).create_worktree(
            request.id,
            request.repo_root,
            branch=request.branch,
            path=request.path,
            task_id=request.task_id,
            subtask_id=request.subtask_id,
            agent_id=request.agent_id,
            base_ref=request.base_ref,
        )
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await session.commit()
    return WorkspaceItem.from_model(record)


@router.get("", response_model=list[WorkspaceItem])
async def list_workspaces(
    task_id: str | None = None,
    status: str | None = None,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> list[WorkspaceItem]:
    """按条件列工作区。"""
    records = await _manager(session).list_workspaces(task_id=task_id, status=status)
    return [WorkspaceItem.from_model(row) for row in records]


@router.get("/{workspace_id}", response_model=WorkspaceItem)
async def get_workspace(
    workspace_id: str,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> WorkspaceItem:
    """取工作区详情。"""
    try:
        record = await _manager(session).get(workspace_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return WorkspaceItem.from_model(record)


@router.post("/{workspace_id}/release", response_model=WorkspaceItem)
async def release_workspace(
    workspace_id: str,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> WorkspaceItem:
    """回收工作区（worktree 型会执行 git worktree remove）。"""
    try:
        record = await _manager(session).release(workspace_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await session.commit()
    return WorkspaceItem.from_model(record)


@router.post("/{workspace_id}/track")
async def track_changes(
    workspace_id: str,
    session: AsyncSession = Depends(session_dep),
    _: None = Depends(require_token),
) -> dict[str, object]:
    """追踪工作区文件变更，返回产物清单。"""
    manager = _manager(session)
    try:
        changes = await manager.track_changes(workspace_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await session.commit()
    return {
        "workspace_id": workspace_id,
        "changes": [{"path": c.path, "change_type": c.change_type} for c in changes],
        "artifacts": await manager.artifacts(workspace_id),
    }
