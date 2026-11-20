"""Bounded OpenAI-compatible SSE decoding with the gateway's accounting boundary."""
from __future__ import annotations

import codecs
import json
import time
import urllib.error
import urllib.request
import uuid
from typing import TYPE_CHECKING

from app.core.network_policy import assert_network_allowed
from app.services.model_errors import ModelGatewayError
from app.services.model_governance import current_model_context, redact_payload

if TYPE_CHECKING:
    from app.services.model_gateway import ModelGateway

MAX_RESPONSE_BYTES = 1_048_576
MAX_STREAM_RESPONSE_BYTES = 32 * 1024 * 1024
STREAM_BYTES_PER_OUTPUT_TOKEN = 512


class VisibleText:
    """Incremental lexical filter: plain prose or root final_answer, never JSON fields."""

    def __init__(self):
        self.mode = "unknown"
        self.prefix = ""
        self.depth = 0
        self.expect = "key"
        self.key = None
        self.string = None
        self.escape = ""
        self.surrogate = ""
        self.is_key = False
        self.visible = False

    def feed(self, text):
        if self.mode == "plain":
            return text
        if self.mode == "hidden":
            return ""
        if self.mode == "unknown":
            self.prefix += text
            start = self.prefix.lstrip()
            if not start:
                return ""
            if start[0] == "{":
                self.mode = "json"
                text, self.prefix = self.prefix, ""
            elif start[0] in '<"':
                self.mode = "hidden"
                return ""
            else:
                if start[0] == "`":
                    if start in {"`", "``"}:
                        return ""
                    if start.startswith("```"):
                        if "\n" not in start:
                            return ""
                        # A JSON/unspecified fence can contain a protocol object;
                        # other language fences and inline code are user prose.
                        if start.split("\n", 1)[0].strip().lower() in {"```", "```json"}:
                            self.mode = "hidden"
                            return ""
                if start[0] == "[":
                    rest = start[1:].lstrip()
                    if not rest:
                        return ""
                    if rest[0] in '{["':
                        self.mode = "hidden"
                        return ""
                self.mode = "plain"
                result, self.prefix = self.prefix, ""
                return result
        output = []
        for char in text:
            if self.string is not None:
                if self.escape:
                    self.escape += char
                    if self.escape == "\\u" or (self.escape.startswith("\\u") and len(self.escape) < 6):
                        continue
                    try:
                        decoded = json.loads('"' + self.escape + '"')
                    except (ValueError, UnicodeError):
                        raise ValueError("Invalid JSON escape") from None
                    self.string += self.escape
                    self.escape = ""
                elif char == "\\":
                    self.escape = char
                    continue
                elif char == '"':
                    if self.is_key:
                        self.key = json.loads('"' + self.string + '"')
                        self.expect = "colon"
                    elif self.depth == 1:
                        self.expect = "comma"
                    if self.surrogate:
                        raise ValueError("Unpaired unicode surrogate")
                    self.string = None
                    self.visible = False
                    continue
                else:
                    self.string += char
                    decoded = char
                if self.visible:
                    if self.surrogate:
                        if not 0xDC00 <= ord(decoded) <= 0xDFFF:
                            raise ValueError("Unpaired unicode surrogate")
                        output.append(chr(0x10000 + ((ord(self.surrogate) - 0xD800) << 10) + ord(decoded) - 0xDC00))
                        self.surrogate = ""
                    elif 0xD800 <= ord(decoded) <= 0xDBFF:
                        self.surrogate = decoded
                    elif 0xDC00 <= ord(decoded) <= 0xDFFF:
                        raise ValueError("Unpaired unicode surrogate")
                    else:
                        output.append(decoded)
                continue
            if char == '"':
                self.string = ""
                self.is_key = self.depth == 1 and self.expect == "key"
                self.visible = self.depth == 1 and self.expect == "value" and self.key == "final_answer"
            elif char in "{[":
                self.depth += 1
            elif char in "}]":
                self.depth -= 1
            elif self.depth == 1:
                if char == ":":
                    self.expect = "value"
                elif char == ",":
                    self.expect, self.key = "key", None
        return "".join(output)


