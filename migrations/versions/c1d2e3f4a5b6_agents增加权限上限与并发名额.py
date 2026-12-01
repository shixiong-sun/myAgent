"""agents 增加权限上限与并发名额计数

Revision ID: c1d2e3f4a5b6
Revises: d7e8f9a0b1c2
Create Date: 2026-12-01 21:00:00.000000

批次 2 的两处硬要求：
    1. permission_ceiling：Agent 自身的权限上限，参与 allow_writes/allow_bash 计算，
       防止「能力降级到 general_task」时把写文件/跑命令的权限顺手扩出去；
    2. active_runs：数据库级并发名额（条件 UPDATE 抢占），
       取代「先 count 再插入」那种会被并发穿透的写法。
两列都带 server_default，老库 upgrade 不会失败；老数据 ceiling 为空对象
（= 什么都不许），active_runs 为 0。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c1d2e3f4a5b6"
down_revision: str | Sequence[str] | None = "d7e8f9a0b1c2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "agents",
        sa.Column(
            "permission_ceiling",
            sa.JSON(),
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
    )
    op.add_column(
        "agents",
        sa.Column(
            "active_runs",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("agents", "active_runs")
    op.drop_column("agents", "permission_ceiling")
