"""模型提供方的用量事实独立保留，不建立任务外键，避免随任务删除而丢失。"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import Boolean, DateTime, Integer, JSON, Numeric, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class ModelQuotaBucket(Base):
    __tablename__ = "codeagent_model_quota_buckets"
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    charged_tokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    charged_cost: Mapped[Decimal] = mapped_column(Numeric(24, 12), nullable=False, default=Decimal(0))


class ModelCall(Base):
    __tablename__ = "codeagent_model_calls"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    invocation_id: Mapped[str] = mapped_column(String(36), index=True)
    task_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    turn: Mapped[int | None] = mapped_column(Integer, nullable=True)
    attempt: Mapped[int | None] = mapped_column(Integer, nullable=True)
    execution_claim_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    provider_attempt: Mapped[int] = mapped_column(Integer, nullable=False)
    provider: Mapped[str] = mapped_column(String(100), nullable=False)
    model: Mapped[str] = mapped_column(String(255), nullable=False)
    interface: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    day_bucket: Mapped[str] = mapped_column(String(100), nullable=False)
    month_bucket: Mapped[str] = mapped_column(String(100), nullable=False)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    attachment_request: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    response_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reserved_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    reserved_cost: Mapped[Decimal | None] = mapped_column(Numeric(24, 12), nullable=True)
    charged_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    charged_cost: Mapped[Decimal | None] = mapped_column(Numeric(24, 12), nullable=True)
    prompt_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    completion_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    total_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    usage_known: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    price_snapshot: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    finish_reason: Mapped[str | None] = mapped_column(String(100), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(80), nullable=True)
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    retryable: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
