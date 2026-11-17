"""准入与结算事务均不包含提供方 I/O。"""
from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
import math
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from typing import Any

from sqlalchemy import select, text, func, or_
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import Settings
from app.core.codeagent_limits import MAX_TASK_TOKENS
from app.db.model_call import ModelCall, ModelQuotaBucket
from app.services.model_errors import ModelGatewayError


@dataclass(frozen=True)
class ModelCallContext:
    task_id: str | None = None
    turn: int | None = None
    attempt: int | None = None
    execution_claim_id: str | None = None
    deadline: float | None = None
    task_token_budget: int | None = None
    task_cost_budget: float | None = None
    # 仅由通过任务边界校验的 Gateway 绑定，经内部 stdio 传递；不属于模型工具入参。
    tenant_id: str | None = None
    tool_call_id: str | None = None
    permission_tags: tuple[str, ...] | None = None
    attachment_refs: tuple[str, ...] | None = None
    attachment_bytes: int | None = None


_context: ContextVar[ModelCallContext] = ContextVar("model_call_context", default=ModelCallContext())


# 继承调用身份并收紧截止时间和同任务预算，退出上下文后恢复原绑定。
@contextmanager
def model_call_context(*, task_id=None, turn=None, attempt=None, execution_claim_id=None,
                       deadline_seconds: float | None = None,
                       task_token_budget=None, task_cost_budget=None,
                       tenant_id=None, tool_call_id=None, permission_tags=None,
                       attachment_refs=None, attachment_bytes=None):
    inherited = _context.get()
    deadline = None if deadline_seconds is None else time.monotonic() + max(0, deadline_seconds)
    if inherited.deadline is not None:
        deadline = inherited.deadline if deadline is None else min(deadline, inherited.deadline)
    # 在新旧正数预算中取更严格者，兼容未设置的限制。
    def tighter(new, old):
        enabled = [value for value in (new, old) if value is not None and value > 0]
        return min(enabled) if enabled else new if new is not None else old
    same_task = task_id is None or task_id == inherited.task_id
    token = _context.set(ModelCallContext(
        task_id if task_id is not None else inherited.task_id,
        turn if turn is not None else inherited.turn,
        attempt if attempt is not None else inherited.attempt,
        execution_claim_id if execution_claim_id is not None else inherited.execution_claim_id,
        deadline, tighter(task_token_budget, inherited.task_token_budget if same_task else None),
        tighter(task_cost_budget, inherited.task_cost_budget if same_task else None),
        tenant_id if tenant_id is not None else inherited.tenant_id if same_task else None,
        tool_call_id if tool_call_id is not None else inherited.tool_call_id if same_task else None,
        tuple(permission_tags) if permission_tags is not None else inherited.permission_tags if same_task else None,
        tuple(attachment_refs) if attachment_refs is not None else inherited.attachment_refs if same_task else None,
        attachment_bytes if attachment_bytes is not None else inherited.attachment_bytes if same_task else None))
    try:
        yield
    finally:
        _context.reset(token)


# 读取当前上下文绑定的任务、轮次及模型预算限制。
def current_model_context() -> ModelCallContext:
    return _context.get()


def remaining_execution_seconds() -> float | None:
    """读取共享截止时间；同步 I/O 只能在调用前后协作检查，不能被强行中断。"""
    deadline = current_model_context().deadline
    if deadline is None:
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Execution deadline exceeded.")
    return remaining


MODEL_CONTEXT_TRANSPORT_KEY = '__codeagent_model_budget_context'


