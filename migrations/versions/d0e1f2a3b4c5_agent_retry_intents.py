"""恢复重试意图表：云端恢复出的可重试终态结果的持久化重试决策。

Revision ID: d0e1f2a3b4c5
Revises: c9d0e1f2a3b4
Create Date: 2026-12-22
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "d0e1f2a3b4c5"
down_revision = "c9d0e1f2a3b4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """新增 agent_retry_intents 表与索引（不触碰 Phase 1/2 的表与数据）。"""
    op.create_table(
        "agent_retry_intents",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column("task_id", sa.String(length=64), nullable=False),
        sa.Column("subtask_id", sa.String(length=64), nullable=False),
        sa.Column("result_id", sa.String(length=64), nullable=False),
        sa.Column("source_run_id", sa.String(length=64), nullable=False),
        sa.Column(
            "previous_agent_id", sa.String(length=64), nullable=False, server_default=""
        ),
        sa.Column("attempt", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("reason", sa.Text(), nullable=False, server_default=""),
        sa.Column("switchable", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column(
            "backoff_seconds", sa.Float(), nullable=False, server_default="0"
        ),
        sa.Column("not_before", sa.DateTime(timezone=True), nullable=True),
        sa.Column("budget_remaining", sa.Integer(), nullable=True),
        sa.Column(
            "status", sa.String(length=16), nullable=False, server_default="pending"
        ),
        sa.Column("agent_id", sa.String(length=64), nullable=True),
        sa.Column(
            "served_capability", sa.String(length=64), nullable=False, server_default=""
        ),
        sa.Column("switched", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("new_run_id", sa.String(length=64), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("launched_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_agent_retry_intents_task_id", "agent_retry_intents", ["task_id"])
    op.create_index(
        "ix_agent_retry_intents_subtask_id", "agent_retry_intents", ["subtask_id"]
    )
    op.create_index(
        "ix_agent_retry_intents_result_id",
        "agent_retry_intents",
        ["result_id"],
        unique=True,
    )
    op.create_index(
        "ix_agent_retry_intents_source_run_id",
        "agent_retry_intents",
        ["source_run_id"],
    )
    op.create_index("ix_agent_retry_intents_status", "agent_retry_intents", ["status"])


def downgrade() -> None:
    """回滚重试意图表（Phase 1/2 的回执与 outbox 数据不受影响）。"""
    op.drop_index("ix_agent_retry_intents_status", table_name="agent_retry_intents")
    op.drop_index(
        "ix_agent_retry_intents_source_run_id", table_name="agent_retry_intents"
    )
    op.drop_index("ix_agent_retry_intents_result_id", table_name="agent_retry_intents")
    op.drop_index(
        "ix_agent_retry_intents_subtask_id", table_name="agent_retry_intents"
    )
    op.drop_index("ix_agent_retry_intents_task_id", table_name="agent_retry_intents")
    op.drop_table("agent_retry_intents")
