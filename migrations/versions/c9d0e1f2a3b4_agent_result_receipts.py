"""Agent 终态结果云端 Inbox：AgentRun 下发设备列 + agent_result_receipts 表。

Revision ID: c9d0e1f2a3b4
Revises: b8c9d0e1f2a3
Create Date: 2026-12-22
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "c9d0e1f2a3b4"
down_revision = "b8c9d0e1f2a3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """agent_runs 记录下发设备；新增终态结果持久化回执表。"""
    op.add_column(
        "agent_runs",
        sa.Column("device_id", sa.String(length=64), nullable=True),
    )
    op.create_table(
        "agent_result_receipts",
        sa.Column("result_id", sa.String(length=64), primary_key=True),
        sa.Column("run_id", sa.String(length=64), nullable=False),
        sa.Column("task_id", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("subtask_id", sa.String(length=64), nullable=True),
        sa.Column("agent_id", sa.String(length=64), nullable=True),
        sa.Column("device_id", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("message_type", sa.String(length=32), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "duplicate_count",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
        sa.Column("last_duplicate_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("acked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reconciled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reconcile_error", sa.Text(), nullable=True),
    )
    op.create_index(
        "ix_agent_result_receipts_run_id",
        "agent_result_receipts",
        ["run_id"],
        unique=True,
    )
    op.create_index(
        "ix_agent_result_receipts_task_id",
        "agent_result_receipts",
        ["task_id"],
    )


def downgrade() -> None:
    """回滚回执表与 agent_runs.device_id。"""
    op.drop_index("ix_agent_result_receipts_task_id", table_name="agent_result_receipts")
    op.drop_index("ix_agent_result_receipts_run_id", table_name="agent_result_receipts")
    op.drop_table("agent_result_receipts")
    op.drop_column("agent_runs", "device_id")
