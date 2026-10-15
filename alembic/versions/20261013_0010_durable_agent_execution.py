"""Durable effect receipts and unknown provider outcomes."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "20261013_0010"
down_revision = "20260811_0009"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("codeagent_tool_calls") as batch:
        batch.add_column(sa.Column("side_effect_key", sa.String(255), nullable=True))
        batch.add_column(sa.Column("task_execution_claim_id", sa.String(64), nullable=True))
        batch.drop_constraint("ck_codeagent_tool_calls_status", type_="check")
        batch.create_check_constraint("ck_codeagent_tool_calls_status", "status IN ('received','denied','waiting_confirmation','approved','executing','outcome_unknown','succeeded','failed','canceled')")
        batch.create_index("ix_codeagent_tool_calls_side_effect_key", ["side_effect_key"])
    op.create_table("codeagent_side_effect_receipts",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("tenant_id", sa.String(100), nullable=False),
        sa.Column("tool_name", sa.String(100), nullable=False),
        sa.Column("operation_key", sa.String(255), nullable=False),
        sa.Column("arguments_hash", sa.String(64), nullable=False),
        sa.Column("source_tool_call_id", sa.String(36), sa.ForeignKey("codeagent_tool_calls.id", ondelete="SET NULL")),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("result", sa.JSON().with_variant(postgresql.JSONB(), "postgresql"), nullable=False),
        sa.Column("result_trust", sa.String(16)), sa.Column("error_message", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.UniqueConstraint("tenant_id", "tool_name", "operation_key", name="uq_codeagent_effect_business_key"),
        sa.CheckConstraint("status IN ('executing','succeeded','failed','outcome_unknown')", name="ck_codeagent_effect_status"))
    op.create_index("ix_codeagent_side_effect_receipts_tenant_id", "codeagent_side_effect_receipts", ["tenant_id"])
    op.create_index("ix_codeagent_effect_status_updated", "codeagent_side_effect_receipts", ["status", "updated_at"])
    op.create_table("codeagent_task_dispatch_outbox",
        sa.Column("id", sa.String(36), primary_key=True), sa.Column("tenant_id", sa.String(100), nullable=False),
        sa.Column("task_id", sa.String(36), sa.ForeignKey("codeagent_tasks.id", ondelete="CASCADE"), nullable=False),
        sa.Column("task_state_version", sa.Integer(), nullable=False), sa.Column("reason", sa.String(100), nullable=False),
        sa.Column("status", sa.String(16), nullable=False), sa.Column("delivery_claim_id", sa.String(36)),
        sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("last_error", sa.String(100)), sa.Column("published_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.UniqueConstraint("task_id", "task_state_version", name="uq_codeagent_dispatch_task_version"),
        sa.CheckConstraint("status IN ('pending','publishing','published','canceled')", name="ck_codeagent_dispatch_status"))
    op.create_index("ix_codeagent_dispatch_status_available", "codeagent_task_dispatch_outbox", ["status", "available_at"])


def downgrade():
    # Unknown outcomes cannot be downgraded into a misleading known failure.
    connection = op.get_bind()
    if connection.scalar(sa.text("SELECT COUNT(*) FROM codeagent_tool_calls WHERE status='outcome_unknown'")):
        raise RuntimeError("Reconcile unknown tool outcomes before downgrade")
    if connection.scalar(sa.text("SELECT COUNT(*) FROM codeagent_side_effect_receipts WHERE status IN ('executing','outcome_unknown')")):
        raise RuntimeError("Reconcile pending side effects before downgrade")
    if connection.scalar(sa.text("SELECT COUNT(*) FROM codeagent_task_dispatch_outbox WHERE status IN ('pending','publishing')")):
        raise RuntimeError("Drain pending dispatch records before downgrade")
    op.drop_table("codeagent_side_effect_receipts")
    op.drop_table("codeagent_task_dispatch_outbox")
    with op.batch_alter_table("codeagent_tool_calls") as batch:
        batch.drop_index("ix_codeagent_tool_calls_side_effect_key")
        batch.drop_column("side_effect_key")
        batch.drop_column("task_execution_claim_id")
        batch.drop_constraint("ck_codeagent_tool_calls_status", type_="check")
        batch.create_check_constraint("ck_codeagent_tool_calls_status", "status IN ('received','denied','waiting_confirmation','approved','executing','succeeded','failed','canceled')")
