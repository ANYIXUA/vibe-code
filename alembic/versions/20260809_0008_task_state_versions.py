"""为 CodeAgent 任务添加用于乐观并发控制的状态版本。

修订 ID： 20260809_0008
上一版本： 20260806_0007
创建日期： 2026-08-09 00:08:00
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "20260809_0008"
down_revision: Union[str, None] = "20260806_0007"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# 回填任务状态版本，并添加任务与工具调用的执行权标识。
def upgrade() -> None:
    op.add_column(
        "codeagent_tasks",
        sa.Column("state_version", sa.Integer(), nullable=True),
    )
    op.execute(
        sa.text(
            "UPDATE codeagent_tasks SET state_version = 0 "
            "WHERE state_version IS NULL"
        )
    )
    op.alter_column(
        "codeagent_tasks",
        "state_version",
        existing_type=sa.Integer(),
        nullable=False,
        server_default=sa.text("0"),
    )
    op.add_column(
        "codeagent_tasks",
        sa.Column("execution_claim_id", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "codeagent_tool_calls",
        sa.Column("execution_claim_id", sa.String(length=64), nullable=True),
    )


# 移除执行权标识和任务状态版本字段。
def downgrade() -> None:
    op.drop_column("codeagent_tool_calls", "execution_claim_id")
    op.drop_column("codeagent_tasks", "execution_claim_id")
    op.drop_column("codeagent_tasks", "state_version")
