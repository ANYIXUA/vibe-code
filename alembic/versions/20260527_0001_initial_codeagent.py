"""初始 CodeAgent 数据库结构。

修订 ID：20260527_0001
上一版本：
创建日期：2026-05-27 00:00:00
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "20260527_0001"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# 创建会话、用户、任务和工具审计的初始表及索引。
def upgrade() -> None:
    op.create_table(
        "chat_sessions",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("owner_username", sa.String(length=100), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("is_deleted", sa.Boolean(), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_chat_sessions_deleted", "chat_sessions", ["is_deleted"], unique=False)
    op.create_index(op.f("ix_chat_sessions_is_deleted"), "chat_sessions", ["is_deleted"], unique=False)
    op.create_index(op.f("ix_chat_sessions_owner_username"), "chat_sessions", ["owner_username"], unique=False)
    op.create_index(op.f("ix_chat_sessions_status"), "chat_sessions", ["status"], unique=False)

    op.create_table(
        "user_accounts",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("username", sa.String(length=100), nullable=False),
        sa.Column("password_hash", sa.String(length=255), nullable=False),
        sa.Column("role", sa.String(length=50), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_user_accounts_active", "user_accounts", ["is_active"], unique=False)
    op.create_index("ix_user_accounts_username", "user_accounts", ["username"], unique=True)
    op.create_index(op.f("ix_user_accounts_is_active"), "user_accounts", ["is_active"], unique=False)

    op.create_table(
        "agent_tool_audit_logs",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("task_id", sa.String(length=36), nullable=True),
        sa.Column("session_id", sa.String(length=36), nullable=True),
        sa.Column("requested_by", sa.String(length=100), nullable=False),
        sa.Column("tool_name", sa.String(length=100), nullable=False),
        sa.Column("action", sa.String(length=100), nullable=False),
        sa.Column("risk_level", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("input_summary", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("output_summary", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_agent_tool_audit_logs_task_created", "agent_tool_audit_logs", ["task_id", "created_at"], unique=False)
    op.create_index("ix_agent_tool_audit_logs_tool", "agent_tool_audit_logs", ["tool_name"], unique=False)
    op.create_index("ix_agent_tool_audit_logs_user_created", "agent_tool_audit_logs", ["requested_by", "created_at"], unique=False)
    op.create_index(op.f("ix_agent_tool_audit_logs_created_at"), "agent_tool_audit_logs", ["created_at"], unique=False)
    op.create_index(op.f("ix_agent_tool_audit_logs_requested_by"), "agent_tool_audit_logs", ["requested_by"], unique=False)
    op.create_index(op.f("ix_agent_tool_audit_logs_risk_level"), "agent_tool_audit_logs", ["risk_level"], unique=False)
    op.create_index(op.f("ix_agent_tool_audit_logs_session_id"), "agent_tool_audit_logs", ["session_id"], unique=False)
    op.create_index(op.f("ix_agent_tool_audit_logs_status"), "agent_tool_audit_logs", ["status"], unique=False)
    op.create_index(op.f("ix_agent_tool_audit_logs_task_id"), "agent_tool_audit_logs", ["task_id"], unique=False)
    op.create_index(op.f("ix_agent_tool_audit_logs_tool_name"), "agent_tool_audit_logs", ["tool_name"], unique=False)

    op.create_table(
        "chat_messages",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("session_id", sa.String(length=36), nullable=False),
        sa.Column("role", sa.String(length=20), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("created_by", sa.String(length=100), nullable=False),
        sa.Column("is_deleted", sa.Boolean(), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["session_id"], ["chat_sessions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_chat_messages_deleted", "chat_messages", ["is_deleted"], unique=False)
    op.create_index("ix_chat_messages_session_created", "chat_messages", ["session_id", "created_at"], unique=False)
    op.create_index(op.f("ix_chat_messages_created_at"), "chat_messages", ["created_at"], unique=False)
    op.create_index(op.f("ix_chat_messages_is_deleted"), "chat_messages", ["is_deleted"], unique=False)
    op.create_index(op.f("ix_chat_messages_role"), "chat_messages", ["role"], unique=False)
    op.create_index(op.f("ix_chat_messages_session_id"), "chat_messages", ["session_id"], unique=False)

    op.create_table(
        "codeagent_tasks",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("session_id", sa.String(length=36), nullable=False),
        sa.Column("requested_by", sa.String(length=100), nullable=False),
        sa.Column("topic", sa.String(length=300), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("retry_count", sa.Integer(), nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("is_deleted", sa.Boolean(), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("plan", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("findings", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("final_report", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["session_id"], ["chat_sessions.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_codeagent_tasks_deleted", "codeagent_tasks", ["is_deleted"], unique=False)
    op.create_index("ix_codeagent_tasks_next_retry_at", "codeagent_tasks", ["next_retry_at"], unique=False)
    op.create_index("ix_codeagent_tasks_owner_created", "codeagent_tasks", ["requested_by", "created_at"], unique=False)
    op.create_index(op.f("ix_codeagent_tasks_is_deleted"), "codeagent_tasks", ["is_deleted"], unique=False)
    op.create_index(op.f("ix_codeagent_tasks_requested_by"), "codeagent_tasks", ["requested_by"], unique=False)
    op.create_index(op.f("ix_codeagent_tasks_session_id"), "codeagent_tasks", ["session_id"], unique=False)
    op.create_index(op.f("ix_codeagent_tasks_status"), "codeagent_tasks", ["status"], unique=False)


# 按依赖顺序删除初始业务表及其索引。
def downgrade() -> None:
    op.drop_index(op.f("ix_codeagent_tasks_status"), table_name="codeagent_tasks")
    op.drop_index(op.f("ix_codeagent_tasks_session_id"), table_name="codeagent_tasks")
    op.drop_index(op.f("ix_codeagent_tasks_requested_by"), table_name="codeagent_tasks")
    op.drop_index(op.f("ix_codeagent_tasks_is_deleted"), table_name="codeagent_tasks")
    op.drop_index("ix_codeagent_tasks_owner_created", table_name="codeagent_tasks")
    op.drop_index("ix_codeagent_tasks_next_retry_at", table_name="codeagent_tasks")
    op.drop_index("ix_codeagent_tasks_deleted", table_name="codeagent_tasks")
    op.drop_table("codeagent_tasks")

    op.drop_index(op.f("ix_chat_messages_session_id"), table_name="chat_messages")
    op.drop_index(op.f("ix_chat_messages_role"), table_name="chat_messages")
    op.drop_index(op.f("ix_chat_messages_is_deleted"), table_name="chat_messages")
    op.drop_index(op.f("ix_chat_messages_created_at"), table_name="chat_messages")
    op.drop_index("ix_chat_messages_session_created", table_name="chat_messages")
    op.drop_index("ix_chat_messages_deleted", table_name="chat_messages")
    op.drop_table("chat_messages")

    op.drop_index(op.f("ix_agent_tool_audit_logs_tool_name"), table_name="agent_tool_audit_logs")
    op.drop_index(op.f("ix_agent_tool_audit_logs_task_id"), table_name="agent_tool_audit_logs")
    op.drop_index(op.f("ix_agent_tool_audit_logs_status"), table_name="agent_tool_audit_logs")
    op.drop_index(op.f("ix_agent_tool_audit_logs_session_id"), table_name="agent_tool_audit_logs")
    op.drop_index(op.f("ix_agent_tool_audit_logs_risk_level"), table_name="agent_tool_audit_logs")
    op.drop_index(op.f("ix_agent_tool_audit_logs_requested_by"), table_name="agent_tool_audit_logs")
    op.drop_index(op.f("ix_agent_tool_audit_logs_created_at"), table_name="agent_tool_audit_logs")
    op.drop_index("ix_agent_tool_audit_logs_user_created", table_name="agent_tool_audit_logs")
    op.drop_index("ix_agent_tool_audit_logs_tool", table_name="agent_tool_audit_logs")
    op.drop_index("ix_agent_tool_audit_logs_task_created", table_name="agent_tool_audit_logs")
    op.drop_table("agent_tool_audit_logs")

    op.drop_index(op.f("ix_user_accounts_is_active"), table_name="user_accounts")
    op.drop_index("ix_user_accounts_username", table_name="user_accounts")
    op.drop_index("ix_user_accounts_active", table_name="user_accounts")
    op.drop_table("user_accounts")

    op.drop_index(op.f("ix_chat_sessions_status"), table_name="chat_sessions")
    op.drop_index(op.f("ix_chat_sessions_owner_username"), table_name="chat_sessions")
    op.drop_index(op.f("ix_chat_sessions_is_deleted"), table_name="chat_sessions")
    op.drop_index("ix_chat_sessions_deleted", table_name="chat_sessions")
    op.drop_table("chat_sessions")
