"""Store oversized tool results separately from inline observations."""
from alembic import op
import sqlalchemy as sa

revision = "20261113_0014"
down_revision = "20261103_0013"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("codeagent_tool_calls", sa.Column("archived_result", sa.Text(), nullable=True))


def downgrade():
    with op.batch_alter_table("codeagent_tool_calls") as batch:
        batch.drop_column("archived_result")
