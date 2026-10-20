"""将动态 Agent 运行时设为新任务的默认运行时。

修订 ID： 20260716_0005
上一版本： 20260711_0004
创建日期： 2026-07-16 00:05:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20260716_0005"
down_revision: Union[str, None] = "20260711_0004"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# 将新任务的默认运行时切换为动态 Agent。
def upgrade() -> None:
    # 存量任务继续使用原有 runtime_version。
    # 部署运行时代码切换前，运维人员必须排空仍在执行的旧版任务。
    op.alter_column(
        "codeagent_tasks",
        "runtime_version",
        existing_type=sa.String(length=80),
        existing_nullable=False,
        server_default="dynamic-agent-v1",
    )


# 将新任务的默认运行时恢复为旧版规划执行流程。
def downgrade() -> None:
    op.alter_column(
        "codeagent_tasks",
        "runtime_version",
        existing_type=sa.String(length=80),
        existing_nullable=False,
        server_default="planner-executor-v1",
    )
