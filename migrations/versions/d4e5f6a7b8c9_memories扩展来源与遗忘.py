"""memories 扩展来源 / 置信度 / 遗忘时间（阶段 4）

Revision ID: d4e5f6a7b8c9
Revises: c3d4e5f6a7b8
Create Date: 2026-12-09 03:00:00.000000

四列都有 server_default，老记忆行升级后 source='explicit'、confidence=1.0，
保持原有行为；downgrade 只删这四列，不碰任何记忆数据。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d4e5f6a7b8c9"
down_revision: str | Sequence[str] | None = "c3d4e5f6a7b8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ADDED_COLUMNS: tuple[tuple[str, sa.types.TypeEngine, str], ...] = (
    ("source", sa.String(length=32), "'explicit'"),
    ("confidence", sa.Float(), "1.0"),
    ("expires_at", sa.DateTime(timezone=True), "NULL"),
    ("last_confirmed_at", sa.DateTime(timezone=True), "NULL"),
)


def upgrade() -> None:
    """给 memories 表加四列。"""
    for name, column_type, default in _ADDED_COLUMNS:
        nullable = default == "NULL"
        op.add_column(
            "memories",
            sa.Column(
                name,
                column_type,
                nullable=nullable,
                server_default=None if nullable else sa.text(default),
            ),
        )


def downgrade() -> None:
    """只删本迁移加的四列。"""
    for name, _, _ in reversed(_ADDED_COLUMNS):
        op.drop_column("memories", name)
