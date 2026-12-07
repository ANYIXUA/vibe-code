from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from typing import Any, Literal

from app.core.config import Settings
from app.core.codeagent_limits import MAX_AGENT_TURNS
from app.core.network_policy import assert_network_allowed
from app.services.model_errors import ModelGatewayError, ModelOutputTruncated, ModelProtocolError
from app.services.codeagent_tool_claims import ToolExecutionClaim, parse_tool_claims
from app.services.model_governance import ModelAccounting, current_model_context, model_call_context, redact_payload, price_for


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
    tool_claims: tuple[ToolExecutionClaim, ...] = ()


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
    # 绑定模型配置与持久化计费器，使所有接口共享预算治理边界。
    def __init__(self, settings: Settings, *, session_factory=None, accounting=None,
                 deadline: float | None = None) -> None:
        self.settings = settings
        self.accounting = accounting if accounting is not None else ModelAccounting(settings, session_factory)
        self.deadline = deadline

    # 根据当前配置是否具有模型凭据判断网关可用性。
    @property
    def enabled(self) -> bool:
        return self.settings.model_has_api_key

    # 要求功能开关和模型凭据同时满足，才开放对应模型能力。
    def feature_enabled(self, feature_flag: str) -> bool:
        return bool(getattr(self.settings, feature_flag)) and self.enabled

    # 构造普通对话请求并提取非空文本，返回模型标识及原始响应。
    def chat(
        self,
        *,
        messages: list[dict[str, str]],
        model: str | None = None,
        temperature: float | None = None,
        max_output_tokens: int | None = None,
    ) -> ModelChatResult:
        payload = {
            "model": model or self.settings.active_model_chat_model,
            "messages": messages,
            "temperature": self.settings.active_model_temperature if temperature is None else temperature,
        }
        if max_output_tokens is not None:
            payload["max_tokens"] = max_output_tokens
        raw = self._post_json(self.settings.model_chat_path, payload)
        content = str((raw.get("choices") or [{}])[0].get("message", {}).get("content") or "").strip()
        if not content:
            raise ModelGatewayError("Model response content is empty.")
        return ModelChatResult(content=content, model=str(raw.get("model") or payload["model"]), raw=raw)

    # 以零温度调用对话接口，并将模型文本解析为 JSON。
    def chat_json(self, *, messages: list[dict[str, str]], model: str | None = None,
                  max_output_tokens: int | None = None) -> dict[str, Any]:
        result = self.chat(messages=messages, model=model, temperature=0.0,
                           max_output_tokens=max_output_tokens)
        return json.loads(result.content)

    # 发送原生工具定义，并将响应规范为单轮 Agent 决策。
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
        }
        if tools:
            payload['tools'] = [self._openai_tool(tool) for tool in tools]
            payload['tool_choice'] = 'auto'
            payload['parallel_tool_calls'] = False
        raw = self._post_json(
            self.settings.model_chat_path,
            payload,
            timeout_seconds=min(
                self.settings.active_model_timeout_seconds,
                self.settings.codeagent_agent_model_timeout_seconds,
            ),
        )
        decision = self._parse_agent_response(raw)
        return ModelAgentResponse(
            decision=decision,
            model=str(raw.get("model") or selected_model),
            raw=raw,
        )

    # 将内部 MCP 定义转换为 OpenAI 兼容函数工具格式，已规范的定义直接复制。
    def stream_chat_with_tools(
        self,
        *,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
        model: str | None = None,
        on_progress,
    ) -> ModelAgentResponse:
        from app.services.model_streaming import stream_chat_with_tools

        return stream_chat_with_tools(self, messages=messages, tools=tools, model=model, on_progress=on_progress)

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
    def _parse_agent_response(cls, raw: dict[str, Any]) -> ModelAgentDecision:
        choice = (raw.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        if choice.get("finish_reason") == "length":
            from app.services.model_streaming import VisibleText

            draft = ""
            if isinstance(message, dict) and not (message.get("tool_calls") or message.get("function_call")):
                content = message.get("content")
                if isinstance(content, str):
                    try:
                        draft = VisibleText().feed(content[:8192])
                    except ValueError:
                        pass
            raise ModelOutputTruncated(visible_draft=draft)
        if not isinstance(message, dict):
            raise ModelGatewayError("Model response message is invalid.")
        return cls._parse_agent_decision(message)

    # 严格解析单个原生工具调用或结构化决策，将普通文本答案转换为 finish。
    @classmethod
    def _parse_agent_decision(cls, message: dict[str, object]) -> ModelAgentDecision:
        try:
            return cls._parse_agent_message(message)
        except ModelGatewayError as exc:
            raise ModelProtocolError(str(exc)) from exc

    @classmethod
    def _parse_agent_message(cls, message: dict[str, object]) -> ModelAgentDecision:
        if not isinstance(message, dict):
            raise ModelGatewayError("Model assistant message must be an object.")
        raw_tool_calls = message.get("tool_calls")
        if raw_tool_calls is None:
            raw_tool_calls = []
        if not isinstance(raw_tool_calls, list):
            raise ModelGatewayError("Model tool_calls must be an array.")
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
            if raw_call.get("type") not in (None, "function"):
                raise ModelGatewayError("Model tool call type must be function.")
            if not isinstance(function, dict) or set(function) - {"name", "arguments"}:
                raise ModelGatewayError("Model function call contains unknown fields.")
            arguments = cls._parse_tool_arguments(function.get("arguments"))
            tool_call = ModelToolCall(
                id=cls._tool_identifier(raw_call.get("id"), "id"),
                name=cls._tool_identifier(function.get("name"), "name"),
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
        stripped = content.strip()
        if (stripped.startswith(('<tool_call>', '<function_call>')) or
                stripped.endswith(('</tool_call>', '</function_call>'))):
            raise ModelGatewayError('Model returned text tool-call markup instead of a final answer.')
        allowed = {
            "turn",
            "action",
            "reason_codes",
            "evidence_refs",
            "decision_summary",
            "tool_call",
            "final_answer",
            "tool_claims",
        }
        try:
            raw_decision = json.loads(content)
        except json.JSONDecodeError as exc:
            # 破损的结构化决策交给 Runtime 协议纠正，保留纯文本的直接回答路径。
            first_field = re.match(r'^\{\s*"([a-z_]+)"\s*:', stripped)
            if first_field and first_field.group(1) in allowed:
                raise ModelGatewayError("Model returned a malformed structured Agent decision.") from exc
            return ModelAgentDecision(
                action="finish",
                reason_codes=("MODEL_DIRECT_ANSWER",),
                evidence_refs=(),
                decision_summary="Model returned a direct final answer.",
                tool_call=None,
                final_answer=stripped,
            )
        if not isinstance(raw_decision, dict):
            raise ModelGatewayError("Model decision must be a JSON object.")
        unknown = set(raw_decision) - allowed
        if unknown:
            raise ModelGatewayError(f"Model decision contains unknown fields: {sorted(unknown)}")
        turn = raw_decision.get("turn")
        if turn is not None and (
            isinstance(turn, bool) or not isinstance(turn, int) or not 1 <= turn <= MAX_AGENT_TURNS
        ):
            raise ModelGatewayError(f"Model decision turn must be an integer from 1 to {MAX_AGENT_TURNS}.")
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
                id=cls._tool_identifier(raw_call.get("id"), "id"),
                name=cls._tool_identifier(raw_call.get("name"), "name"),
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
        tool_claims = parse_tool_claims(raw_decision.get("tool_claims", []))
        if tool_claims and action != "finish":
            raise ModelGatewayError("Only finish decisions may include tool_claims.")
        return ModelAgentDecision(
            action=action,  # type: ignore[arg-type]
            reason_codes=reason_codes,
            evidence_refs=evidence_refs,
            decision_summary=summary,
            tool_call=tool_call,
            final_answer=final_answer,
            tool_claims=tool_claims,
        )

    @staticmethod
    def _tool_identifier(value: object, field: str) -> str:
        # IDs are opaque bounded ASCII tokens; names follow the function-name grammar.
        pattern = r"[A-Za-z0-9_.:-]{1,200}" if field == "id" else r"[A-Za-z0-9_-]{1,64}"
        if not isinstance(value, str) or re.fullmatch(pattern, value) is None:
            raise ModelGatewayError(f"Model tool call {field} must be a legal nonempty identifier.")
        return value

    # 兼容 JSON 文本与字典参数，拒绝其他类型以保持工具参数对象边界。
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

    # 校验有界的非空字符串列表，规范决策原因与证据引用。
    @staticmethod
    def _string_tuple(value: object, field: str) -> tuple[str, ...]:
        if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
            raise ModelGatewayError(f"{field} must be an array of non-empty strings.")
        if len(value) > 20:
            raise ModelGatewayError(f"{field} contains too many entries.")
        return tuple(value)

    # 在嵌入功能启用时请求向量，并按响应索引恢复输入顺序。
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

    # 在重排功能启用时请求相关度评分，并将合法索引映射回原文档。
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

    # 统一脱敏、网络校验、预算预留与结算，在总截止时间内执行有限提供方重试。
    def _post_json(
        self,
        path: str,
        payload: dict[str, object],
        *,
        timeout_seconds: int | None = None,
    ) -> dict[str, Any]:
        if not self.enabled:
            raise ModelGatewayError("Model credentials are not configured.", code="model_not_configured")
        interface = "embeddings" if path == self.settings.model_embeddings_path else "rerank" if path == self.settings.model_rerank_path else "chat"
        payload = redact_payload(dict(payload), self.settings.model_prompt_redaction.strip().lower())
        if interface == "chat":
            payload["max_tokens"] = min(payload.get("max_tokens", self.settings.model_max_output_tokens),
                                         self.settings.model_max_output_tokens)
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {self.settings.active_model_api_key}",
            "Content-Type": "application/json",
        }
        endpoint = self._endpoint(path)
        assert_network_allowed(endpoint)
        timeout = timeout_seconds or self.settings.active_model_timeout_seconds
        deadline = time.monotonic() + timeout
        context = current_model_context()
        if self.deadline is not None:
            deadline = min(deadline, self.deadline)
        if context.deadline is not None:
            deadline = min(deadline, context.deadline)
        invocation_id = str(uuid.uuid4())
        for attempt in range(max(1, self.settings.active_model_max_retries + 1)):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ModelGatewayError("Model request deadline exceeded.", code="model_deadline_exceeded", attempts=attempt)
            # 每次提供方尝试独立预留并记账，重试同样受任务和全局配额约束。
            attachment = context.attachment_refs is not None
            call_id = self.accounting.reserve(payload=payload, body=body, interface=interface,
                invocation_id=invocation_id, provider_attempt=attempt + 1,
                **({"endpoint": endpoint} if attachment else {}))
            started = time.monotonic()
            # 准入可能等待配额行锁或事务提交，因此须在 I/O 前重新检查截止时间。
            # 此时已过期的预留可确定尚未发送，不属于用量未知。
            remaining = deadline - started
            if remaining <= 0:
                error = ModelGatewayError("Model request deadline exceeded.", code="model_deadline_exceeded", attempts=attempt)
                self.accounting.settle(call_id, error=error, request_sent=False)
                raise error
            raw, error = None, None
            try:
                request = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
                opener = self._open_attachment_request if attachment else self._open_request
                with opener(
                    request,
                    timeout=remaining,
                ) as response:
                    if attachment:
                        response_bytes = response.read(1_048_577)
                        if len(response_bytes) > 1_048_576 or time.monotonic() >= deadline:
                            raise ValueError("Attachment model response exceeds its budget")
                    else:
                        response_bytes = response.read()
                    raw = json.loads(response_bytes.decode("utf-8"))
                    if not isinstance(raw, dict):
                        raise ValueError("Model response must be an object")
            except urllib.error.HTTPError as exc:
                status = exc.code
                code = ({400: "model_bad_request", 401: "model_authentication", 403: "model_permission_denied",
                         422: "model_bad_request", 429: "model_rate_limited"}.get(status)
                        or ("model_unavailable" if status >= 500 else "model_http_error"))
                error = ModelGatewayError(f"Model provider returned HTTP {status}.", code=code,
                    retryable=status in {408, 429, 500, 502, 503, 504}, status=status, attempts=attempt + 1)
            except (urllib.error.URLError, TimeoutError, OSError):
                error = ModelGatewayError("Model provider transport failed.", code="model_transport_error",
                    retryable=True, attempts=attempt + 1)
            except (ValueError, TypeError, UnicodeError):
                raw = None
                error = ModelGatewayError("Model provider returned an invalid response.", code="invalid_model_output", attempts=attempt + 1)
            if self.deadline is not None and time.monotonic() >= deadline:
                error = ModelGatewayError("Model request deadline exceeded.", code="model_deadline_exceeded", attempts=attempt + 1)
            self.accounting.settle(call_id, raw=raw, error=error, latency_ms=int((time.monotonic() - started) * 1000))
            if error is None:
                return raw
            if not error.retryable or attempt >= self.settings.active_model_max_retries:
                raise error
            delay = min(2.0, 0.3 * (attempt + 1))
            if deadline - time.monotonic() <= delay:
                raise error
            time.sleep(delay)
        raise ModelGatewayError("Model retry budget exhausted.", code="model_unavailable")

    def _open_request(self, request: urllib.request.Request, *, timeout: float):
        return urllib.request.urlopen(request, timeout=timeout)

    def _open_attachment_request(self, request: urllib.request.Request, *, timeout: float):
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None

        # Use deployment proxy/NO_PROXY settings just like ordinary chat, while keeping
        # attachment requests pinned to their configured endpoint across redirects.
        return urllib.request.build_opener(NoRedirect()).open(request, timeout=timeout)

    # 兼容完整接口 URL 与相对路径，构造当前提供方的请求地址。
    def _endpoint(self, path: str) -> str:
        if path.startswith(("http://", "https://")):
            return path
        return f"{self.settings.active_model_base_url.rstrip('/')}/{path.lstrip('/')}"

    # 要求向量为列表并逐项转为浮点数，拒绝缺失向量的响应。
    @staticmethod
    def _coerce_embedding(value: object) -> list[float]:
        if not isinstance(value, list):
            raise ModelGatewayError("Embedding response item is missing a numeric vector.")
        return [float(item) for item in value]


# 区分已实现的控制与配置开关，列出试点仍缺失的模型治理项。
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
    # 配置开关不能证明对应治理控制已经实现。
    missing_controls.extend(["circuit_breaker_unimplemented", "fallback_unimplemented"])
    if price_for(active_settings, active_settings.active_model_chat_model) is None:
        missing_controls.append("pricing")

    return {
        "status": "passed" if not missing_controls else "warning",
        "ready_for_pilot": not missing_controls,
        "missing_controls": missing_controls,
        "assessment": "implementation_and_configuration; deployment database availability is checked at call time",
        "capabilities": {
            "prompt_redaction": {"implemented": True, "enabled": active_settings.model_prompt_redaction in {"basic", "strict"}},
            "quota_reservation": {"implemented": True, "enabled": active_settings.model_daily_token_budget > 0 or active_settings.model_monthly_cost_budget > 0},
            "call_accounting": {"implemented": True, "enabled": True},
            "task_quota": {"implemented": True, "token_limit": active_settings.model_task_token_budget,
                           "cost_limit_enabled": active_settings.model_task_cost_budget > 0},
            "fallback": {"implemented": False, "enabled": False, "configured": active_settings.model_fallback_enabled},
            "circuit_breaker": {"implemented": False, "enabled": False, "configured": active_settings.model_circuit_breaker_enabled},
        },
        "controls": {
            "prompt_redaction": active_settings.model_prompt_redaction.strip().lower(),
            "max_prompt_tokens": active_settings.model_max_prompt_tokens,
            "daily_token_budget": active_settings.model_daily_token_budget,
            "monthly_cost_budget": active_settings.model_monthly_cost_budget,
            "task_token_budget": active_settings.model_task_token_budget,
            "task_cost_budget": active_settings.model_task_cost_budget,
            "circuit_breaker_enabled": False,
            "fallback_enabled": False,
            "audit_enabled": True,
        },
    }


# 汇总模型接口、功能开关与治理状态，供状态查询使用。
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


# 从已绑定运行时获取共享模型网关，保持入口资源一致。
def get_model_gateway() -> ModelGateway:
    from app.core.runtime import get_runtime

    return get_runtime().model_gateway


# 从运行时取得当前生效的模型配置。
def _runtime_settings() -> Settings:
    from app.core.runtime import get_runtime

    return get_runtime().settings
