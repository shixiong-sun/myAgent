"""devices 扩展系统信息 / Agent 列表 / 权限上限 / 工作区能力 / 运行快照（阶段 3）

Revision ID: c3d4e5f6a7b8
Revises: b2c3d4e5f6a7
Create Date: 2026-12-09 02:00:00.000000

五列全部有 server_default，老库里已有设备行可直接升级；downgrade 只删这五列，
不碰任何旧列与历史数据。在线状态仍以 registry 内存表为准，这里只存资料。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c3d4e5f6a7b8"
down_revision: str | Sequence[str] | None = "b2c3d4e5f6a7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ADDED_COLUMNS: tuple[tuple[str, sa.types.TypeEngine, str], ...] = (
    ("system_info", sa.JSON(), "'{}'"),
    ("agent_ids", sa.JSON(), "'[]'"),
    ("permission_ceiling", sa.JSON(), "'{}'"),
    ("supports_workspaces", sa.Boolean(), "false"),
    ("active_runs", sa.JSON(), "'[]'"),
)


def upgrade() -> None:
    """给 devices 表加五列（幂等安全：Alembic 保证只跑一次）。"""
    for name, column_type, default in _ADDED_COLUMNS:
        op.add_column(
            "devices",
            sa.Column(name, column_type, nullable=False, server_default=sa.text(default)),
        )


def downgrade() -> None:
    """只删本迁移加的五列。"""
    for name, _, _ in reversed(_ADDED_COLUMNS):
        op.drop_column("devices", name)
