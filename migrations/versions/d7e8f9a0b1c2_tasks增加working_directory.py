"""tasks 增加 working_directory

Revision ID: d7e8f9a0b1c2
Revises: b5a1c2d3e4f5
Create Date: 2026-12-01 18:00:00.000000

B7 缺口 1：规划器可能从用户话里识别出工作目录（如「审查 /tmp/e2e_work/demo.py」
所在目录），调度器必须把它透传给下游 Agent，否则 claude 会在 $HOME 起跑，
读不到目标文件。该列可空：NULL = 沿用 Agent 自己配置/默认根目录。
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d7e8f9a0b1c2"
down_revision: str | Sequence[str] | None = "b5a1c2d3e4f5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        "tasks",
        sa.Column("working_directory", sa.String(length=1024), nullable=True),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("tasks", "working_directory")
