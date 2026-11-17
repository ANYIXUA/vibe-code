"""Store attachment ownership, processing state and task-specific model consent."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261114_0015"
down_revision = "20261113_0014"
branch_labels = None
depends_on = None


def upgrade():
    json_type = sa.JSON().with_variant(JSONB, "postgresql")
    op.add_column("codeagent_model_calls", sa.Column("attachment_request", sa.JSON(), nullable=True))
    op.create_table("codeagent_attachment_capacity", sa.Column("id", sa.Integer(), primary_key=True))
    op.create_table(
        "codeagent_attachments",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(100), nullable=False),
        sa.Column("owner_username", sa.String(100), nullable=False),
        sa.Column("session_id", sa.String(36)),
        sa.Column("filename", sa.String(255), nullable=False),
        sa.Column("detected_type", sa.String(12), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_codeagent_attachment_owner", "codeagent_attachments", ["tenant_id", "owner_username"])
    op.create_index("ix_codeagent_attachments_expires_at", "codeagent_attachments", ["expires_at"])
    op.create_table(
        "codeagent_attachment_tasks",
        sa.Column("task_id", sa.String(36), sa.ForeignKey("codeagent_tasks.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("file_id", sa.String(36), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("consent", json_type),
        sa.Column("deadline_at", sa.DateTime(timezone=True)),
        sa.Column("state", json_type, nullable=False),
        sa.Column("result", json_type),
    )
    op.create_index("ix_codeagent_attachment_tasks_file_id", "codeagent_attachment_tasks", ["file_id"])


def downgrade():
    op.drop_table("codeagent_attachment_tasks")
    op.drop_table("codeagent_attachments")
    op.drop_table("codeagent_attachment_capacity")
    with op.batch_alter_table("codeagent_model_calls") as batch:
        batch.drop_column("attachment_request")
