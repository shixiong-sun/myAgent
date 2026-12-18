"""多 Agent 调度：注册表 / 子任务 / 运行记录

Revision ID: 3c9b7d1e5a42
Revises: eee54ffe0404
Create Date: 2026-12-01 10:00:00.000000

B1 只新增表与列，不动旧表结构：
    新路径（agents 模式）用 agents / subtasks / agent_runs；
    旧路径（local 模式）继续用 task_steps，一行都不改。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "3c9b7d1e5a42"
down_revision: str | Sequence[str] | None = "eee54ffe0404"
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
    """Upgrade schema."""
    if not _table_exists("agents"):
            op.create_table(
                "agents",
                sa.Column("id", sa.String(length=64), nullable=False),
                sa.Column("name", sa.String(length=100), nullable=False),
                sa.Column("adapter_type", sa.String(length=16), nullable=False),
                sa.Column("capabilities", sa.JSON(), nullable=False),
                sa.Column("config", sa.JSON(), nullable=False),
                sa.Column("enabled", sa.Boolean(), nullable=False),
                sa.Column("status", sa.String(length=16), nullable=False),
                sa.Column("max_concurrency", sa.Integer(), nullable=False),
                sa.Column("timeout_seconds", sa.Integer(), nullable=False),
                sa.Column("last_health_at", sa.DateTime(timezone=True), nullable=True),
                sa.Column("last_error", sa.Text(), nullable=True),
                sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
                sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
                sa.PrimaryKeyConstraint("id"),
            )
    if not _index_exists("agents", "ix_agents_status"):
            op.create_index(op.f("ix_agents_status"), "agents", ["status"], unique=False)

    if not _table_exists("subtasks"):
            op.create_table(
                "subtasks",
                sa.Column("id", sa.String(length=64), nullable=False),
                sa.Column("task_id", sa.String(length=64), nullable=False),
                sa.Column("seq", sa.Integer(), nullable=False),
                sa.Column("title", sa.String(length=200), nullable=False),
                sa.Column("description", sa.Text(), nullable=False),
                sa.Column("capability", sa.String(length=64), nullable=False),
                sa.Column("dependencies", sa.JSON(), nullable=False),
                sa.Column("requires_approval", sa.Boolean(), nullable=False),
                sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
                sa.Column("assigned_agent_id", sa.String(length=64), nullable=True),
                sa.Column("status", sa.String(length=16), nullable=False),
                sa.Column("result", sa.Text(), nullable=True),
                sa.Column("error", sa.Text(), nullable=True),
                sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
                sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
                sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
                sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
                sa.ForeignKeyConstraint(["task_id"], ["tasks.id"]),
                sa.PrimaryKeyConstraint("id"),
                sa.UniqueConstraint("task_id", "seq", name="uq_subtask_seq"),
            )
    if not _index_exists("subtasks", "ix_subtasks_task_id"):
            op.create_index(op.f("ix_subtasks_task_id"), "subtasks", ["task_id"], unique=False)
    if not _index_exists("subtasks", "ix_subtasks_status"):
            op.create_index(op.f("ix_subtasks_status"), "subtasks", ["status"], unique=False)

    if not _table_exists("agent_runs"):
            op.create_table(
                "agent_runs",
                sa.Column("id", sa.String(length=64), nullable=False),
                sa.Column("task_id", sa.String(length=64), nullable=False),
                sa.Column("subtask_id", sa.String(length=64), nullable=False),
                sa.Column("agent_id", sa.String(length=64), nullable=False),
                sa.Column("external_run_id", sa.String(length=128), nullable=True),
                sa.Column("attempt", sa.Integer(), nullable=False),
                sa.Column("status", sa.String(length=16), nullable=False),
                sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
                sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
                sa.Column("exit_code", sa.Integer(), nullable=True),
                sa.Column("output", sa.Text(), nullable=True),
                sa.Column("error", sa.Text(), nullable=True),
                sa.Column("meta", sa.JSON(), nullable=False),
                sa.Column("idempotency_key", sa.String(length=160), nullable=True),
                sa.ForeignKeyConstraint(["task_id"], ["tasks.id"]),
                sa.ForeignKeyConstraint(["subtask_id"], ["subtasks.id"]),
                sa.ForeignKeyConstraint(["agent_id"], ["agents.id"]),
                sa.PrimaryKeyConstraint("id"),
                sa.UniqueConstraint("idempotency_key", name="uq_agent_run_idempotency_key"),
            )
    if not _index_exists("agent_runs", "ix_agent_runs_task_id"):
            op.create_index(op.f("ix_agent_runs_task_id"), "agent_runs", ["task_id"], unique=False)
    if not _index_exists("agent_runs", "ix_agent_runs_subtask_id"):
            op.create_index(
                op.f("ix_agent_runs_subtask_id"), "agent_runs", ["subtask_id"], unique=False
            )
    if not _index_exists("agent_runs", "ix_agent_runs_agent_id"):
            op.create_index(op.f("ix_agent_runs_agent_id"), "agent_runs", ["agent_id"], unique=False)
    if not _index_exists("agent_runs", "ix_agent_runs_status"):
            op.create_index(op.f("ix_agent_runs_status"), "agent_runs", ["status"], unique=False)

    # 老库里已有任务：NOT NULL 新列必须给 server_default，否则 upgrade 直接失败
    if not _column_exists("tasks", "orchestrator_mode"):
            op.add_column(
                "tasks",
                sa.Column(
                    "orchestrator_mode",
                    sa.String(length=16),
                    nullable=False,
                    server_default="agents",
                ),
            )
    if not _column_exists("tasks", "aggregate"):
            op.add_column("tasks", sa.Column("aggregate", sa.JSON(), nullable=True))
    if not _column_exists("tasks", "result_summary"):
            op.add_column("tasks", sa.Column("result_summary", sa.Text(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("tasks", "result_summary")
    op.drop_column("tasks", "aggregate")
    op.drop_column("tasks", "orchestrator_mode")

    op.drop_index(op.f("ix_agent_runs_status"), table_name="agent_runs")
    op.drop_index(op.f("ix_agent_runs_agent_id"), table_name="agent_runs")
    op.drop_index(op.f("ix_agent_runs_subtask_id"), table_name="agent_runs")
    op.drop_index(op.f("ix_agent_runs_task_id"), table_name="agent_runs")
    op.drop_table("agent_runs")

    op.drop_index(op.f("ix_subtasks_status"), table_name="subtasks")
    op.drop_index(op.f("ix_subtasks_task_id"), table_name="subtasks")
    op.drop_table("subtasks")

    op.drop_index(op.f("ix_agents_status"), table_name="agents")
    op.drop_table("agents")
