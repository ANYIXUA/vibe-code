from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from app.core.config import Settings, get_settings
from app.core.network_policy import assert_network_allowed


class ModelGatewayError(RuntimeError):
    pass


@dataclass(frozen=True)
class ModelChatResult:
    content: str
    model: str
    raw: dict[str, Any]


@dataclass(frozen=True)
class ModelEmbeddingResult:
    embeddings: list[list[float]]
    model: str
    raw: dict[str, Any]


@dataclass(frozen=True)
class ModelRerankResult:
    results: list[dict[str, object]]
    model: str
    raw: dict[str, Any]


class ModelGateway:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    @property
    def enabled(self) -> bool:
        return self.settings.model_has_api_key

    def feature_enabled(self, feature_flag: str) -> bool:
        return bool(getattr(self.settings, feature_flag)) and self.enabled

    def chat(
        self,
        *,
        messages: list[dict[str, str]],
        model: str | None = None,
        temperature: float | None = None,
    ) -> ModelChatResult:
        payload = {
            "model": model or self.settings.active_model_chat_model,
            "messages": messages,
            "temperature": self.settings.active_model_temperature if temperature is None else temperature,
        }
        raw = self._post_json(self.settings.model_chat_path, payload)
        content = str((raw.get("choices") or [{}])[0].get("message", {}).get("content") or "").strip()
        if not content:
            raise ModelGatewayError("Model response content is empty.")
        return ModelChatResult(content=content, model=str(raw.get("model") or payload["model"]), raw=raw)

    def chat_json(self, *, messages: list[dict[str, str]], model: str | None = None) -> dict[str, Any]:
        result = self.chat(messages=messages, model=model, temperature=0.0)
        return json.loads(result.content)

    def embed(self, texts: list[str], model: str | None = None) -> ModelEmbeddingResult:
        if not self.settings.model_enable_embeddings:
            raise ModelGatewayError("Embedding interface is disabled.")
        payload = {
            "model": model or self.settings.active_model_embedding_model,
            "input": texts,
        }
        raw = self._post_json(self.settings.model_embeddings_path, payload)
        data = sorted(raw.get("data") or [], key=lambda item: int(item.get("index", 0)))
        embeddings = [self._coerce_embedding(item.get("embedding")) for item in data]
        return ModelEmbeddingResult(embeddings=embeddings, model=str(raw.get("model") or payload["model"]), raw=raw)

    def rerank(
        self,
        query: str,
        documents: list[str],
        *,
        model: str | None = None,
        top_n: int | None = None,
    ) -> ModelRerankResult:
        if not self.settings.model_enable_rerank:
            raise ModelGatewayError("Rerank interface is disabled.")
        payload: dict[str, object] = {
            "model": model or self.settings.active_model_rerank_model,
            "query": query,
            "documents": documents,
        }
        if top_n is not None:
            payload["top_n"] = top_n
        raw = self._post_json(self.settings.model_rerank_path, payload)
        results = [
            {
                "index": int(item.get("index", 0)),
                "score": float(item.get("relevance_score", item.get("score", 0.0))),
                "document": documents[int(item.get("index", 0))],
            }
            for item in raw.get("results", raw.get("data", []))
            if 0 <= int(item.get("index", 0)) < len(documents)
        ]
        return ModelRerankResult(results=results, model=str(raw.get("model") or payload["model"]), raw=raw)

    def _post_json(self, path: str, payload: dict[str, object]) -> dict[str, Any]:
        if not self.enabled:
            raise ModelGatewayError("MODEL_API_KEY or QWEN_API_KEY is not configured.")
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {self.settings.active_model_api_key}",
            "Content-Type": "application/json",
        }
        endpoint = self._endpoint(path)
        assert_network_allowed(endpoint)
        last_error: Exception | None = None
        for attempt in range(max(1, self.settings.active_model_max_retries + 1)):
            try:
                request = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
                with urllib.request.urlopen(request, timeout=self.settings.active_model_timeout_seconds) as response:
                    return json.loads(response.read().decode("utf-8"))
            except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, ModelGatewayError) as exc:
                last_error = exc
                if attempt >= self.settings.active_model_max_retries:
                    break
                time.sleep(min(2.0, 0.3 * (attempt + 1)))
        raise ModelGatewayError(f"Model request failed: {last_error}")

    def _endpoint(self, path: str) -> str:
        if path.startswith(("http://", "https://")):
            return path
        return f"{self.settings.active_model_base_url.rstrip('/')}/{path.lstrip('/')}"

    @staticmethod
    def _coerce_embedding(value: object) -> list[float]:
        if not isinstance(value, list):
            raise ModelGatewayError("Embedding response item is missing a numeric vector.")
        return [float(item) for item in value]


