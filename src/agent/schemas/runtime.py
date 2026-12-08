"""Agent Runtime（阶段 2）的数据结构：会话 / 工作区。"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class SessionCreate(BaseModel):
    """创建一个 Agent 会话。"""

    id: str = Field(min_length=1, max_length=64, description="会话 ID（调用方生成）")
    agent_id: str = Field(min_length=1, max_length=64, description="Agent ID")
    task_id: str | None = Field(default=None, max_length=64)
    subtask_id: str | None = Field(default=None, max_length=64)
    external_session_id: str | None = Field(
        default=None, max_length=160, description="下游 CLI 原生会话 ID，用于恢复"
    )
    context: dict[str, Any] = Field(default_factory=dict)


class ContextPatch(BaseModel):
    """向会话追加上下文。"""

    patch: dict[str, Any] = Field(description="要合并进 context 的键值")


class SessionItem(BaseModel):
    """会话摘要（API 返回）。"""

    id: str
    agent_id: str
    task_id: str | None
    subtask_id: str | None
    external_session_id: str | None
    status: str
    assigned_to: str | None
    context: dict[str, Any]
    created_at: str
    updated_at: str
    ended_at: str | None

    @classmethod
    def from_model(cls, record: Any) -> SessionItem:
        """从 ORM 对象构造。"""
        return cls(
            id=record.id,
            agent_id=record.agent_id,
            task_id=record.task_id,
            subtask_id=record.subtask_id,
            external_session_id=record.external_session_id,
            status=record.status,
            assigned_to=record.assigned_to,
            context=dict(record.context or {}),
            created_at=record.created_at.isoformat() if record.created_at else "",
            updated_at=record.updated_at.isoformat() if record.updated_at else "",
            ended_at=record.ended_at.isoformat() if record.ended_at else None,
        )


class SessionEventItem(BaseModel):
    """一条会话事件。"""

    id: int
    kind: str
    payload: dict[str, Any]
    created_at: str


class WorkspaceCreate(BaseModel):
    """注册一个项目工作区。"""

    id: str = Field(min_length=1, max_length=64)
    path: str = Field(min_length=1, description="目录绝对路径")
    task_id: str | None = Field(default=None, max_length=64)
    subtask_id: str | None = Field(default=None, max_length=64)
    agent_id: str | None = Field(default=None, max_length=64)
    meta: dict[str, Any] = Field(default_factory=dict)


class WorktreeCreate(BaseModel):
    """创建一个 Git Worktree 工作区。"""

    id: str = Field(min_length=1, max_length=64)
    repo_root: str = Field(min_length=1, description="主仓库路径")
    branch: str = Field(min_length=1, max_length=128, description="新分支名")
    path: str = Field(min_length=1, description="worktree 落点目录（必须不存在）")
    task_id: str | None = Field(default=None, max_length=64)
    subtask_id: str | None = Field(default=None, max_length=64)
    agent_id: str | None = Field(default=None, max_length=64)
    base_ref: str | None = Field(default=None, description="基线 ref，默认 HEAD")


class WorkspaceItem(BaseModel):
    """工作区摘要（API 返回）。"""

    id: str
    kind: str
    path: str
    task_id: str | None
    subtask_id: str | None
    agent_id: str | None
    branch: str | None
    baseline_commit: str | None
    status: str
    meta: dict[str, Any]
    created_at: str
    released_at: str | None

    @classmethod
    def from_model(cls, record: Any) -> WorkspaceItem:
        """从 ORM 对象构造。"""
        return cls(
            id=record.id,
            kind=record.kind,
            path=record.path,
            task_id=record.task_id,
            subtask_id=record.subtask_id,
            agent_id=record.agent_id,
            branch=record.branch,
            baseline_commit=record.baseline_commit,
            status=record.status,
            meta=dict(record.meta or {}),
            created_at=record.created_at.isoformat() if record.created_at else "",
            released_at=record.released_at.isoformat() if record.released_at else None,
        )
