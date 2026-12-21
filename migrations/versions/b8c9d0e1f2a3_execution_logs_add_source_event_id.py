"""给执行日志增加来源事件 ID，支持 Agent 离线日志补传去重。

Revision ID: b8c9d0e1f2a3
Revises: a7b8c9d0e1f2
Create Date: 2026-12-21
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "b8c9d0e1f2a3"
down_revision = "a7b8c9d0e1f2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """新增可空 source_event_id 与唯一索引，兼容旧日志。"""
    op.add_column(
        "execution_logs",
        sa.Column("source_event_id", sa.String(length=64), nullable=True),
    )
    op.create_index(
        "ix_execution_logs_source_event_id",
        "execution_logs",
        ["source_event_id"],
        unique=True,
    )


def downgrade() -> None:
    """回滚本迁移新增的索引与列。"""
    op.drop_index("ix_execution_logs_source_event_id", table_name="execution_logs")
    op.drop_column("execution_logs", "source_event_id")
