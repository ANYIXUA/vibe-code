from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, JSON, String, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base


def json_column_type():
    # SQLite 测试环境用 JSON，PostgreSQL 生产环境自动切到 JSONB。
    return JSON().with_variant(JSONB, "postgresql")


class ChatSession(Base):
    # 一次用户会话，下面挂聊天消息和 CodeAgent 任务。
    __tablename__ = "chat_sessions"
    __table_args__ = (Index("ix_chat_sessions_deleted", "is_deleted"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    owner_username: Mapped[str] = mapped_column(String(100), index=True)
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
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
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
    session_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("chat_sessions.id", ondelete="CASCADE"), index=True
    )
    requested_by: Mapped[str] = mapped_column(String(100), index=True)
    topic: Mapped[str] = mapped_column(String(300))
    agent_name: Mapped[str] = mapped_column(String(80), default="general", index=True)
    status: Mapped[str] = mapped_column(String(32), index=True, default="queued")
    retry_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    is_deleted: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    plan: Mapped[list[str]] = mapped_column(json_column_type(), default=list)
    findings: Mapped[list[str]] = mapped_column(json_column_type(), default=list)
    final_report: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    session: Mapped[ChatSession] = relationship(back_populates="codeagent_tasks")
    events: Mapped[list["CodeAgentTaskEvent"]] = relationship(
        back_populates="task", cascade="all, delete-orphan", order_by="CodeAgentTaskEvent.sequence"
    )


class CodeAgentTaskEvent(Base):
    # 任务事件时间线，每个 LangGraph 节点事件都会按 sequence 落库。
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
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    event: Mapped[str] = mapped_column(String(100), index=True)
    stage: Mapped[str] = mapped_column(String(100), index=True)
    message: Mapped[str] = mapped_column(Text, default="")
    payload: Mapped[dict] = mapped_column(json_column_type(), default=dict)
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
    tool_name: Mapped[str] = mapped_column(String(100), index=True)
    action: Mapped[str] = mapped_column(String(100), default="validate")
    risk_level: Mapped[str] = mapped_column(String(32), default="low", index=True)
    status: Mapped[str] = mapped_column(String(32), default="success", index=True)
    input_summary: Mapped[dict] = mapped_column(json_column_type(), default=dict)
    output_summary: Mapped[dict] = mapped_column(json_column_type(), default=dict)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
