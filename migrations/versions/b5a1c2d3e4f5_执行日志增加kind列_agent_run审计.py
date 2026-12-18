"""执行日志增加 kind 列（agent_run 审计）

Revision ID: b5a1c2d3e4f5
Revises: 3c9b7d1e5a42
Create Date: 2026-12-01 12:00:00.000000

B5 安全与可靠性：每次 AgentRun 结束都要写一条可追溯的审计日志。
旧表没有 kind 字段，这里补一列；老数据统一标成 "log"，
新增 NOT NULL 列带 server_default，避免老库 upgrade 失败。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b5a1c2d3e4f5"
down_revision: str | Sequence[str] | None = "3c9b7d1e5a42"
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
    if not _column_exists("execution_logs", "kind"):
            op.add_column(
                "execution_logs",
                sa.Column("kind", sa.String(length=32), nullable=False, server_default="log"),
            )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("execution_logs", "kind")
