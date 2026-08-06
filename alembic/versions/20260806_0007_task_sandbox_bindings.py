"""Persist parent task relationships and sandbox binding identities.

Revision ID: 20260806_0007
Revises: 20260716_0006
Create Date: 2026-08-06 00:07:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20260806_0007"
down_revision: Union[str, None] = "20260716_0006"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "codeagent_tasks",
        sa.Column("parent_task_id", sa.String(length=36), nullable=True),
    )
    op.create_foreign_key(
        "fk_codeagent_tasks_parent_task_id",
        "codeagent_tasks",
        "codeagent_tasks",
        ["parent_task_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_codeagent_tasks_parent_task_id",
        "codeagent_tasks",
        ["parent_task_id"],
    )
    op.add_column(
        "codeagent_tasks",
        sa.Column("sandbox_binding_id", sa.String(length=36), nullable=True),
    )
    op.execute(sa.text("UPDATE codeagent_tasks SET sandbox_binding_id = id"))
    op.alter_column(
        "codeagent_tasks",
        "sandbox_binding_id",
        existing_type=sa.String(length=36),
        nullable=False,
    )
    op.create_index(
        "ix_codeagent_tasks_sandbox_binding_id",
        "codeagent_tasks",
        ["sandbox_binding_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_codeagent_tasks_sandbox_binding_id", table_name="codeagent_tasks")
    op.drop_column("codeagent_tasks", "sandbox_binding_id")
    op.drop_index("ix_codeagent_tasks_parent_task_id", table_name="codeagent_tasks")
    op.drop_constraint(
        "fk_codeagent_tasks_parent_task_id",
        "codeagent_tasks",
        type_="foreignkey",
    )
    op.drop_column("codeagent_tasks", "parent_task_id")
