"""Single-run configuration and model accounting for the local CLI."""
from __future__ import annotations

import math
import time
from dataclasses import dataclass
from decimal import Decimal
from threading import Lock
from urllib.parse import urlsplit

from app.core.config import Settings
from app.services.model_errors import ModelGatewayError
from app.services.model_gateway import ModelGateway
from app.services.model_governance import cost_for, current_model_context, known_usage, price_for


class LocalConfigurationError(ValueError):
    """The local model cannot start with the supplied configuration."""


@dataclass
class _LocalModelCall:
    invocation_id: str
    provider_attempt: int
    interface: str
    price: dict[str, str] | None
    charged_tokens: int
    charged_cost: Decimal | None
    status: str = "reserved"
    latency_ms: int = 0
    error_code: str | None = None


class LocalModelAccounting:
    def __init__(self, settings: Settings, *, deadline: float | None = None):
        self.settings = settings
        self.deadline = deadline
        self.calls: dict[str, _LocalModelCall] = {}
        self.charged_tokens = 0
        self.charged_cost = Decimal(0)
        self._unpriced_calls = 0
        self._lock = Lock()

    def reserve(self, *, payload, body, interface, invocation_id, provider_attempt, endpoint=None) -> str:
        settings = self.settings
        context = current_model_context()
        prompt = len(body) + 32
        completion = int(payload.get("max_tokens", 0))
        tokens = prompt + completion
        price = price_for(settings, str(payload["model"]))
        cost = cost_for(price, prompt, completion)
        token_budget = min(context.task_token_budget or settings.model_task_token_budget,
                           settings.model_task_token_budget)
        enabled_costs = [value for value in (context.task_cost_budget, settings.model_task_cost_budget)
                         if value is not None and value > 0]
        cost_budget = Decimal(str(min(enabled_costs))) if enabled_costs else None
        with self._lock:
            now = time.monotonic()
            if any(deadline is not None and now >= deadline
                   for deadline in (self.deadline, context.deadline)):
                raise ModelGatewayError("Model request deadline exceeded.", code="model_deadline_exceeded")
            if settings.model_max_prompt_tokens > 0 and prompt > settings.model_max_prompt_tokens:
                raise ModelGatewayError("Model prompt budget exceeded.", code="model_prompt_budget_exceeded")
            if self.charged_tokens + tokens > token_budget:
                raise ModelGatewayError("Task model token budget exhausted.", code="model_task_token_budget_exceeded")
            if cost_budget is not None:
                if cost is None or self._unpriced_calls:
                    raise ModelGatewayError("Model cost budget requires known prices.", code="model_pricing_unavailable")
                if self.charged_cost + cost > cost_budget:
                    raise ModelGatewayError("Task model cost budget exhausted.", code="model_task_cost_budget_exceeded")
            call_id = str(len(self.calls) + 1)
            self.calls[call_id] = _LocalModelCall(invocation_id, provider_attempt, interface, price, tokens, cost)
            self.charged_tokens += tokens
            self.charged_cost += cost or 0
            self._unpriced_calls += int(cost is None)
        return call_id

    def settle(self, call_id, *, raw=None, error=None, latency_ms=0, request_sent=True):
        with self._lock:
            call = self.calls[call_id]
            if call.status != "reserved":
                return
            usage = known_usage(raw, call.interface) if request_sent else (0, 0)
            if usage is not None:
                tokens = sum(usage)
                cost = cost_for(call.price, *usage) if request_sent else Decimal(0)
                self.charged_tokens += tokens - call.charged_tokens
                self.charged_cost += (cost or 0) - (call.charged_cost or 0)
                self._unpriced_calls -= int(call.charged_cost is None and cost is not None)
                call.charged_tokens = tokens
                call.charged_cost = cost
            call.status = "failed" if error else "succeeded"
            call.latency_ms = latency_ms
            call.error_code = error.code if error else None


def _is_http_url(value: str) -> bool:
    try:
        parsed = urlsplit(value)
        port = parsed.port
        return (parsed.scheme in {"http", "https"} and bool(parsed.hostname)
                and (port is None or port > 0) and parsed.username is None
                and not parsed.fragment and not any(char.isspace() for char in value))
    except ValueError:
        return False


def build_local_model(settings: Settings, *, deadline: float | None = None) -> ModelGateway:
    if not settings.model_has_api_key or any(ord(char) < 32 for char in settings.active_model_api_key):
        raise LocalConfigurationError("Configure MODEL_API_KEY (or QWEN_API_KEY) for the local model.")
    if not settings.active_model_chat_model:
        raise LocalConfigurationError("Configure MODEL_CHAT_MODEL for the local model.")
    if not _is_http_url(settings.active_model_base_url):
        raise LocalConfigurationError("Configure an absolute HTTP or HTTPS MODEL_BASE_URL.")
    if settings.model_task_cost_budget > 0 and price_for(settings, settings.active_model_chat_model) is None:
        raise LocalConfigurationError("MODEL_TASK_COST_BUDGET requires a matching MODEL_PRICE_CATALOG entry.")
    if deadline is not None and not math.isfinite(deadline):
        raise LocalConfigurationError("The local model requires a finite deadline.")
    if settings.model_prompt_redaction.strip().lower() not in {"basic", "strict"}:
        settings = settings.model_copy(update={"model_prompt_redaction": "basic"})
    gateway = ModelGateway(settings, accounting=LocalModelAccounting(settings, deadline=deadline), deadline=deadline)
    path = settings.model_chat_path
    if not path.strip() or (":" in path.split("/", 1)[0] and not _is_http_url(path)) or not _is_http_url(gateway._endpoint(path)):
        raise LocalConfigurationError("Configure a valid MODEL_CHAT_PATH for the local model.")
    return gateway