class StreamResponse:
    def __init__(self, emit_content, emit_stream_started, *, max_output_tokens):
        self.raw = {"choices": [{"message": {"role": "assistant", "content": ""}}]}
        self.message = self.raw["choices"][0]["message"]
        self.calls = {}
        self.visible = VisibleText()
        self.emit_content = emit_content
        self.emit_stream_started = emit_stream_started
        self.stream_started = False
        self.done = False
        # A provider may wrap each output token in a separate JSON event.
        self.stream_byte_limit = max(MAX_RESPONSE_BYTES, min(
            MAX_STREAM_RESPONSE_BYTES, max_output_tokens * STREAM_BYTES_PER_OUTPUT_TOKEN,
        ))

    def event(self, data):
        if data.strip() == "[DONE]":
            self.done = True
            return
        chunk = json.loads(data)
        if not isinstance(chunk, dict) or "error" in chunk:
            raise ValueError("Invalid SSE chunk")
        if isinstance(chunk.get("model"), str):
            self.raw["model"] = chunk["model"]
        if isinstance(chunk.get("usage"), dict):
            self.raw["usage"] = chunk["usage"]
        choices = chunk.get("choices")
        if not isinstance(choices, list) or len(choices) > 1:
            raise ValueError("Invalid SSE choices")
        if not choices:
            return
        choice = choices[0]
        if not isinstance(choice, dict) or choice.get("index", 0) != 0:
            raise ValueError("Invalid SSE choice")
        if choice.get("finish_reason") is not None:
            self.raw["choices"][0]["finish_reason"] = choice["finish_reason"]
        delta = choice.get("delta")
        if not isinstance(delta, dict):
            raise ValueError("Invalid SSE delta")
        if delta and not self.stream_started:
            self.stream_started = True
            self.emit_stream_started()
        content = delta.get("content")
        if content is not None:
            if not isinstance(content, str):
                raise ValueError("Invalid SSE content")
            self.message["content"] += content
            visible = self.visible.feed(content)
            if visible:
                self.emit_content(visible)
        tool_calls = delta.get("tool_calls", [])
        if not isinstance(tool_calls, list):
            raise ValueError("Invalid tool fragments")
        for fragment in tool_calls:
            if not isinstance(fragment, dict) or set(fragment) - {"index", "id", "type", "function"}:
                raise ValueError("Invalid tool fragment")
            index = fragment.get("index")
            if isinstance(index, bool) or not isinstance(index, int) or index < 0 or index > 20:
                raise ValueError("Invalid tool index")
            call = self.calls.setdefault(index, {"index": index, "id": "", "type": "function",
                                                "function": {"name": "", "arguments": ""}})
            for field in ("id", "type"):
                if field in fragment:
                    if not isinstance(fragment[field], str):
                        raise ValueError("Invalid tool metadata")
                    if field == "id":
                        call[field] += fragment[field]
                    else:
                        call[field] = fragment[field]
            function = fragment.get("function", {})
            if not isinstance(function, dict) or set(function) - {"name", "arguments"}:
                raise ValueError("Invalid function fragment")
            for field in ("name", "arguments"):
                if field in function:
                    if not isinstance(function[field], str):
                        raise ValueError("Invalid function fragment")
                    call["function"][field] += function[field]
            self.message["tool_calls"] = [self.calls[i] for i in sorted(self.calls)]

    def read(self, response, deadline):
        decoder = codecs.getincrementaldecoder("utf-8")()
        content_type = (getattr(response, "headers", None) or {}).get("Content-Type", "").lower()
        mode = "sse" if "text/event-stream" in content_type else "json" if "json" in content_type else None
        buffer = ""
        data_lines = []
        total = 0
        read = getattr(response, "read1", response.read)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ModelGatewayError("Model request deadline exceeded.", code="model_deadline_exceeded")
            # urllib's per-read socket timeout must shrink with the overall deadline.
            sock = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
            if sock is not None:
                sock.settimeout(remaining)
            byte_limit = self.stream_byte_limit if mode == "sse" else MAX_RESPONSE_BYTES
            chunk = read(min(16_384, byte_limit + 1 - total))
            total += len(chunk)
            if total > byte_limit:
                raise ModelGatewayError("Model response exceeded the receive size limit.", code="model_response_too_large")
            if time.monotonic() >= deadline:
                raise ModelGatewayError("Model request deadline exceeded.", code="model_deadline_exceeded")
            buffer += decoder.decode(chunk, final=not chunk)
            if mode is None and buffer.lstrip():
                mode = "json" if buffer.lstrip().startswith("{") else "sse"
            if mode == "sse":
                while "\n" in buffer:
                    line, buffer = buffer.split("\n", 1)
                    line = line.rstrip("\r")
                    if not line:
                        if data_lines:
                            self.event("\n".join(data_lines))
                            data_lines = []
                            if self.done:
                                return self.raw
                    elif line.startswith("data:"):
                        data_lines.append(line[5:].removeprefix(" "))
            if not chunk:
                break
        if mode != "json":
            raise ValueError("SSE ended without DONE")
        raw = json.loads(buffer)
        if not isinstance(raw, dict):
            raise ValueError("Model response must be an object")
        self.raw = raw
        return self.raw