# 校验内部传输的模型预算元数据，再以只收紧预算的方式绑定当前调用上下文。
@contextmanager
def received_model_context(raw):
    """内部 stdio 元数据：绑定预算与已验证的检索身份，不替代 Gateway 授权。"""
    if raw is None:
        yield
        return
    try:
        context = ModelCallContext(**raw)
        trace_values = (context.tenant_id, context.tool_call_id, context.permission_tags)
        if any(value is not None for value in trace_values):
            if (not isinstance(context.tenant_id, str) or not 1 <= len(context.tenant_id.strip()) <= 100
                    or not isinstance(context.tool_call_id, str) or not 1 <= len(context.tool_call_id.strip()) <= 120
                    or not isinstance(context.permission_tags, (list, tuple))
                    or any(not isinstance(tag, str) or not tag.strip() for tag in context.permission_tags)):
                raise ValueError('Invalid task execution context')
        if (not isinstance(context.task_id, str) or not 1 <= len(context.task_id) <= 36
                or any(value is not None and (type(value) is not int or value < 1)
                       for value in (context.turn, context.attempt, context.task_token_budget))
                or context.task_token_budget is None or context.task_token_budget > MAX_TASK_TOKENS
                or context.task_cost_budget is None or type(context.task_cost_budget) not in (int, float)
                or not math.isfinite(context.task_cost_budget) or context.task_cost_budget < 0
                or (context.execution_claim_id is not None and
                    (not isinstance(context.execution_claim_id, str) or len(context.execution_claim_id) > 64))
                or (context.deadline is not None and (type(context.deadline) not in (int, float)
                    or not math.isfinite(context.deadline) or context.deadline <= 0))):
            raise ValueError('Invalid task model budget context')
    except (TypeError, ValueError):
        raise ValueError('Invalid task model budget context') from None
    with model_call_context(task_id=context.task_id, turn=context.turn, attempt=context.attempt,
            execution_claim_id=context.execution_claim_id,
            tenant_id=context.tenant_id, tool_call_id=context.tool_call_id, permission_tags=context.permission_tags,
            task_token_budget=context.task_token_budget, task_cost_budget=context.task_cost_budget,
            deadline_seconds=None if context.deadline is None else max(0, context.deadline - time.monotonic())):
        yield


_SENSITIVE_KEY = re.compile(r"(?i)(?:password|passwd|secret|api[_-]?key|access[_-]?token|authorization|credential)")
_ASSIGNMENT = re.compile(r'''(?ix)(["']?(?:password|passwd|secret|api[_-]?key|access[_-]?token|token|authorization)["']?\s*[:=]\s*)(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s,;}]+)''')
_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_URI_AUTH = re.compile(r"(?i)([a-z][a-z0-9+.-]*://)[^\s/@]+:[^\s/@]+@")


