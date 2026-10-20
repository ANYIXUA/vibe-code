"""增加 CodeAgent 任务事件表。

修订 ID：20260601_0002
上一版本：20260527_0001
创建日期：2026-06-01 00:00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "20260601_0002"
down_revision: Union[str, None] = "20260527_0001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# 创建任务事件表，并为任务内事件序号建立唯一约束。
def upgrade() -> None:
    op.create_table(
        "codeagent_task_events",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("task_id", sa.String(length=36), nullable=False),
        sa.Column("session_id", sa.String(length=36), nullable=False),
        sa.Column("requested_by", sa.String(length=100), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("event", sa.String(length=100), nullable=False),
        sa.Column("stage", sa.String(length=100), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["task_id"], ["codeagent_tasks.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("task_id", "sequence", name="uq_codeagent_task_events_task_sequence"),
    )
    op.create_index("ix_codeagent_task_events_task_sequence", "codeagent_task_events", ["task_id", "sequence"], unique=False)
    op.create_index("ix_codeagent_task_events_task_created", "codeagent_task_events", ["task_id", "created_at"], unique=False)
    op.create_index("ix_codeagent_task_events_user_created", "codeagent_task_events", ["requested_by", "created_at"], unique=False)
    op.create_index(op.f("ix_codeagent_task_events_task_id"), "codeagent_task_events", ["task_id"], unique=False)
    op.create_index(op.f("ix_codeagent_task_events_session_id"), "codeagent_task_events", ["session_id"], unique=False)
    op.create_index(op.f("ix_codeagent_task_events_requested_by"), "codeagent_task_events", ["requested_by"], unique=False)
    op.create_index(op.f("ix_codeagent_task_events_event"), "codeagent_task_events", ["event"], unique=False)
    op.create_index(op.f("ix_codeagent_task_events_stage"), "codeagent_task_events", ["stage"], unique=False)
    op.create_index(op.f("ix_codeagent_task_events_created_at"), "codeagent_task_events", ["created_at"], unique=False)


# 删除任务事件表及其检索索引。
def downgrade() -> None:
    op.drop_index(op.f("ix_codeagent_task_events_created_at"), table_name="codeagent_task_events")
    op.drop_index(op.f("ix_codeagent_task_events_stage"), table_name="codeagent_task_events")
    op.drop_index(op.f("ix_codeagent_task_events_event"), table_name="codeagent_task_events")
    op.drop_index(op.f("ix_codeagent_task_events_requested_by"), table_name="codeagent_task_events")
    op.drop_index(op.f("ix_codeagent_task_events_session_id"), table_name="codeagent_task_events")
    op.drop_index(op.f("ix_codeagent_task_events_task_id"), table_name="codeagent_task_events")
    op.drop_index("ix_codeagent_task_events_user_created", table_name="codeagent_task_events")
    op.drop_index("ix_codeagent_task_events_task_created", table_name="codeagent_task_events")
    op.drop_index("ix_codeagent_task_events_task_sequence", table_name="codeagent_task_events")
    op.drop_table("codeagent_task_events")
