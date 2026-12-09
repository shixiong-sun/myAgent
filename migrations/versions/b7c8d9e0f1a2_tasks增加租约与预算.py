"""tasks 增加无人值守调度所需的租约与预算列

Revision ID: b7c8d9e0f1a2
Revises: f6a7b8c9d0e1
Create Date: 2026-12-10 01:40:00.000000

阶段 3/4/7：任务级执行所有权与预算。
- lease_owner / lease_expires_at：哪个副本拥有该任务的调度权、租约何时过期。
  主副本的恢复轮询器只接管「租约过期或为空」的任务，多副本下不重复执行。
- retry_count：任务累计重试次数，配合 settings 的最大重试上限终止无限重试。
- heartbeat_at：调度器每轮推进刷新，恢复轮询器据此判断「还有没有人推进」。

全部可空 / 有 server_default，老库里的历史任务行不需要回填。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b7c8d9e0f1a2"
down_revision: str | Sequence[str] | None = "f6a7b8c9d0e1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "tasks", sa.Column("lease_owner", sa.String(length=128), nullable=True)
    )
    op.add_column(
        "tasks", sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "tasks",
        sa.Column("retry_count", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "tasks", sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("tasks", "heartbeat_at")
    op.drop_column("tasks", "retry_count")
    op.drop_column("tasks", "lease_expires_at")
    op.drop_column("tasks", "lease_owner")
