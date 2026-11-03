"""记住用户提问中的客户名和项目名。"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261103_0012"
down_revision = "20261014_0011"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("codeagent_user_entity_memories",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(100), nullable=False),
        sa.Column("requested_by", sa.String(100), nullable=False),
        sa.Column("entity_type", sa.String(16), nullable=False),
        sa.Column("entity_name", sa.String(80), nullable=False),
        sa.Column("normalized_name", sa.String(80), nullable=False),
        sa.Column("permission_tags", sa.JSON().with_variant(JSONB, "postgresql"), nullable=False),
        sa.Column("permission_scope_key", sa.String(64), nullable=False),
        sa.Column("source_task_id", sa.String(36), sa.ForeignKey("codeagent_tasks.id", ondelete="CASCADE"), nullable=False),
        sa.Column("source_session_id", sa.String(36), sa.ForeignKey("chat_sessions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("tenant_id", "requested_by", "entity_type", "normalized_name", "permission_scope_key",
                            name="uq_codeagent_entity_memory_scope_name"))
    op.create_index("ix_codeagent_entity_memory_owner_seen", "codeagent_user_entity_memories",
                    ["tenant_id", "requested_by", "last_seen_at"])


def downgrade():
    op.drop_index("ix_codeagent_entity_memory_owner_seen", table_name="codeagent_user_entity_memories")
    op.drop_table("codeagent_user_entity_memories")
