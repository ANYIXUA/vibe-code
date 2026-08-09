"""Add optimistic state versions to CodeAgent tasks.

Revision ID: 20260809_0008
Revises: 20260806_0007
Create Date: 2026-08-09 00:08:00
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "20260809_0008"
down_revision: Union[str, None] = "20260806_0007"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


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


def downgrade() -> None:
    op.drop_column("codeagent_tool_calls", "execution_claim_id")
    op.drop_column("codeagent_tasks", "execution_claim_id")
    op.drop_column("codeagent_tasks", "state_version")
