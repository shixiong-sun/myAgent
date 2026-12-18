"""automations / automation_runs：主动自动化（阶段 5）

Revision ID: e5f6a7b8c9d0
Revises: d4e5f6a7b8c9
Create Date: 2026-12-09 04:00:00.000000

两张新表，不碰任何旧表旧列；downgrade 只删这两张表。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e5f6a7b8c9d0"
down_revision: str | Sequence[str] | None = "d4e5f6a7b8c9"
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
    """建自动化规则与触发记录表。"""
    if not _table_exists("automations"):
            op.create_table(
                "automations",
                sa.Column("id", sa.String(length=64), nullable=False),
                sa.Column("name", sa.String(length=128), nullable=False),
                sa.Column("trigger_type", sa.String(length=16), nullable=False),
                sa.Column("enabled", sa.Boolean(), nullable=False),
                sa.Column("interval_seconds", sa.Integer(), nullable=True),
                sa.Column("webhook_secret", sa.String(length=256), nullable=True),
                sa.Column("action", sa.String(length=16), nullable=False),
                sa.Column("action_prompt", sa.Text(), nullable=False),
                sa.Column("event_filter", sa.String(length=256), nullable=False),
                sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
                sa.Column("next_run_at", sa.DateTime(timezone=True), nullable=True),
                sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
                sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
                sa.PrimaryKeyConstraint("id"),
            )
    for column in ("trigger_type", "next_run_at"):
        if not _index_exists("automations", f"ix_automations_{column}"):
                    op.create_index(
                        op.f(f"ix_automations_{column}"), "automations", [column], unique=False
                    )

    if not _table_exists("automation_runs"):
            op.create_table(
                "automation_runs",
                sa.Column("id", sa.String(length=64), nullable=False),
                sa.Column("automation_id", sa.String(length=64), nullable=False),
                sa.Column("trigger", sa.String(length=16), nullable=False),
                sa.Column("event", sa.String(length=64), nullable=False),
                sa.Column("status", sa.String(length=16), nullable=False),
                sa.Column("result", sa.JSON(), nullable=False),
                sa.Column("created_task_id", sa.String(length=64), nullable=True),
                sa.Column("error", sa.Text(), nullable=True),
                sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
                sa.ForeignKeyConstraint(["automation_id"], ["automations.id"]),
                sa.PrimaryKeyConstraint("id"),
            )
    for column in ("automation_id", "status"):
        if not _index_exists("automation_runs", f"ix_automation_runs_{column}"):
                    op.create_index(
                        op.f(f"ix_automation_runs_{column}"), "automation_runs", [column], unique=False
                    )


def downgrade() -> None:
    """只删本迁移建的两张表。"""
    for column in ("automation_id", "status"):
        op.drop_index(op.f(f"ix_automation_runs_{column}"), table_name="automation_runs")
    op.drop_table("automation_runs")
    for column in ("trigger_type", "next_run_at"):
        op.drop_index(op.f(f"ix_automations_{column}"), table_name="automations")
    op.drop_table("automations")
