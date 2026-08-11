from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Literal

from app.core.config import Settings
from app.core.network_policy import assert_network_allowed


class ModelGatewayError(RuntimeError):
    pass


@dataclass(frozen=True)
class ModelChatResult:
    content: str
    model: str
    raw: dict[str, Any]


@dataclass(frozen=True)
class ModelToolCall:
    id: str
    name: str
    arguments: dict[str, object]


@dataclass(frozen=True)
class ModelAgentDecision:
    action: Literal["call_tool", "finish", "request_confirmation", "fail"]
    reason_codes: tuple[str, ...]
    evidence_refs: tuple[str, ...]
    decision_summary: str
    tool_call: ModelToolCall | None
    final_answer: str | None


AgentDecision = ModelAgentDecision


@dataclass(frozen=True)
class ModelAgentResponse:
    decision: ModelAgentDecision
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

    def chat_with_tools(
        self,
        *,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
        model: str | None = None,
    ) -> ModelAgentResponse:
        selected_model = model or self.settings.active_model_chat_model
        payload = {
            "model": selected_model,
            "messages": messages,
            "temperature": 0.0,
            "tools": [self._openai_tool(tool) for tool in tools],
            "tool_choice": "auto",
        }
        raw = self._post_json(
            self.settings.model_chat_path,
            payload,
            timeout_seconds=min(
                self.settings.active_model_timeout_seconds,
                self.settings.codeagent_agent_model_timeout_seconds,
            ),
        )
        message = (raw.get("choices") or [{}])[0].get("message") or {}
        if not isinstance(message, dict):
            raise ModelGatewayError("Model response message is invalid.")
        decision = self._parse_agent_decision(message)
        return ModelAgentResponse(
            decision=decision,
            model=str(raw.get("model") or selected_model),
            raw=raw,
        )

    @staticmethod
    def _openai_tool(tool: dict[str, object]) -> dict[str, object]:
        if tool.get("type") == "function" and isinstance(tool.get("function"), dict):
            return dict(tool)
        return {
            "type": "function",
            "function": {
                "name": str(tool.get("name") or ""),
                "description": str(tool.get("description") or ""),
                "parameters": dict(tool.get("input_schema") or {}),
            },
        }

    @classmethod
    def _parse_agent_decision(cls, message: dict[str, object]) -> ModelAgentDecision:
        raw_tool_calls = message.get("tool_calls") or []
        if raw_tool_calls:
            if not isinstance(raw_tool_calls, list) or len(raw_tool_calls) != 1:
                raise ModelGatewayError("Model must request exactly one tool per turn.")
            raw_call = raw_tool_calls[0]
            if not isinstance(raw_call, dict) or set(raw_call) - {
                "id",
                "index",
                "type",
                "function",
            }:
                raise ModelGatewayError("Model tool call contains unknown fields.")
            call_index = raw_call.get("index")
            if call_index is not None and (
                isinstance(call_index, bool)
                or not isinstance(call_index, int)
                or call_index < 0
            ):
                raise ModelGatewayError("Model tool call index must be a non-negative integer.")
            function = raw_call.get("function")
            if raw_call.get("type") not in {None, "function"}:
                raise ModelGatewayError("Model tool call type must be function.")
            if not isinstance(function, dict) or set(function) - {"name", "arguments"}:
                raise ModelGatewayError("Model function call contains unknown fields.")
            arguments = cls._parse_tool_arguments(function.get("arguments"))
            tool_call = ModelToolCall(
                id=str(raw_call.get("id") or ""),
                name=str(function.get("name") or ""),
                arguments=arguments,
            )
            return ModelAgentDecision(
                action="call_tool",
                reason_codes=("MODEL_REQUESTED_TOOL",),
                evidence_refs=(),
                decision_summary=f"Model requested {tool_call.name}."[:500],
                tool_call=tool_call,
                final_answer=None,
            )

        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ModelGatewayError("Model response has neither a tool call nor a decision.")
        try:
            raw_decision = json.loads(content)
        except json.JSONDecodeError:
            # Native OpenAI-compatible tool calling uses ``tool_calls`` for an
            # action and ordinary assistant content for a direct answer.  A
            # plain answer is safe to interpret as ``finish`` because it can
            # never trigger a side effect and still passes through the Runtime
            # verifier before becoming a terminal result.
            return ModelAgentDecision(
                action="finish",
                reason_codes=("MODEL_DIRECT_ANSWER",),
                evidence_refs=(),
                decision_summary="Model returned a direct final answer.",
                tool_call=None,
                final_answer=content.strip(),
            )
        if not isinstance(raw_decision, dict):
            raise ModelGatewayError("Model decision must be a JSON object.")
        allowed = {
            "turn",
            "action",
            "reason_codes",
            "evidence_refs",
            "decision_summary",
            "tool_call",
            "final_answer",
        }
        unknown = set(raw_decision) - allowed
        if unknown:
            raise ModelGatewayError(f"Model decision contains unknown fields: {sorted(unknown)}")
        turn = raw_decision.get("turn")
        if turn is not None and (
            isinstance(turn, bool) or not isinstance(turn, int) or not 1 <= turn <= 50
        ):
            raise ModelGatewayError("Model decision turn must be an integer from 1 to 50.")
        action = str(raw_decision.get("action") or "")
        if action not in {"call_tool", "finish", "request_confirmation", "fail"}:
            raise ModelGatewayError("Model decision action is invalid.")
        summary = str(raw_decision.get("decision_summary") or "").strip()
        if not summary or len(summary) > 500:
            raise ModelGatewayError("Model decision_summary must contain 1 to 500 characters.")
        reason_codes = cls._string_tuple(raw_decision.get("reason_codes"), "reason_codes")
        evidence_refs = cls._string_tuple(raw_decision.get("evidence_refs"), "evidence_refs")
        raw_call = raw_decision.get("tool_call")
        tool_call = None
        if raw_call is not None:
            if not isinstance(raw_call, dict) or set(raw_call) - {"id", "name", "arguments"}:
                raise ModelGatewayError("Structured tool_call is invalid or contains unknown fields.")
            tool_call = ModelToolCall(
                id=str(raw_call.get("id") or ""),
                name=str(raw_call.get("name") or ""),
                arguments=cls._parse_tool_arguments(raw_call.get("arguments")),
            )
        final_answer = raw_decision.get("final_answer")
        if final_answer is not None and not isinstance(final_answer, str):
            raise ModelGatewayError("final_answer must be a string or null.")
        if action == "call_tool" and tool_call is None:
            raise ModelGatewayError("call_tool decision requires tool_call.")
        if action != "call_tool" and tool_call is not None:
            raise ModelGatewayError("Only call_tool decisions may include tool_call.")
        if action == "finish" and not str(final_answer or "").strip():
            raise ModelGatewayError("finish decision requires final_answer.")
        return ModelAgentDecision(
            action=action,  # type: ignore[arg-type]
            reason_codes=reason_codes,
            evidence_refs=evidence_refs,
            decision_summary=summary,
            tool_call=tool_call,
            final_answer=final_answer,
        )

    @staticmethod
    def _parse_tool_arguments(value: object) -> dict[str, object]:
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except json.JSONDecodeError as exc:
                raise ModelGatewayError("Model tool arguments are not valid JSON.") from exc
        if not isinstance(value, dict):
            raise ModelGatewayError("Model tool arguments must be a JSON object.")
        return dict(value)

    @staticmethod
    def _string_tuple(value: object, field: str) -> tuple[str, ...]:
        if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
            raise ModelGatewayError(f"{field} must be an array of non-empty strings.")
        if len(value) > 20:
            raise ModelGatewayError(f"{field} contains too many entries.")
        return tuple(value)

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

    def _post_json(
        self,
        path: str,
        payload: dict[str, object],
        *,
        timeout_seconds: int | None = None,
    ) -> dict[str, Any]:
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
                with urllib.request.urlopen(
                    request,
                    timeout=timeout_seconds or self.settings.active_model_timeout_seconds,
                ) as response:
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
    active_settings = settings or _runtime_settings()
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
    active_settings = settings or _runtime_settings()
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


def get_model_gateway() -> ModelGateway:
    from app.core.runtime import get_runtime

    return get_runtime().model_gateway


def _runtime_settings() -> Settings:
    from app.core.runtime import get_runtime

    return get_runtime().settings
