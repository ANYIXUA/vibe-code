"""Align CodeAgent task query storage with the 4000-character API contract.

Revision ID: 20260716_0006
Revises: 20260716_0005
Create Date: 2026-07-16 00:06:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20260716_0006"
down_revision: Union[str, None] = "20260716_0005"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column(
        "codeagent_tasks",
        "topic",
        existing_type=sa.String(length=300),
        type_=sa.String(length=4000),
        existing_nullable=False,
    )


def downgrade() -> None:
    op.alter_column(
        "codeagent_tasks",
        "topic",
        existing_type=sa.String(length=4000),
        type_=sa.String(length=300),
        existing_nullable=False,
    )
