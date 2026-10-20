"""使 CodeAgent 任务问题存储长度与 API 的 4000 字符约定一致。

修订 ID： 20260716_0006
上一版本： 20260716_0005
创建日期： 2026-07-16 00:06:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20260716_0006"
down_revision: Union[str, None] = "20260716_0005"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# 将任务问题字段扩展至与 API 一致的 4000 字符。
def upgrade() -> None:
    op.alter_column(
        "codeagent_tasks",
        "topic",
        existing_type=sa.String(length=300),
        type_=sa.String(length=4000),
        existing_nullable=False,
    )


# 将任务问题字段恢复为原来的 300 字符长度。
def downgrade() -> None:
    op.alter_column(
        "codeagent_tasks",
        "topic",
        existing_type=sa.String(length=4000),
        type_=sa.String(length=300),
        existing_nullable=False,
    )