def stream_chat_with_tools(gateway: ModelGateway, *, messages, tools, model, on_progress):
    from app.services.model_gateway import ModelAgentResponse

    settings = gateway.settings
    if not gateway.enabled:
        raise ModelGatewayError("Model credentials are not configured.", code="model_not_configured")
    selected_model = model or settings.active_model_chat_model
    payload = {"model": selected_model, "messages": messages, "temperature": 0.0,
               "stream": True, "stream_options": {"include_usage": True}, "max_tokens": settings.model_max_output_tokens}
    if tools:
        payload.update(tools=[gateway._openai_tool(tool) for tool in tools], tool_choice="auto", parallel_tool_calls=False)
    payload = redact_payload(payload, settings.model_prompt_redaction.strip().lower())
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    endpoint = gateway._endpoint(settings.model_chat_path)
    assert_network_allowed(endpoint)
    context = current_model_context()
    deadline = time.monotonic() + min(settings.active_model_timeout_seconds, settings.codeagent_agent_model_timeout_seconds)
    if context.deadline is not None:
        deadline = min(deadline, context.deadline)
    invocation_id = str(uuid.uuid4())
    attachment = context.attachment_refs is not None
    for attempt in range(1, max(1, settings.active_model_max_retries + 1) + 1):
        if time.monotonic() >= deadline:
            raise ModelGatewayError("Model request deadline exceeded.", code="model_deadline_exceeded", attempts=attempt - 1)
        call_id = gateway.accounting.reserve(payload=payload, body=body, interface="chat", invocation_id=invocation_id,
                                             provider_attempt=attempt, **({"endpoint": endpoint} if attachment else {}))
        request_id = str(uuid.uuid4())
        started = time.monotonic()
        first_token_ms = None
        sent = False
        error = None
        response_model = selected_model

        def emit(event, **extra):
            try:
                result = on_progress({"event": event, "model": response_model, "request_id": request_id,
                                      "attempt": attempt, **extra})
            except Exception:
                raise ModelGatewayError("Model response interrupted.", code="model_interrupted", attempts=attempt) from None
            if result is False:
                raise ModelGatewayError("Model response interrupted.", code="model_interrupted", attempts=attempt)

        def emit_content(delta):
            nonlocal first_token_ms
            elapsed = max(0, int((time.monotonic() - started) * 1000))
            if first_token_ms is None:
                first_token_ms = elapsed
            emit("model_content_delta", delta=delta, first_token_ms=first_token_ms, elapsed_ms=elapsed)

        def emit_stream_started():
            emit("model_response_streaming", elapsed_ms=max(0, int((time.monotonic() - started) * 1000)))

        reader = StreamResponse(emit_content, emit_stream_started, max_output_tokens=settings.model_max_output_tokens)
        try:
            if started >= deadline:
                raise ModelGatewayError("Model request deadline exceeded.", code="model_deadline_exceeded", attempts=attempt)
            emit("model_request_started", timeout_ms=max(0, int((deadline - started) * 1000)),
                 max_output_tokens=payload["max_tokens"])
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ModelGatewayError("Model request deadline exceeded.", code="model_deadline_exceeded", attempts=attempt)
            request = urllib.request.Request(endpoint, data=body, headers={"Authorization": f"Bearer {settings.active_model_api_key}",
                "Content-Type": "application/json", "Accept": "text/event-stream"}, method="POST")
            opener = gateway._open_attachment_request if attachment else gateway._open_request
            sent = True
            with opener(request, timeout=remaining) as response:
                raw = reader.read(response, deadline)
            decision = gateway._parse_agent_response(raw)
            response_model = str(raw.get("model") or selected_model)
            # A provider may ignore stream=True. Show one full, validated prose delta,
            # timed only when the complete JSON response actually became available.
            if not reader.done and decision.action != "call_tool" and decision.final_answer:
                emit_content(decision.final_answer)
            emit("model_response_received", action=decision.action, first_token_ms=first_token_ms,
                 elapsed_ms=max(0, int((time.monotonic() - started) * 1000)))
            result = ModelAgentResponse(decision=decision, model=response_model, raw=raw)
        except urllib.error.HTTPError as exc:
            status = exc.code
            code = ({400: "model_bad_request", 401: "model_authentication", 403: "model_permission_denied",
                     422: "model_bad_request", 429: "model_rate_limited"}.get(status)
                    or ("model_unavailable" if status >= 500 else "model_http_error"))
            exc.close()
            error = ModelGatewayError(f"Model provider returned HTTP {status}.", code=code,
                retryable=status in {408, 429, 500, 502, 503, 504}, status=status, attempts=attempt)
        except (urllib.error.URLError, TimeoutError, OSError):
            expired = time.monotonic() >= deadline
            error = ModelGatewayError("Model request deadline exceeded." if expired else "Model provider transport failed.",
                                      code="model_deadline_exceeded" if expired else "model_transport_error",
                                      retryable=not expired, attempts=attempt)
        except ModelGatewayError as exc:
            error = exc
        except (ValueError, TypeError, UnicodeError, AttributeError, IndexError, RecursionError):
            error = ModelGatewayError("Model provider returned an invalid response.", code="invalid_model_output", attempts=attempt)
        except BaseException:
            error = ModelGatewayError("Model response interrupted.", code="model_interrupted", attempts=attempt)
            raise
        finally:
            gateway.accounting.settle(call_id, raw=reader.raw, error=error, request_sent=sent,
                                       latency_ms=max(0, int((time.monotonic() - started) * 1000)))
        if error is None:
            return result
        emit("model_response_error", code=error.code, first_token_ms=first_token_ms,
             elapsed_ms=max(0, int((time.monotonic() - started) * 1000)))
        # Visible drafts must not be concatenated with a replacement attempt. Runtime
        # gets the failure and decides whether a fresh preview/turn is appropriate.
        if first_token_ms is not None or not error.retryable or attempt > settings.active_model_max_retries:
            raise error
        delay = min(2.0, 0.3 * attempt)
        if deadline - time.monotonic() <= delay:
            raise error
        time.sleep(delay)
    raise ModelGatewayError("Model retry budget exhausted.", code="model_unavailable")
