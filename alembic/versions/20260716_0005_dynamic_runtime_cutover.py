"""Set the dynamic Agent Runtime as the default for new tasks.

Revision ID: 20260716_0005
Revises: 20260711_0004
Create Date: 2026-07-16 00:05:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20260716_0005"
down_revision: Union[str, None] = "20260711_0004"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Existing rows stay pinned to their original runtime_version. Operators
    # must drain legacy in-flight tasks before deploying the code cutover.
    op.alter_column(
        "codeagent_tasks",
        "runtime_version",
        existing_type=sa.String(length=80),
        existing_nullable=False,
        server_default="dynamic-agent-v1",
    )


def downgrade() -> None:
    op.alter_column(
        "codeagent_tasks",
        "runtime_version",
        existing_type=sa.String(length=80),
        existing_nullable=False,
        server_default="planner-executor-v1",
    )