def evaluate_model_governance(settings: Settings | None = None) -> dict[str, object]:
    active_settings = settings or get_settings()
    missing_controls: list[str] = []

    if not active_settings.model_has_api_key:
        missing_controls.append("model_not_configured")
    if not active_settings.active_model_base_url.strip():
        missing_controls.append("base_url")
    if not active_settings.active_model_chat_model.strip():
        missing_controls.append("chat_model")
    if active_settings.model_prompt_redaction.strip().lower() not in {"basic", "strict"}:
        missing_controls.append("prompt_redaction")
    if active_settings.model_max_prompt_tokens <= 0:
        missing_controls.append("max_prompt_tokens")
    if active_settings.model_daily_token_budget <= 0:
        missing_controls.append("daily_token_budget")
    if active_settings.model_monthly_cost_budget <= 0:
        missing_controls.append("monthly_cost_budget")
    if not active_settings.model_circuit_breaker_enabled:
        missing_controls.append("circuit_breaker")
    if not active_settings.model_fallback_enabled:
        missing_controls.append("fallback")
    if not active_settings.model_audit_enabled:
        missing_controls.append("audit")

    return {
        "status": "passed" if not missing_controls else "warning",
        "ready_for_pilot": not missing_controls,
        "missing_controls": missing_controls,
        "controls": {
            "prompt_redaction": active_settings.model_prompt_redaction.strip().lower(),
            "max_prompt_tokens": active_settings.model_max_prompt_tokens,
            "daily_token_budget": active_settings.model_daily_token_budget,
            "monthly_cost_budget": active_settings.model_monthly_cost_budget,
            "circuit_breaker_enabled": active_settings.model_circuit_breaker_enabled,
            "fallback_enabled": active_settings.model_fallback_enabled,
            "audit_enabled": active_settings.model_audit_enabled,
        },
    }


def model_status(settings: Settings | None = None) -> dict[str, object]:
    active_settings = settings or get_settings()
    chat_model = active_settings.active_model_chat_model
    embedding_model = active_settings.active_model_embedding_model
    rerank_model = active_settings.active_model_rerank_model
    return {
        "provider": active_settings.model_provider_name,
        "base_url": active_settings.active_model_base_url,
        "model": chat_model,
        "chat_model": chat_model,
        "embedding_model": embedding_model,
        "rerank_model": rerank_model,
        "api_key_configured": active_settings.model_has_api_key,
        "interfaces": {
            "chat": active_settings.model_chat_path,
            "embeddings": active_settings.model_embeddings_path,
            "rerank": active_settings.model_rerank_path,
        },
        "features": {
            "intent_router": active_settings.qwen_enable_intent_router,
            "query_rewrite": active_settings.qwen_enable_query_rewrite,
            "writer": active_settings.qwen_enable_writer,
            "code_analyst": active_settings.qwen_enable_code_analyst,
            "reviewer": active_settings.qwen_enable_reviewer,
            "text2sql": active_settings.qwen_enable_text2sql,
            "embeddings": active_settings.model_enable_embeddings,
            "rerank": active_settings.model_enable_rerank,
        },
        "governance": evaluate_model_governance(active_settings),
    }


@lru_cache(maxsize=1)
def get_model_gateway() -> ModelGateway:
    return ModelGateway(get_settings())
