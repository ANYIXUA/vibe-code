"""Persist the skill selected when a CodeAgent task is created."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB


revision = "20261119_0017"
down_revision = "20261118_0016"
branch_labels = None
depends_on = None


def upgrade():
    snapshot_type = sa.JSON(none_as_null=True).with_variant(
        JSONB(none_as_null=True), "postgresql",
    )
    op.add_column("codeagent_tasks", sa.Column("skill_snapshot", snapshot_type, nullable=True))


def downgrade():
    op.drop_column("codeagent_tasks", "skill_snapshot")
