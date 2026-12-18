"""agent_sessions / session_events / workspaces / workspace_changes：Agent Runtime（阶段 2）

Revision ID: b2c3d4e5f6a7
Revises: a1b2c3d4e5f6
Create Date: 2026-12-09 01:00:00.000000

手写迁移，不用 autogenerate：只加四张表，不碰任何旧表旧列，升级/回滚都安全。
会话表复用下游 CLI 的原生 session_id（external_session_id），恢复能力交给
claude/codex 自己，这里只管生命周期与上下文快照。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b2c3d4e5f6a7"
down_revision: str | Sequence[str] | None = "a1b2c3d4e5f6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None




def _table_exists(table_name: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(table_name)


def _column_exists(table_name: str, column_name: str) -> bool:
    if not _table_exists(table_name):
        return False
    return column_name in {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table_name)}


def _index_exists(table_name: str, index_name: str) -> bool:
    if not _table_exists(table_name):
        return False
    return index_name in {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(table_name)}

def upgrade() -> None:
    """建四张阶段 2 的表。"""
    if not _table_exists("agent_sessions"):
            op.create_table(
                "agent_sessions",
                sa.Column("id", sa.String(length=64), nullable=False),
                sa.Column("agent_id", sa.String(length=64), nullable=False),
                sa.Column("task_id", sa.String(length=64), nullable=True),
                sa.Column("subtask_id", sa.String(length=64), nullable=True),
                sa.Column("external_session_id", sa.String(length=160), nullable=True),
                sa.Column("status", sa.String(length=16), nullable=False),
                sa.Column("context", sa.JSON(), nullable=False),
                sa.Column("assigned_to", sa.String(length=64), nullable=True),
                sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
                sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
                sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
                sa.ForeignKeyConstraint(["agent_id"], ["agents.id"]),
                sa.PrimaryKeyConstraint("id"),
            )
    for column in ("agent_id", "task_id", "status"):
        if not _index_exists("agent_sessions", f"ix_agent_sessions_{column}"):
                    op.create_index(
                        op.f(f"ix_agent_sessions_{column}"), "agent_sessions", [column], unique=False
                    )

    if not _table_exists("session_events"):
            op.create_table(
                "session_events",
                sa.Column("id", sa.Integer(), nullable=False),
                sa.Column("session_id", sa.String(length=64), nullable=False),
                sa.Column("kind", sa.String(length=32), nullable=False),
                sa.Column("payload", sa.JSON(), nullable=False),
                sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
                sa.ForeignKeyConstraint(["session_id"], ["agent_sessions.id"]),
                sa.PrimaryKeyConstraint("id"),
            )
    for column in ("session_id", "kind"):
        if not _index_exists("session_events", f"ix_session_events_{column}"):
                    op.create_index(
                        op.f(f"ix_session_events_{column}"), "session_events", [column], unique=False
                    )

    if not _table_exists("workspaces"):
            op.create_table(
                "workspaces",
                sa.Column("id", sa.String(length=64), nullable=False),
                sa.Column("task_id", sa.String(length=64), nullable=True),
                sa.Column("subtask_id", sa.String(length=64), nullable=True),
                sa.Column("agent_id", sa.String(length=64), nullable=True),
                sa.Column("kind", sa.String(length=16), nullable=False),
                sa.Column("path", sa.Text(), nullable=False),
                sa.Column("repo_root", sa.Text(), nullable=True),
                sa.Column("branch", sa.String(length=128), nullable=True),
                sa.Column("baseline_commit", sa.String(length=64), nullable=True),
                sa.Column("status", sa.String(length=16), nullable=False),
                sa.Column("meta", sa.JSON(), nullable=False),
                sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
                sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
                sa.PrimaryKeyConstraint("id"),
            )
    for column in ("task_id", "subtask_id", "status"):
        if not _index_exists("workspaces", f"ix_workspaces_{column}"):
                    op.create_index(
                        op.f(f"ix_workspaces_{column}"), "workspaces", [column], unique=False
                    )

    if not _table_exists("workspace_changes"):
            op.create_table(
                "workspace_changes",
                sa.Column("id", sa.Integer(), nullable=False),
                sa.Column("workspace_id", sa.String(length=64), nullable=False),
                sa.Column("path", sa.Text(), nullable=False),
                sa.Column("change_type", sa.String(length=16), nullable=False),
                sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
                sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"]),
                sa.PrimaryKeyConstraint("id"),
                sa.UniqueConstraint("workspace_id", "path", name="uq_workspace_change_path"),
            )
    if not _index_exists("workspace_changes", "ix_workspace_changes_workspace_id"):
            op.create_index(
                op.f("ix_workspace_changes_workspace_id"),
                "workspace_changes",
                ["workspace_id"],
                unique=False,
            )


def downgrade() -> None:
    """回滚只删本迁移建的四张表，不碰任何旧数据。"""
    op.drop_index(op.f("ix_workspace_changes_workspace_id"), table_name="workspace_changes")
    op.drop_table("workspace_changes")
    for column in ("task_id", "subtask_id", "status"):
        op.drop_index(op.f(f"ix_workspaces_{column}"), table_name="workspaces")
    op.drop_table("workspaces")
    for column in ("session_id", "kind"):
        op.drop_index(op.f(f"ix_session_events_{column}"), table_name="session_events")
    op.drop_table("session_events")
    for column in ("agent_id", "task_id", "status"):
        op.drop_index(op.f(f"ix_agent_sessions_{column}"), table_name="agent_sessions")
    op.drop_table("agent_sessions")
