"""Persist account repository settings, mutation receipts and task snapshots."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261204_0018"
down_revision = "20261119_0017"
branch_labels = None
depends_on = None


def owner_columns():
    return (
        sa.Column("tenant_id", sa.String(100), nullable=False),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("user_accounts.id", ondelete="CASCADE"), nullable=False),
    )


def upgrade():
    op.add_column("codeagent_tasks", sa.Column("repository_reading", sa.Boolean(), nullable=False,
                                              server_default=sa.false()))
    op.create_table("codeagent_repository_settings", *owner_columns(),
                    sa.Column("repository_url", sa.String(250)),
                    sa.Column("version", sa.Integer(), nullable=False),
                    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
                    sa.PrimaryKeyConstraint("tenant_id", "user_id"))
    op.create_table("codeagent_repository_operations", *owner_columns(),
                    sa.Column("operation_id", sa.String(100), nullable=False),
                    sa.Column("request_hash", sa.String(64), nullable=False),
                    sa.Column("version", sa.Integer(), nullable=False),
                    sa.Column("task_id", sa.String(36), sa.ForeignKey("codeagent_tasks.id", ondelete="SET NULL")),
                    sa.PrimaryKeyConstraint("tenant_id", "user_id", "operation_id"))
    op.create_table("codeagent_repository_bindings", *owner_columns(),
                    sa.Column("task_id", sa.String(36), sa.ForeignKey("codeagent_tasks.id", ondelete="CASCADE"),
                              primary_key=True),
                    sa.Column("repository_id", sa.String(64), nullable=False),
                    sa.Column("repository_url", sa.String(250), nullable=False),
                    sa.Column("setting_version", sa.Integer(), nullable=False),
                    sa.Column("resolved_commit", sa.String(40)),
                    sa.Column("saved_notice", sa.String(350)),
                    sa.Column("continuation", JSONB(none_as_null=True)))


def downgrade():
    op.drop_table("codeagent_repository_bindings")
    op.drop_table("codeagent_repository_operations")
    op.drop_table("codeagent_repository_settings")
    op.drop_column("codeagent_tasks", "repository_reading")