# 递归遮罩凭据及可选个人信息，同时保留工具模式的字段结构。
def redact_payload(value: Any, mode: str, *, schema: bool = False) -> Any:
    if mode not in {"basic", "strict"}:
        return value
    if isinstance(value, dict):
        return {key: "[REDACTED]" if not schema and key != 'tools' and _SENSITIVE_KEY.search(str(key))
                else redact_payload(item, mode, schema=schema or key == 'tools')
                for key, item in value.items()}
    if isinstance(value, list):
        return [redact_payload(item, mode, schema=schema) for item in value]
    if not isinstance(value, str):
        return value
    value = _ASSIGNMENT.sub(lambda match: match[1] + "[REDACTED]", value)
    value = _BEARER.sub("Bearer [REDACTED]", value)
    value = _URI_AUTH.sub(lambda match: match[1] + "[REDACTED]@", value)
    value = re.sub(r"\bsk-[A-Za-z0-9_-]{8,}\b", "[REDACTED]", value)
    if mode == "strict":
        value = re.sub(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b", "[REDACTED]", value)
        value = re.sub(r"(?<!\d)(?:1[3-9]\d{9}|\d{17}[\dXx])(?!\d)", "[REDACTED]", value)
    return value


# 校验当前模型单价、币种及版本，返回可持久化的价格快照。
def price_for(settings: Settings, model: str) -> dict[str, str] | None:
    raw = settings.model_price_catalog.get(f"{settings.model_provider_name}/{model}")
    if not isinstance(raw, dict):
        return None
    try:
        rates = [Decimal(str(raw[name])) for name in ("input_per_million", "output_per_million")]
        if any(not rate.is_finite() or rate < 0 for rate in rates):
            return None
    except (KeyError, InvalidOperation, ValueError):
        return None
    if raw.get("currency") != settings.model_budget_currency or not raw.get("version"):
        return None
    return {"input_per_million": str(rates[0]), "output_per_million": str(rates[1]),
            "currency": str(raw["currency"]), "version": str(raw["version"])}


# 按价格快照计算输入输出成本，并向上取整到固定精度。
def cost_for(price: dict[str, str] | None, prompt: int, completion: int) -> Decimal | None:
    if price is None:
        return None
    cost = (Decimal(price["input_per_million"]) * prompt + Decimal(price["output_per_million"]) * completion) / 1_000_000
    return cost.quantize(Decimal("0.000000000001"), rounding=ROUND_CEILING)


# 校验提供方 token 用量及合计一致性，无法可靠解释时返回未知。
def known_usage(raw: dict[str, Any] | None, interface: str) -> tuple[int, int] | None:
    usage = raw.get("usage") if isinstance(raw, dict) else None
    if not isinstance(usage, dict):
        return None
    prompt = usage.get("prompt_tokens", usage.get("input_tokens"))
    completion = usage.get("completion_tokens", usage.get("output_tokens"))
    if interface != "chat":
        prompt = usage.get("total_tokens") if prompt is None else prompt
        completion = 0 if completion is None else completion
    if any(isinstance(value, bool) or not isinstance(value, int) or value < 0 for value in (prompt, completion)):
        return None
    total = usage.get("total_tokens")
    if total is not None and (isinstance(total, bool) or not isinstance(total, int) or total != prompt + completion):
        return None
    return prompt, completion


class ModelAccounting:
    # 绑定计费配置与可选会话工厂，供独立短事务使用。
    def __init__(self, settings: Settings, session_factory=None):
        self.settings = settings
        self.session_factory = session_factory

    # 建立独立计费事务并统一提交回滚，将数据库不可用转换为稳定网关错误。
    @contextmanager
    def _transaction(self):
        try:
            factory = self.session_factory
            if factory is None:
                from app.core.runtime import get_runtime
                factory = get_runtime().session_factory
            with factory() as db:
                if db.get_bind().dialect.name == "sqlite":
                    db.execute(text("BEGIN IMMEDIATE"))
                try:
                    yield db
                    db.commit()
                except BaseException:
                    db.rollback()
                    raise
        except ModelGatewayError:
            raise
        except (SQLAlchemyError, RuntimeError) as exc:
            raise ModelGatewayError("Durable model accounting is unavailable.", code="model_accounting_unavailable") from exc

    # 按排序后的键创建并锁定配额桶，统一准入与结算的加锁顺序。
    @staticmethod
    def _lock_buckets(db, keys):
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert
        dialect = db.get_bind().dialect.name
        if dialect not in {"sqlite", "postgresql"}:
            raise ModelGatewayError("Accounting requires SQLite or PostgreSQL.", code="model_accounting_unavailable")
        insert = sqlite_insert if dialect == "sqlite" else pg_insert
        for key in sorted(keys):
            db.execute(insert(ModelQuotaBucket).values(key=key, charged_tokens=0, charged_cost=Decimal(0)).on_conflict_do_nothing(index_elements=["key"]))
        return {bucket.key: bucket for bucket in db.scalars(select(ModelQuotaBucket).where(ModelQuotaBucket.key.in_(keys)).order_by(ModelQuotaBucket.key).with_for_update())}

    # 在提供方请求前锁定配额桶并保守预留用量，超出任务或全局预算即拒绝。
    def reserve(self, *, payload, body, interface, invocation_id, provider_attempt, endpoint=None) -> str:
        # 使用 UTF-8 字节数加协议开销保守估算，不视为特定分词器的精确 token 数。
        prompt = len(body) + 32
        output = int(payload.get("max_tokens", 0))
        if self.settings.model_max_prompt_tokens > 0 and prompt > self.settings.model_max_prompt_tokens:
            raise ModelGatewayError("Model prompt budget exceeded.", code="model_prompt_budget_exceeded")
        model = str(payload["model"])
        price = price_for(self.settings, model)
        context = current_model_context()
        task_tokens = min(context.task_token_budget or self.settings.model_task_token_budget,
                          self.settings.model_task_token_budget)
        enabled_costs = [value for value in (context.task_cost_budget, self.settings.model_task_cost_budget)
                         if value is not None and value > 0]
        task_cost = min(enabled_costs) if enabled_costs else 0
        if (self.settings.model_monthly_cost_budget > 0 or (context.task_id and task_cost > 0)) and price is None:
            raise ModelGatewayError("Model cost budget requires a known price snapshot.", code="model_pricing_unavailable")
        cost = cost_for(price, prompt, output)
        now = datetime.now(timezone.utc)
        day = f"global:day:{now:%Y-%m-%d}"
        month = f"global:month:{now:%Y-%m}:{self.settings.model_budget_currency}"
        task_keys = self._task_keys(context.task_id, self.settings.model_budget_currency)
        call_id = str(uuid.uuid4())
        with self._transaction() as db:
            # 先锁所有相关桶再判断与增加用量，保证并发准入不会突破配额。
            buckets = self._lock_buckets(db, [day, month, *task_keys])
            from app.db.models import CodeAgentAttachmentTask
            if context.attachment_refs is not None or (context.task_id and db.get(CodeAgentAttachmentTask, context.task_id)):
                from app.services.codeagent_attachments import validate_attachment_model_request
                validate_attachment_model_request(db, self.settings, context, endpoint, model, interface)
            if task_keys:
                self._sync_task_charges(db, buckets, context.task_id, task_keys)
                if task_cost > 0 and db.scalar(select(ModelCall.id).where(
                        ModelCall.task_id == context.task_id, ModelCall.charged_tokens > 0,
                        or_(ModelCall.charged_cost.is_(None), ~ModelCall.month_bucket.endswith(':' + self.settings.model_budget_currency))).limit(1)):
                    raise ModelGatewayError('Prior task cost is unknown or uses another currency.', code='model_pricing_unavailable')
                if buckets[task_keys[0]].charged_tokens + prompt + output > task_tokens:
                    raise ModelGatewayError('Task model token budget exhausted.', code='model_task_token_budget_exceeded')
                if task_cost > 0 and buckets[task_keys[1]].charged_cost + (cost or 0) > Decimal(str(task_cost)):
                    raise ModelGatewayError('Task model cost budget exhausted.', code='model_task_cost_budget_exceeded')
                buckets[task_keys[0]].charged_tokens += prompt + output
                buckets[task_keys[1]].charged_cost += cost or 0
            if self.settings.model_daily_token_budget > 0 and buckets[day].charged_tokens + prompt + output > self.settings.model_daily_token_budget:
                raise ModelGatewayError("Daily model token budget exhausted.", code="model_token_budget_exceeded")
            if self.settings.model_monthly_cost_budget > 0 and buckets[month].charged_cost + (cost or 0) > Decimal(str(self.settings.model_monthly_cost_budget)):
                raise ModelGatewayError("Monthly model cost budget exhausted.", code="model_cost_budget_exceeded")
            buckets[day].charged_tokens += prompt + output
            buckets[month].charged_cost += cost or 0
            db.add(ModelCall(id=call_id, invocation_id=invocation_id, task_id=context.task_id, turn=context.turn,
                attempt=context.attempt, execution_claim_id=context.execution_claim_id, provider_attempt=provider_attempt,
                provider=self.settings.model_provider_name, model=model, interface=interface, status="reserved",
                day_bucket=day, month_bucket=month, request_hash=hashlib.sha256(body).hexdigest(),
                attachment_request=({"endpoint": endpoint, "refs": list(context.attachment_refs),
                    "text_bytes": context.attachment_bytes, "body_bytes": len(body)}
                    if context.attachment_refs is not None else None),
                reserved_tokens=prompt + output, reserved_cost=cost, charged_tokens=prompt + output,
                charged_cost=cost, price_snapshot=price, usage_known=False))
        return call_id

    # 为任务生成 token 与币种相关成本桶的持久化键。
    @staticmethod
    def _task_keys(task_id, currency):
        return [f'task:{task_id}:tokens', f'task:{task_id}:cost:{currency}'] if task_id else []

    # 在已锁定任务配额桶后从调用账本重算累计用量，兼容历史记录。
    @staticmethod
    def _sync_task_charges(db, buckets, task_id, keys):
        # 读取持久化调用账本前已锁定任务配额桶，同时计入任务配额引入前的历史调用。
        buckets[keys[0]].charged_tokens = db.scalar(select(func.coalesce(func.sum(ModelCall.charged_tokens), 0)).where(ModelCall.task_id == task_id))
        currency = keys[1].rsplit(':', 1)[-1]
        buckets[keys[1]].charged_cost = db.scalar(select(func.coalesce(func.sum(ModelCall.charged_cost), 0)).where(
            ModelCall.task_id == task_id, ModelCall.month_bucket.endswith(':' + currency)))

    # 按可靠提供方用量校正预留，仅确认未发送时释放全部额度，未知消耗保留预留。
    def settle(self, call_id, *, raw=None, error=None, latency_ms=0, request_sent=True):
        with self._transaction() as db:
            # 与准入保持一致，先按固定顺序锁定配额桶，再锁调用记录。
            existing = db.get(ModelCall, call_id)
            task_keys = self._task_keys(existing.task_id, existing.month_bucket.rsplit(':', 1)[-1])
            buckets = self._lock_buckets(db, [existing.day_bucket, existing.month_bucket, *task_keys])
            if task_keys:
                self._sync_task_charges(db, buckets, existing.task_id, task_keys)
            call = db.scalar(select(ModelCall).where(ModelCall.id == call_id).with_for_update().execution_options(populate_existing=True))
            if call.status != "reserved":
                return
            # 只有本地发送前边界可以证明零消耗。
            # 传输失败和提供方错误若没有可靠用量报告，仍保留原预留额度。
            usage = known_usage(raw, call.interface) if request_sent else (0, 0)
            if usage is not None:
                call.prompt_tokens, call.completion_tokens = usage
                call.total_tokens = sum(usage)
                call.usage_known = True
                call.charged_tokens = call.total_tokens
                call.charged_cost = cost_for(call.price_snapshot, *usage) if request_sent else Decimal(0)
                buckets[call.day_bucket].charged_tokens += call.charged_tokens - call.reserved_tokens
                buckets[call.month_bucket].charged_cost += (call.charged_cost or 0) - (call.reserved_cost or 0)
                if task_keys:
                    buckets[task_keys[0]].charged_tokens += call.charged_tokens - call.reserved_tokens
                    buckets[task_keys[1]].charged_cost += (call.charged_cost or 0) - (call.reserved_cost or 0)
            call.status = "failed" if error else "succeeded"
            if call.attachment_request is not None:
                call.attachment_request = {**call.attachment_request, "request_sent": request_sent}
            call.latency_ms = latency_ms
            call.completed_at = datetime.now(timezone.utc)
            if error:
                call.error_code, call.http_status, call.retryable = error.code, error.status, error.retryable
            if raw is not None:
                call.response_hash = hashlib.sha256(json.dumps(raw, sort_keys=True).encode()).hexdigest()
                choices = raw.get("choices")
                if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                    call.finish_reason = str(choices[0].get("finish_reason") or "")[:100] or None
