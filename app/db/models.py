from __future__ import annotations

from app.db.model_call import ModelCall, ModelQuotaBucket  # 注册持久化模型用量账本

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    event,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base


DEFAULT_TENANT_ID = "default"
DEFAULT_PERMISSION_TAGS = ["public"]
CURRENT_RUNTIME_VERSION = "dynamic-agent-v1"
TOOL_CALL_STATUSES = (
    "received",
    "denied",
    "waiting_confirmation",
    "approved",
    "executing",
    "outcome_unknown",
    "succeeded",
    "failed",
    "canceled",
)


class ChatSession(Base):
    # 一次用户会话，下面挂聊天消息和 CodeAgent 任务。
    __tablename__ = "chat_sessions"
    __table_args__ = (Index("ix_chat_sessions_deleted", "is_deleted"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    owner_username: Mapped[str] = mapped_column(String(100), index=True)
    tenant_id: Mapped[str] = mapped_column(String(100), default=DEFAULT_TENANT_ID, nullable=False, index=True)
    title: Mapped[str | None] = mapped_column(String(200), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="active", index=True)
    is_deleted: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    messages: Mapped[list["ChatMessage"]] = relationship(
        back_populates="session", cascade="all, delete-orphan", order_by="ChatMessage.created_at"
    )
    codeagent_tasks: Mapped[list["CodeAgentTask"]] = relationship(
        back_populates="session", cascade="all, delete-orphan", order_by="CodeAgentTask.created_at"
    )


class UserAccount(Base):
    # 内网账号表；当前保存 username、密码哈希、角色和启停状态。
    __tablename__ = "user_accounts"
    __table_args__ = (
        Index("ix_user_accounts_username", "username", unique=True),
        Index("ix_user_accounts_active", "is_active"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    username: Mapped[str] = mapped_column(String(100), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(50), default="user")
    tenant_id: Mapped[str] = mapped_column(String(100), default=DEFAULT_TENANT_ID, nullable=False, index=True)
    permission_tags: Mapped[list[str]] = mapped_column(
        JSONB, default=lambda: list(DEFAULT_PERMISSION_TAGS), nullable=False
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class ChatMessage(Base):
    # 会话消息表，既保存用户提问，也保存 Agent 最终回复。
    __tablename__ = "chat_messages"
    __table_args__ = (
        Index("ix_chat_messages_session_created", "session_id", "created_at"),
        Index("ix_chat_messages_deleted", "is_deleted"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    session_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("chat_sessions.id", ondelete="CASCADE"), index=True
    )
    role: Mapped[str] = mapped_column(String(20), index=True)
    content: Mapped[str] = mapped_column(Text)
    created_by: Mapped[str] = mapped_column(String(100))
    is_deleted: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )

    session: Mapped[ChatSession] = relationship(back_populates="messages")


class CodeAgentTask(Base):
    # CodeAgent 异步任务主表，记录状态、重试信息、Agent Profile 和最终报告。
    __tablename__ = "codeagent_tasks"
    __table_args__ = (
        Index("ix_codeagent_tasks_owner_created", "requested_by", "created_at"),
        Index("ix_codeagent_tasks_deleted", "is_deleted"),
        Index("ix_codeagent_tasks_next_retry_at", "next_retry_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    parent_task_id: Mapped[str | None] = mapped_column(
        String(36),
        ForeignKey("codeagent_tasks.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    sandbox_binding_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    session_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("chat_sessions.id", ondelete="CASCADE"), index=True
    )
    requested_by: Mapped[str] = mapped_column(String(100), index=True)
    tenant_id: Mapped[str] = mapped_column(String(100), default=DEFAULT_TENANT_ID, nullable=False, index=True)
    permission_tags: Mapped[list[str]] = mapped_column(
        JSONB, default=lambda: list(DEFAULT_PERMISSION_TAGS), nullable=False
    )
    topic: Mapped[str] = mapped_column(String(4000))
    web_search: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    repository_reading: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false", default=False)
    skill_snapshot: Mapped[dict[str, str] | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    agent_name: Mapped[str] = mapped_column(String(80), default="general", index=True)
    runtime_version: Mapped[str] = mapped_column(
        String(80), default=CURRENT_RUNTIME_VERSION, nullable=False, index=True
    )
    status: Mapped[str] = mapped_column(String(32), index=True, default="queued")
    state_version: Mapped[int] = mapped_column(
        Integer,
        default=0,
        server_default="0",
        nullable=False,
    )
    execution_claim_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    cancel_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    retry_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    is_deleted: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    plan: Mapped[list[str]] = mapped_column(JSONB, default=list)
    findings: Mapped[list[str]] = mapped_column(JSONB, default=list)
    final_report: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    session: Mapped[ChatSession] = relationship(back_populates="codeagent_tasks")
    events: Mapped[list["CodeAgentTaskEvent"]] = relationship(
        back_populates="task", cascade="all, delete-orphan", order_by="CodeAgentTaskEvent.sequence"
    )


class CodeAgentRepositorySetting(Base):
    __tablename__ = "codeagent_repository_settings"

    tenant_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("user_accounts.id", ondelete="CASCADE"), primary_key=True)
    repository_url: Mapped[str | None] = mapped_column(String(250))
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class CodeAgentRepositoryOperation(Base):
    __tablename__ = "codeagent_repository_operations"

    tenant_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("user_accounts.id", ondelete="CASCADE"), primary_key=True)
    operation_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    request_hash: Mapped[str] = mapped_column(String(64))
    version: Mapped[int] = mapped_column(Integer)
    # A receipt survives deletion of the task and cannot resurrect its setting.
    task_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("codeagent_tasks.id", ondelete="SET NULL"))


class CodeAgentRepositoryBinding(Base):
    __tablename__ = "codeagent_repository_bindings"

    task_id: Mapped[str] = mapped_column(ForeignKey("codeagent_tasks.id", ondelete="CASCADE"), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(100))
    user_id: Mapped[str] = mapped_column(ForeignKey("user_accounts.id", ondelete="CASCADE"))
    repository_id: Mapped[str] = mapped_column(String(64))
    repository_url: Mapped[str] = mapped_column(String(250))
    setting_version: Mapped[int] = mapped_column(Integer)
    resolved_commit: Mapped[str | None] = mapped_column(String(40))
    saved_notice: Mapped[str | None] = mapped_column(String(350))
    continuation: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))


class CodeAgentAttachment(Base):
    __tablename__ = "codeagent_attachments"
    __table_args__ = (Index("ix_codeagent_attachment_owner", "tenant_id", "owner_username"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(100))
    owner_username: Mapped[str] = mapped_column(String(100))
    session_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    filename: Mapped[str] = mapped_column(String(255), default="")
    detected_type: Mapped[str] = mapped_column(String(12), default="")
    sha256: Mapped[str] = mapped_column(String(64), default="")
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="uploading")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class CodeAgentAttachmentTask(Base):
    __tablename__ = "codeagent_attachment_tasks"

    task_id: Mapped[str] = mapped_column(ForeignKey("codeagent_tasks.id", ondelete="CASCADE"), primary_key=True)
    file_id: Mapped[str] = mapped_column(String(36), index=True)
    sha256: Mapped[str] = mapped_column(String(64))
    # Keep the existing column name for databases upgraded from the original attachment flow.
    model_route: Mapped[dict | None] = mapped_column("consent", JSONB, nullable=True)
    deadline_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    state: Mapped[dict] = mapped_column(JSONB, default=dict)
    result: Mapped[dict | None] = mapped_column(JSONB, nullable=True)


class CodeAgentAttachmentCapacity(Base):
    __tablename__ = "codeagent_attachment_capacity"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)


# 为新根任务设置默认沙盒绑定，使后续子任务可以共享工作区身份。
@event.listens_for(CodeAgentTask, "before_insert")
def _bind_root_codeagent_task_sandbox(_mapper, _connection, task: CodeAgentTask) -> None:
    if not task.id:
        task.id = str(uuid.uuid4())
    if not task.sandbox_binding_id:
        task.sandbox_binding_id = task.id


class CodeAgentUserEntityMemory(Base):
    __tablename__ = "codeagent_user_entity_memories"
    __table_args__ = (
        UniqueConstraint("tenant_id", "requested_by", "entity_type", "normalized_name",
                         "permission_scope_key", name="uq_codeagent_entity_memory_scope_name"),
        Index("ix_codeagent_entity_memory_owner_seen", "tenant_id", "requested_by", "last_seen_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id: Mapped[str] = mapped_column(String(100))
    requested_by: Mapped[str] = mapped_column(String(100))
    entity_type: Mapped[str] = mapped_column(String(16))
    entity_name: Mapped[str] = mapped_column(String(80))
    normalized_name: Mapped[str] = mapped_column(String(80))
    permission_tags: Mapped[list[str]] = mapped_column(JSONB)
    permission_scope_key: Mapped[str] = mapped_column(String(64))
    source_task_id: Mapped[str] = mapped_column(ForeignKey("codeagent_tasks.id", ondelete="CASCADE"))
    source_session_id: Mapped[str] = mapped_column(ForeignKey("chat_sessions.id", ondelete="CASCADE"))
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CodeAgentTaskEvent(Base):
    # 任务事件时间线；运行时公开事件按 sequence 顺序持久化，供回放与实时推送使用。
    __tablename__ = "codeagent_task_events"
    __table_args__ = (
        UniqueConstraint("task_id", "sequence", name="uq_codeagent_task_events_task_sequence"),
        Index("ix_codeagent_task_events_task_sequence", "task_id", "sequence"),
        Index("ix_codeagent_task_events_task_created", "task_id", "created_at"),
        Index("ix_codeagent_task_events_user_created", "requested_by", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    task_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("codeagent_tasks.id", ondelete="CASCADE"), index=True
    )
    session_id: Mapped[str] = mapped_column(String(36), index=True)
    requested_by: Mapped[str] = mapped_column(String(100), index=True)
    tenant_id: Mapped[str] = mapped_column(String(100), default=DEFAULT_TENANT_ID, nullable=False, index=True)
    permission_tags: Mapped[list[str]] = mapped_column(
        JSONB, default=lambda: list(DEFAULT_PERMISSION_TAGS), nullable=False
    )
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    event: Mapped[str] = mapped_column(String(100), index=True)
    stage: Mapped[str] = mapped_column(String(100), index=True)
    message: Mapped[str] = mapped_column(Text, default="")
    payload: Mapped[dict] = mapped_column(JSONB, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )

    task: Mapped[CodeAgentTask] = relationship(back_populates="events")


class AgentToolAuditLog(Base):
    # 工具审计日志，记录谁在什么任务中调用了什么工具以及输入输出摘要。
    __tablename__ = "agent_tool_audit_logs"
    __table_args__ = (
        Index("ix_agent_tool_audit_logs_task_created", "task_id", "created_at"),
        Index("ix_agent_tool_audit_logs_user_created", "requested_by", "created_at"),
        Index("ix_agent_tool_audit_logs_tool", "tool_name"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    task_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    session_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    requested_by: Mapped[str] = mapped_column(String(100), index=True)
    tenant_id: Mapped[str] = mapped_column(String(100), default=DEFAULT_TENANT_ID, nullable=False, index=True)
    permission_tags: Mapped[list[str]] = mapped_column(
        JSONB, default=lambda: list(DEFAULT_PERMISSION_TAGS), nullable=False
    )
    tool_name: Mapped[str] = mapped_column(String(100), index=True)
    action: Mapped[str] = mapped_column(String(100), default="validate")
    risk_level: Mapped[str] = mapped_column(String(32), default="low", index=True)
    status: Mapped[str] = mapped_column(String(32), default="success", index=True)
    input_summary: Mapped[dict] = mapped_column(JSONB, default=dict)
    output_summary: Mapped[dict] = mapped_column(JSONB, default=dict)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )


class CodeAgentToolCall(Base):
    __tablename__ = "codeagent_tool_calls"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "task_id",
            "tool_call_id",
            name="uq_codeagent_tool_calls_tenant_task_call",
        ),
        CheckConstraint(
            "status IN ('received','denied','waiting_confirmation','approved','executing','outcome_unknown','succeeded','failed','canceled')",
            name="ck_codeagent_tool_calls_status",
        ),
        Index("ix_codeagent_tool_calls_task_status", "task_id", "status"),
        Index(
            "ix_codeagent_tool_calls_task_status_result_trust",
            "task_id",
            "status",
            "result_trust",
        ),
        Index("ix_codeagent_tool_calls_tenant_status", "tenant_id", "status"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    task_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("codeagent_tasks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    session_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    tool_call_id: Mapped[str] = mapped_column(String(120), nullable=False)
    requested_by: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    agent_name: Mapped[str] = mapped_column(String(80), nullable=False)
    tool_name: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    permission_tags: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="received", nullable=False, index=True)
    arguments_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    normalized_arguments: Mapped[dict] = mapped_column(JSONB, nullable=False)
    policy_version: Mapped[str] = mapped_column(String(80), nullable=False)
    permission_action: Mapped[str] = mapped_column(String(16), nullable=False)
    confirmation_token_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    confirmation_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    result_summary: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    archived_result: Mapped[str | None] = mapped_column(Text, nullable=True, deferred=True)
    observation_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    observation_error_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    result_trust: Mapped[str | None] = mapped_column(String(16), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    execution_claim_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


    side_effect_key: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    task_execution_claim_id: Mapped[str | None] = mapped_column(String(64), nullable=True)


class CodeAgentTaskDispatchOutbox(Base):
    __tablename__ = "codeagent_task_dispatch_outbox"
    __table_args__ = (
        UniqueConstraint("task_id", "task_state_version", name="uq_codeagent_dispatch_task_version"),
        CheckConstraint("status IN ('pending','publishing','published','canceled')", name="ck_codeagent_dispatch_status"),
        Index("ix_codeagent_dispatch_status_available", "status", "available_at"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id: Mapped[str] = mapped_column(String(100), nullable=False)
    task_id: Mapped[str] = mapped_column(String(36), ForeignKey("codeagent_tasks.id", ondelete="CASCADE"), nullable=False)
    task_state_version: Mapped[int] = mapped_column(Integer, nullable=False)
    reason: Mapped[str] = mapped_column(String(100), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    delivery_claim_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_error: Mapped[str | None] = mapped_column(String(100), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class CodeAgentSideEffectReceipt(Base):
    __tablename__ = "codeagent_side_effect_receipts"
    __table_args__ = (
        UniqueConstraint("tenant_id", "tool_name", "operation_key", name="uq_codeagent_effect_business_key"),
        CheckConstraint("status IN ('executing','succeeded','failed','outcome_unknown')", name="ck_codeagent_effect_status"),
        Index("ix_codeagent_effect_status_updated", "status", "updated_at"),
    )
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    tool_name: Mapped[str] = mapped_column(String(100), nullable=False)
    operation_key: Mapped[str] = mapped_column(String(255), nullable=False)
    arguments_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    source_tool_call_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("codeagent_tool_calls.id", ondelete="SET NULL"), nullable=True,
    )
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="executing")
    result: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    result_trust: Mapped[str | None] = mapped_column(String(16), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class CodeAgentBudgetRecord(Base):
    __tablename__ = "codeagent_budget_records"
    __table_args__ = (
        UniqueConstraint(
            "task_id",
            "bucket_name",
            "window_key",
            "tool_call_id",
            name="uq_codeagent_budget_records_task_bucket_window_call",
        ),
        Index(
            "ix_codeagent_budget_records_task_bucket_created",
            "task_id",
            "bucket_name",
            "created_at",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    task_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("codeagent_tasks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    bucket_name: Mapped[str] = mapped_column(String(100), nullable=False)
    tool_call_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("codeagent_tool_calls.id", ondelete="SET NULL"), nullable=True
    )
    unit: Mapped[str] = mapped_column(String(16), nullable=False)
    amount: Mapped[int] = mapped_column(Integer, nullable=False)
    window_key: Mapped[str] = mapped_column(String(100), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class CodeAgentAuditOutbox(Base):
    __tablename__ = "codeagent_audit_outbox"
    __table_args__ = (
        Index("ix_codeagent_audit_outbox_status_available", "status", "available_at"),
        Index("ix_codeagent_audit_outbox_aggregate", "aggregate_type", "aggregate_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    permission_tags: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    aggregate_type: Mapped[str] = mapped_column(String(80), nullable=False)
    aggregate_id: Mapped[str] = mapped_column(String(120), nullable=False)
    event_type: Mapped[str] = mapped_column(String(120), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="pending", nullable=False, index=True)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class CodeAgentTaskCheckpoint(Base):
    __tablename__ = "codeagent_task_checkpoints"
    __table_args__ = (
        UniqueConstraint(
            "task_id", "checkpoint_version", name="uq_codeagent_task_checkpoints_task_version"
        ),
        Index("ix_codeagent_task_checkpoints_task_created", "task_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    permission_tags: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    task_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("codeagent_tasks.id", ondelete="CASCADE"), nullable=False, index=True
    )
    checkpoint_version: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[dict] = mapped_column(JSONB, nullable=False)
    pending_tool_call_id: Mapped[str | None] = mapped_column(
        String(36), ForeignKey("codeagent_tool_calls.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
