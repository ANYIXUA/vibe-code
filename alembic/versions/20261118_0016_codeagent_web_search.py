"""Persist a task's explicit public web search selection."""

from alembic import op
import sqlalchemy as sa


revision = "20261118_0016"
down_revision = "20261114_0015"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("codeagent_tasks", sa.Column("web_search", sa.Boolean(), nullable=True))


def downgrade():
    op.drop_column("codeagent_tasks", "web_search")
