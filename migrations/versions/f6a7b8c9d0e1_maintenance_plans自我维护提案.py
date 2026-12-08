"""阶段 8：自我维护提案表（maintenance_plans）。

Revision ID: f6a7b8c9d0e1
Revises: e5f6a7b8c9d0
Create Date: 2026-12-09

只新增一张表，不动任何既有表/列，回滚安全。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "f6a7b8c9d0e1"
down_revision = "e5f6a7b8c9d0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """建 maintenance_plans 表。"""
    op.create_table(
        "maintenance_plans",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="proposed"),
        sa.Column("title", sa.String(200), nullable=False, server_default=""),
        sa.Column("branch", sa.String(120), nullable=False, server_default=""),
        sa.Column("risk_level", sa.String(16), nullable=False, server_default="low"),
        sa.Column("findings", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("plan", sa.JSON(), nullable=False, server_default="{}"),
        sa.Column("report", sa.Text(), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_maintenance_plans_status", "maintenance_plans", ["status"])


def downgrade() -> None:
    """删表（只删本阶段新增的表）。"""
    op.drop_index("ix_maintenance_plans_status", table_name="maintenance_plans")
    op.drop_table("maintenance_plans")
