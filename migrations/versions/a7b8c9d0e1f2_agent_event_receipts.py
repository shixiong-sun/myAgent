"""为 Agent Host 日志增加幂等事件 ID。

Revision ID: a7b8c9d0e1f2
Revises: f6a7b8c9d0e1
"""

import sqlalchemy as sa
from alembic import op

revision = "a7b8c9d0e1f2"
down_revision = "f6a7b8c9d0e1"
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
    """为 execution_logs 增加事件 ID 及唯一索引。"""
    if not _column_exists("execution_logs", "event_id"):
        op.add_column("execution_logs", sa.Column("event_id", sa.String(length=64), nullable=True))
    if not _index_exists("execution_logs", "ix_execution_logs_event_id"):
        op.create_index(
            "ix_execution_logs_event_id", "execution_logs", ["event_id"], unique=True
        )


def downgrade() -> None:
    """移除事件 ID 索引和字段。"""
    if _index_exists("execution_logs", "ix_execution_logs_event_id"):
        op.drop_index("ix_execution_logs_event_id", table_name="execution_logs")
    if _column_exists("execution_logs", "event_id"):
        op.drop_column("execution_logs", "event_id")
