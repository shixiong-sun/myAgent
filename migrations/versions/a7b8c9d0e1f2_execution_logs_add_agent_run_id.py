"""给 execution_logs 增加 run_id，关联到单次 Agent 执行。

Revision ID: a7b8c9d0e1f2
Revises: f6a7b8c9d0e1
Create Date: 2026-12-21
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "a7b8c9d0e1f2"
down_revision = "b7c8d9e0f1a2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """新增可空 run_id 与索引，兼容历史日志。"""
    op.add_column(
        "execution_logs",
        sa.Column("run_id", sa.String(length=64), nullable=True),
    )
    op.create_index(
        "ix_execution_logs_run_id", "execution_logs", ["run_id"], unique=False
    )


def downgrade() -> None:
    """只回滚本迁移新增的索引与列。"""
    op.drop_index("ix_execution_logs_run_id", table_name="execution_logs")
    op.drop_column("execution_logs", "run_id")
