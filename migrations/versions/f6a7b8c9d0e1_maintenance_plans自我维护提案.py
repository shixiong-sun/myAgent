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
    """建 maintenance_plans 表。"""
    if not _table_exists("maintenance_plans"):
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
    if not _index_exists("maintenance_plans", "ix_maintenance_plans_status"):
            op.create_index("ix_maintenance_plans_status", "maintenance_plans", ["status"])


def downgrade() -> None:
    """删表（只删本阶段新增的表）。"""
    op.drop_index("ix_maintenance_plans_status", table_name="maintenance_plans")
    op.drop_table("maintenance_plans")
