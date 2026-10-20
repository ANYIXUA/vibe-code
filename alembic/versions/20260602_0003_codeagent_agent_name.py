"""增加 CodeAgent 任务 Agent 配置字段。

修订 ID：20260602_0003
上一版本：20260601_0002
创建日期：2026-06-02 00:00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20260602_0003"
down_revision: Union[str, None] = "20260601_0002"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# 为任务添加 Agent 名称，存量任务使用通用 Agent。
def upgrade() -> None:
    op.add_column(
        "codeagent_tasks",
        sa.Column("agent_name", sa.String(length=80), nullable=False, server_default="general"),
    )
    op.create_index(op.f("ix_codeagent_tasks_agent_name"), "codeagent_tasks", ["agent_name"], unique=False)


# 移除任务的 Agent 名称字段及索引。
def downgrade() -> None:
    op.drop_index(op.f("ix_codeagent_tasks_agent_name"), table_name="codeagent_tasks")
    op.drop_column("codeagent_tasks", "agent_name")
