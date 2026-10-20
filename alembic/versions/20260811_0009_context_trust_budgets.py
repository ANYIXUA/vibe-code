"""添加工具结果可信度与任务预算记录。

修订 ID： 20260811_0009
上一版本： 20260809_0008
创建日期： 2026-08-11 00:09:00
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "20260811_0009"
down_revision: Union[str, None] = "20260809_0008"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# 添加工具结果可信度，以及按任务和调用记录的预算账本。
def upgrade() -> None:
    op.add_column(
        "codeagent_tool_calls",
        sa.Column("result_trust", sa.String(length=16), nullable=True),
    )
    op.create_index(
        "ix_codeagent_tool_calls_task_status_result_trust",
        "codeagent_tool_calls",
        ["task_id", "status", "result_trust"],
        unique=False,
    )
    op.create_table(
        "codeagent_budget_records",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("tenant_id", sa.String(length=100), nullable=False),
        sa.Column("task_id", sa.String(length=36), nullable=False),
        sa.Column("bucket_name", sa.String(length=100), nullable=False),
        sa.Column("tool_call_id", sa.String(length=36), nullable=True),
        sa.Column("unit", sa.String(length=16), nullable=False),
        sa.Column("amount", sa.Integer(), nullable=False),
        sa.Column("window_key", sa.String(length=100), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["task_id"],
            ["codeagent_tasks.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tool_call_id"],
            ["codeagent_tool_calls.id"],
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "task_id",
            "bucket_name",
            "window_key",
            "tool_call_id",
            name="uq_codeagent_budget_records_task_bucket_window_call",
        ),
    )
    op.create_index(
        "ix_codeagent_budget_records_task_bucket_created",
        "codeagent_budget_records",
        ["task_id", "bucket_name", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_codeagent_budget_records_task_id",
        "codeagent_budget_records",
        ["task_id"],
        unique=False,
    )
    op.create_index(
        "ix_codeagent_budget_records_tenant_id",
        "codeagent_budget_records",
        ["tenant_id"],
        unique=False,
    )


# 删除预算账本，并移除工具结果可信度及其索引。
def downgrade() -> None:
    op.drop_index(
        "ix_codeagent_budget_records_tenant_id",
        table_name="codeagent_budget_records",
    )
    op.drop_index(
        "ix_codeagent_budget_records_task_id",
        table_name="codeagent_budget_records",
    )
    op.drop_index(
        "ix_codeagent_budget_records_task_bucket_created",
        table_name="codeagent_budget_records",
    )
    op.drop_table("codeagent_budget_records")
    op.drop_index(
        "ix_codeagent_tool_calls_task_status_result_trust",
        table_name="codeagent_tool_calls",
    )
    op.drop_column("codeagent_tool_calls", "result_trust")
