"""execution_logs 增加事件定位列（subtask_id / agent_id）

Revision ID: c3e4f5a6b7c8
Revises: c1d2e3f4a5b6
Create Date: 2026-12-01 22:30:00.000000

批次 3：SSE 事件持久化。事件复用 execution_logs 落库，
需要能回答「这条进度属于哪个子任务、哪个 Agent」，否则回放出来的历史
在界面上只能显示一串没有归属的文字。
两列都允许 NULL：老的日志行本来就没有这个信息。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c3e4f5a6b7c8"
down_revision: str | Sequence[str] | None = "c1d2e3f4a5b6"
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
    if not _column_exists("execution_logs", "subtask_id"):
            op.add_column(
                "execution_logs", sa.Column("subtask_id", sa.String(length=64), nullable=True)
            )
    if not _column_exists("execution_logs", "agent_id"):
            op.add_column(
                "execution_logs", sa.Column("agent_id", sa.String(length=64), nullable=True)
            )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("execution_logs", "agent_id")
    op.drop_column("execution_logs", "subtask_id")
