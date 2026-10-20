"""增加 Hybrid Agent 控制面状态、租户和权限边界。

修订 ID：20260711_0004
上一版本：20260602_0003
创建日期：2026-07-11 00:04:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "20260711_0004"
down_revision: Union[str, None] = "20260602_0003"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


DEFAULT_TENANT_ID = "default"
DEFAULT_PERMISSION_TAGS_JSON = '["public"]'
LEGACY_RUNTIME_VERSION = "planner-executor-v1"


# 为表添加租户字段，回填默认租户后施加非空约束与索引。
def _add_tenant_column(table_name: str) -> None:
    op.add_column(table_name, sa.Column("tenant_id", sa.String(length=100), nullable=True))
    op.execute(
        sa.text(f"UPDATE {table_name} SET tenant_id = :tenant_id WHERE tenant_id IS NULL").bindparams(
            tenant_id=DEFAULT_TENANT_ID
        )
    )
    op.alter_column(table_name, "tenant_id", existing_type=sa.String(length=100), nullable=False)
    op.create_index(op.f(f"ix_{table_name}_tenant_id"), table_name, ["tenant_id"], unique=False)


# 为存量记录回填默认权限标签，再将字段设为非空。
def _add_permission_tags_column(table_name: str) -> None:
    op.add_column(
        table_name,
        sa.Column("permission_tags", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.execute(
        sa.text(
            f"UPDATE {table_name} "
            "SET permission_tags = CAST(:permission_tags AS JSONB) "
            "WHERE permission_tags IS NULL"
        ).bindparams(permission_tags=DEFAULT_PERMISSION_TAGS_JSON)
    )
    op.alter_column(
        table_name,
        "permission_tags",
        existing_type=postgresql.JSONB(astext_type=sa.Text()),
        nullable=False,
    )


# 补齐租户、权限和运行时字段，并创建工具调用、审计发件箱与检查点表。
def upgrade() -> None:
    for table_name in (
        "user_accounts",
        "chat_sessions",
        "codeagent_tasks",
        "codeagent_task_events",
        "agent_tool_audit_logs",
    ):
        _add_tenant_column(table_name)

    for table_name in (
        "user_accounts",
        "codeagent_tasks",
        "codeagent_task_events",
        "agent_tool_audit_logs",
    ):
        _add_permission_tags_column(table_name)

    op.add_column(
        "codeagent_tasks",
        sa.Column("runtime_version", sa.String(length=80), nullable=True),
    )
    op.execute(
        sa.text(
            "UPDATE codeagent_tasks SET runtime_version = :runtime_version "
            "WHERE runtime_version IS NULL"
        ).bindparams(runtime_version=LEGACY_RUNTIME_VERSION)
    )
    op.alter_column(
        "codeagent_tasks",
        "runtime_version",
        existing_type=sa.String(length=80),
        nullable=False,
    )
    op.create_index(
        op.f("ix_codeagent_tasks_runtime_version"),
        "codeagent_tasks",
        ["runtime_version"],
        unique=False,
    )

    op.create_table(
        "codeagent_tool_calls",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("tenant_id", sa.String(length=100), nullable=False),
        sa.Column("task_id", sa.String(length=36), nullable=False),
        sa.Column("session_id", sa.String(length=36), nullable=False),
        sa.Column("tool_call_id", sa.String(length=120), nullable=False),
        sa.Column("requested_by", sa.String(length=100), nullable=False),
        sa.Column("agent_name", sa.String(length=80), nullable=False),
        sa.Column("tool_name", sa.String(length=100), nullable=False),
        sa.Column("permission_tags", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("status", sa.String(length=32), server_default="received", nullable=False),
        sa.Column("arguments_hash", sa.String(length=128), nullable=False),
        sa.Column("normalized_arguments", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("policy_version", sa.String(length=80), nullable=False),
        sa.Column("permission_action", sa.String(length=16), nullable=False),
        sa.Column("confirmation_token_hash", sa.String(length=128), nullable=True),
        sa.Column("confirmation_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "result_summary",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint(
            "status IN ('received','denied','waiting_confirmation','approved','executing','succeeded','failed','canceled')",
            name="ck_codeagent_tool_calls_status",
        ),
        sa.ForeignKeyConstraint(["task_id"], ["codeagent_tasks.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "tenant_id",
            "task_id",
            "tool_call_id",
            name="uq_codeagent_tool_calls_tenant_task_call",
        ),
    )
    op.create_index(op.f("ix_codeagent_tool_calls_tenant_id"), "codeagent_tool_calls", ["tenant_id"])
    op.create_index(op.f("ix_codeagent_tool_calls_task_id"), "codeagent_tool_calls", ["task_id"])
    op.create_index(op.f("ix_codeagent_tool_calls_session_id"), "codeagent_tool_calls", ["session_id"])
    op.create_index(op.f("ix_codeagent_tool_calls_requested_by"), "codeagent_tool_calls", ["requested_by"])
    op.create_index(op.f("ix_codeagent_tool_calls_tool_name"), "codeagent_tool_calls", ["tool_name"])
    op.create_index(op.f("ix_codeagent_tool_calls_status"), "codeagent_tool_calls", ["status"])
    op.create_index(
        "ix_codeagent_tool_calls_task_status", "codeagent_tool_calls", ["task_id", "status"]
    )
    op.create_index(
        "ix_codeagent_tool_calls_tenant_status", "codeagent_tool_calls", ["tenant_id", "status"]
    )

    op.create_table(
        "codeagent_audit_outbox",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("tenant_id", sa.String(length=100), nullable=False),
        sa.Column("permission_tags", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("aggregate_type", sa.String(length=80), nullable=False),
        sa.Column("aggregate_id", sa.String(length=120), nullable=False),
        sa.Column("event_type", sa.String(length=120), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("status", sa.String(length=32), server_default="pending", nullable=False),
        sa.Column("attempt_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_codeagent_audit_outbox_tenant_id"), "codeagent_audit_outbox", ["tenant_id"])
    op.create_index(op.f("ix_codeagent_audit_outbox_status"), "codeagent_audit_outbox", ["status"])
    op.create_index(
        "ix_codeagent_audit_outbox_status_available",
        "codeagent_audit_outbox",
        ["status", "available_at"],
    )
    op.create_index(
        "ix_codeagent_audit_outbox_aggregate",
        "codeagent_audit_outbox",
        ["aggregate_type", "aggregate_id"],
    )

    op.create_table(
        "codeagent_task_checkpoints",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("tenant_id", sa.String(length=100), nullable=False),
        sa.Column("permission_tags", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("task_id", sa.String(length=36), nullable=False),
        sa.Column("checkpoint_version", sa.Integer(), nullable=False),
        sa.Column("state", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("pending_tool_call_id", sa.String(length=36), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["task_id"], ["codeagent_tasks.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["pending_tool_call_id"], ["codeagent_tool_calls.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "task_id",
            "checkpoint_version",
            name="uq_codeagent_task_checkpoints_task_version",
        ),
    )
    op.create_index(
        op.f("ix_codeagent_task_checkpoints_tenant_id"),
        "codeagent_task_checkpoints",
        ["tenant_id"],
    )
    op.create_index(
        op.f("ix_codeagent_task_checkpoints_task_id"),
        "codeagent_task_checkpoints",
        ["task_id"],
    )
    op.create_index(
        "ix_codeagent_task_checkpoints_task_created",
        "codeagent_task_checkpoints",
        ["task_id", "created_at"],
    )


# 先移除控制面依赖表，再撤销运行时、权限和租户字段。
def downgrade() -> None:
    op.drop_index("ix_codeagent_task_checkpoints_task_created", table_name="codeagent_task_checkpoints")
    op.drop_index(op.f("ix_codeagent_task_checkpoints_task_id"), table_name="codeagent_task_checkpoints")
    op.drop_index(op.f("ix_codeagent_task_checkpoints_tenant_id"), table_name="codeagent_task_checkpoints")
    op.drop_table("codeagent_task_checkpoints")

    op.drop_index("ix_codeagent_audit_outbox_aggregate", table_name="codeagent_audit_outbox")
    op.drop_index("ix_codeagent_audit_outbox_status_available", table_name="codeagent_audit_outbox")
    op.drop_index(op.f("ix_codeagent_audit_outbox_status"), table_name="codeagent_audit_outbox")
    op.drop_index(op.f("ix_codeagent_audit_outbox_tenant_id"), table_name="codeagent_audit_outbox")
    op.drop_table("codeagent_audit_outbox")

    op.drop_index("ix_codeagent_tool_calls_tenant_status", table_name="codeagent_tool_calls")
    op.drop_index("ix_codeagent_tool_calls_task_status", table_name="codeagent_tool_calls")
    op.drop_index(op.f("ix_codeagent_tool_calls_status"), table_name="codeagent_tool_calls")
    op.drop_index(op.f("ix_codeagent_tool_calls_tool_name"), table_name="codeagent_tool_calls")
    op.drop_index(op.f("ix_codeagent_tool_calls_requested_by"), table_name="codeagent_tool_calls")
    op.drop_index(op.f("ix_codeagent_tool_calls_session_id"), table_name="codeagent_tool_calls")
    op.drop_index(op.f("ix_codeagent_tool_calls_task_id"), table_name="codeagent_tool_calls")
    op.drop_index(op.f("ix_codeagent_tool_calls_tenant_id"), table_name="codeagent_tool_calls")
    op.drop_table("codeagent_tool_calls")

    op.drop_index(op.f("ix_codeagent_tasks_runtime_version"), table_name="codeagent_tasks")
    op.drop_column("codeagent_tasks", "runtime_version")

    for table_name in (
        "agent_tool_audit_logs",
        "codeagent_task_events",
        "codeagent_tasks",
        "user_accounts",
    ):
        op.drop_column(table_name, "permission_tags")

    for table_name in (
        "agent_tool_audit_logs",
        "codeagent_task_events",
        "codeagent_tasks",
        "chat_sessions",
        "user_accounts",
    ):
        op.drop_index(op.f(f"ix_{table_name}_tenant_id"), table_name=table_name)
        op.drop_column(table_name, "tenant_id")
