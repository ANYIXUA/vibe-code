"""Persist trusted tool observation outcomes separately from business results."""
from alembic import op
import sqlalchemy as sa

revision = "20261103_0013"
down_revision = "20261103_0012"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("codeagent_tool_calls", sa.Column("observation_status", sa.String(32), nullable=True))
    op.add_column("codeagent_tool_calls", sa.Column("observation_error_code", sa.Text(), nullable=True))


def downgrade():
    with op.batch_alter_table("codeagent_tool_calls") as batch:
        batch.drop_column("observation_error_code")
        batch.drop_column("observation_status")
