"""instance_locks：多副本选主租约（去掉「单副本假设」）

Revision ID: a1b2c3d4e5f6
Revises: c3e4f5a6b7c8
Create Date: 2026-12-05 10:00:00.000000

手写迁移，不用 autogenerate：
    autogenerate 会顺带把 SQLite 与 PostgreSQL 的类型差异、索引命名一起生成，
    让人误以为改了很多东西。这次只加一张表 + 一个索引，写清楚更好审。

主键就是锁名（一个库可以放多把锁），租约到期靠 ``expires_at`` 判断，
抢主是一次条件 UPDATE（见 ``src/agent/services/instance_lock.py``），
所以这一列必须有索引：抢主语句每一轮都拿它做过滤条件。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a1b2c3d4e5f6"
down_revision: str | Sequence[str] | None = "c3e4f5a6b7c8"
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
    if not _table_exists("instance_locks"):
            op.create_table(
                "instance_locks",
                sa.Column("name", sa.String(length=64), nullable=False),
                sa.Column("holder", sa.String(length=128), nullable=False),
                sa.Column("acquired_at", sa.DateTime(timezone=True), nullable=False),
                sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=False),
                sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
                sa.Column("fence", sa.BigInteger(), nullable=False),
                sa.PrimaryKeyConstraint("name"),
            )
    if not _index_exists("instance_locks", "ix_instance_locks_expires_at"):
            op.create_index(
                op.f("ix_instance_locks_expires_at"),
                "instance_locks",
                ["expires_at"],
                unique=False,
            )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f("ix_instance_locks_expires_at"), table_name="instance_locks")
    op.drop_table("instance_locks")
