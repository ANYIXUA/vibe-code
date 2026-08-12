from __future__ import annotations

import hashlib
import json
import time
from dataclasses import asdict, dataclass
from typing import Callable, Iterator

from app.core.config import Settings
from app.core.runtime import get_runtime
from app.db.models import CURRENT_RUNTIME_VERSION, CodeAgentTask, CodeAgentToolCall
from app.services.codeagent_confirmation import issue_confirmation_token
from app.services.codeagent_context import assemble_context
from app.services.codeagent_tool_call_store import get_latest_task_checkpoint, save_task_checkpoint
from app.services.codeagent_mcp_tools import (
    is_sensitive_result_key,
    mcp_tool_definitions_as_dicts,
    normalize_result_key,
    redact_sensitive_data,
)
from app.services.codeagent_tool_gateway import (
    ToolCallContext,
    ToolCallRequest,
    ToolObservation,
    ToolPolicyGateway,
    get_tool_risk_tier,
)
from app.services.model_gateway import (
    AgentDecision,
    ModelAgentResponse,
    ModelGatewayError,
)
from app.services.codeagent_verifier import (
    RAG_DEGRADED_DISCLOSURE,
    RAG_FAIL_CLOSED_DISCLOSURE,
    RAG_UNAVAILABLE_DISCLOSURE,
    required_rag_disclosure,
    verify_completion,
)
from app.services.persistence import update_codeagent_task_waiting_confirmation


@dataclass(frozen=True)
class AgentRunRequest:
    task_id: str | None
    session_id: str | None
    tenant_id: str
    permission_tags: tuple[str, ...]
    query: str
    requested_by: str
    user_role: str
    agent_name: str
    runtime_version: str = CURRENT_RUNTIME_VERSION
    execution_claim_id: str | None = None


@dataclass(frozen=True)
class AgentEvent:
    event: str
    stage: str
    message: str
    payload: dict[str, object]


@dataclass(frozen=True)
class AgentRunResult:
    status: str
    stop_reason: str
    final_report: str
    state: dict[str, object]


class AgentRuntime:
    """The single execution source for sync, WebSocket, and asynchronous workers."""

    def __init__(
        self,
        *,
        gateway: ToolPolicyGateway,
        model: object | None = None,
        settings: Settings | None = None,
        max_turns: int | None = None,
        total_timeout_seconds: float | None = None,
        model_timeout_seconds: float | None = None,
        semantic_judge: object | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.gateway = gateway
        self.settings = settings or get_runtime().settings
        self.model = model
        self.max_turns = max_turns or self.settings.codeagent_max_agent_turns
        self.total_timeout_seconds = (
            total_timeout_seconds
            if total_timeout_seconds is not None
            else float(self.settings.codeagent_agent_deadline_seconds)
        )
        self.model_timeout_seconds = (
            model_timeout_seconds
            if model_timeout_seconds is not None
            else float(self.settings.codeagent_agent_model_timeout_seconds)
        )
        self.semantic_judge = semantic_judge
        self.clock = clock

    @staticmethod
    def _event(event: str, stage: str, message: str, **payload: object) -> AgentEvent:
        return AgentEvent(event=event, stage=stage, message=message, payload=dict(payload))

    def run(self, request: AgentRunRequest) -> Iterator[AgentEvent]:
        if not request.task_id or not request.session_id:
            raise ValueError("AgentRuntime requires task_id and session_id.")
        if request.runtime_version != CURRENT_RUNTIME_VERSION:
            yield self._dynamic_terminal(
                request,
                "failed",
                "unsupported_runtime_version",
                [],
                [],
                error=(
                    f"Runtime {request.runtime_version!r} is no longer executable; "
                    f"new tasks must use {CURRENT_RUNTIME_VERSION!r}."
                ),
            )
            return

        selected_model = self.model
        if selected_model is None:
            try:
                selected_model = get_runtime().model_gateway
            except Exception as exc:
                yield self._dynamic_terminal(
                    request,
                    "failed",
                    "model_unavailable",
                    [],
                    [],
                    error=str(exc),
                )
                return
        yield from self._run_dynamic(request, selected_model)

    def _run_dynamic(self, request: AgentRunRequest, model_client: object) -> Iterator[AgentEvent]:
        started_at = self.clock()
        messages: list[dict[str, object]] = [
            {
                "role": "system",
                "content": (
                    "You are a governed coding agent. Use native function tool_calls to collect "
                    "evidence. After a tool Observation, either issue another native function call "
                    "or return the plain final answer text. Do not emit a custom JSON decision or "
                    "runtime metadata such as turn/action fields. Finish only when grounded and "
                    "never claim a tool ran without an Observation. Do not reveal hidden "
                    "chain-of-thought."
                ),
            },
            {"role": "user", "content": request.query},
        ]
        tools = mcp_tool_definitions_as_dicts()
        observations: list[dict[str, object]] = []
        decisions: list[dict[str, object]] = []
        seen_call_ids: set[str] = set()
        seen_fingerprints: set[str] = set()
        emitted_context_boundaries: set[str] = set()
        yield self._event(
            "workflow_started",
            "workflow",
            "CodeAgent dynamic runtime started.",
            query=request.query,
            runtime="dynamic_agent_loop",
        )
        yield self._event(
            "dynamic_loop_started",
            "agent_runtime",
            "Governed dynamic Agent Loop started.",
            max_turns=self.max_turns,
            deadline_seconds=self.total_timeout_seconds,
        )

        start_turn = 1
        resumable = self._load_resumable_checkpoint(request)
        if resumable is not None:
            checkpoint, ledger, checkpoint_state = resumable
            decisions = [
                dict(item)
                for item in list(checkpoint_state.get("dynamic_decisions") or [])
                if isinstance(item, dict)
            ]
            observations = [
                dict(item)
                for item in list(checkpoint_state.get("dynamic_observations") or [])
                if isinstance(item, dict)
            ]
            emitted_context_boundaries.update(
                str(item.get("tool_call_id") or "")
                for item in observations
                if item.get("trust") in {"untrusted", "blocked"}
            )
            pending_observation = observations[-1] if observations else {}
            if pending_observation.get("tool_call_id") == ledger.tool_call_id:
                observations.pop()
            model_tool_call_id = str(
                pending_observation.get("model_tool_call_id")
                or f"checkpoint-{checkpoint.checkpoint_version}"
            )
            turn = max(
                [int(item.get("turn") or 0) for item in decisions]
                or [checkpoint.checkpoint_version]
            )
            arguments = dict(ledger.normalized_arguments or {})
            yield self._event(
                "checkpoint_resumed",
                "checkpoint",
                "Resuming the persisted tool call without asking the model to replay it.",
                checkpoint_version=checkpoint.checkpoint_version,
                tool_call_id=ledger.tool_call_id,
                tool=ledger.tool_name,
                ledger_status=ledger.status,
            )
            yield self._event(
                "tool_call_started",
                "tool_calling",
                f"Dynamic Agent resumed tool: {ledger.tool_name}.",
                turn=turn,
                tool_call_id=ledger.tool_call_id,
                model_tool_call_id=model_tool_call_id,
                tool=ledger.tool_name,
                resumed_from_checkpoint=True,
            )
            observation = self.gateway.execute(
                ToolCallRequest(
                    tool_call_id=ledger.tool_call_id,
                    context=self._tool_context(request),
                    tool_name=ledger.tool_name,
                    arguments=arguments,
                )
            )
            observation_record = self._dynamic_observation(observation)
            observation_record["model_tool_call_id"] = model_tool_call_id
            observations.append(observation_record)
            safe_arguments = redact_sensitive_data(arguments)
            assert isinstance(safe_arguments, dict)
            yield self._event(
                "tool_policy_decided",
                "tool_policy",
                f"ToolPolicyGateway resumed persisted decision: {observation.permission_action}.",
                tool_call_id=ledger.tool_call_id,
                tool=ledger.tool_name,
                permission_action=observation.permission_action,
                requires_human_confirm=observation.requires_human_confirm,
                risk_tier=get_tool_risk_tier(ledger.tool_name),
                reason=observation.reason,
                arguments_summary=safe_arguments,
                trust=observation.trust,
                context_is_trusted=observation.context_is_trusted,
                context_sensitive_origin=observation.context_sensitive_origin,
                decision_escalated=observation.decision_escalated,
                budget=observation.budget,
                budget_approved=observation.budget_approved,
                resumed_from_checkpoint=True,
            )
            yield from self._governance_events(
                observation,
                emitted_context_boundaries,
            )
            yield self._event(
                "tool_call_completed",
                "tool_calling",
                f"ToolPolicyGateway resumed result: {observation.status}.",
                turn=turn,
                observation=self._safe_observation_projection(observation_record),
                resumed_from_checkpoint=True,
            )
            if observation.error_code == "HUMAN_REJECTED_TOOL_CALL":
                yield from self._human_rejection_terminal(
                    request,
                    observations,
                    decisions,
                    model_tool_call_id=model_tool_call_id,
                )
                return
            if observation.status in {
                "permission_denied",
                "invalid_arguments",
                "invalid_request",
                "conflict",
                "failed",
            } and not self._is_recoverable_tool_failure(observation):
                stop_reason = self._observation_stop_reason(observation)
                yield self._dynamic_terminal(
                    request,
                    "failed",
                    stop_reason,
                    observations,
                    decisions,
                )
                return
            self._restore_tool_messages(request, messages, observations)
            for item in observations:
                observed_model_id = str(item.get("model_tool_call_id") or "")
                if observed_model_id:
                    seen_call_ids.add(observed_model_id)
                observed_name = str(item.get("tool_name") or "")
                observed_arguments = self._ledger_arguments(
                    request,
                    str(item.get("tool_call_id") or ""),
                )
                if observed_name and observed_arguments is not None:
                    seen_fingerprints.add(
                        self._tool_fingerprint(observed_name, observed_arguments)
                    )
            start_turn = turn + 1

        for turn in range(start_turn, self.max_turns + 1):
            if self._deadline_exceeded(started_at):
                yield self._dynamic_terminal(
                    request,
                    "failed",
                    "deadline_exceeded",
                    observations,
                    decisions,
                )
                return
            try:
                model_started_at = self.clock()
                response = model_client.chat_with_tools(  # type: ignore[union-attr]
                    messages=self._bounded_messages(messages),
                    tools=tools,
                    model=None,
                )
                decision = self._validated_dynamic_decision(response)
            except (ModelGatewayError, ValueError, TypeError, AttributeError) as exc:
                yield self._dynamic_terminal(
                    request,
                    "failed",
                    "invalid_model_output",
                    observations,
                    decisions,
                    error=str(exc),
                )
                return
            if self.clock() - model_started_at >= self.model_timeout_seconds:
                yield self._dynamic_terminal(
                    request,
                    "failed",
                    "model_timeout",
                    observations,
                    decisions,
                )
                return
            if self._deadline_exceeded(started_at):
                yield self._dynamic_terminal(
                    request,
                    "failed",
                    "deadline_exceeded",
                    observations,
                    decisions,
                )
                return

            decision_record = {
                "turn": turn,
                "action": decision.action,
                "reason_codes": list(decision.reason_codes),
                "evidence_refs": list(decision.evidence_refs),
                "decision_summary": decision.decision_summary,
            }
            decisions.append(decision_record)
            yield self._event(
                "model_decision",
                "agent_runtime",
                "Model produced a governed Agent decision.",
                **decision_record,
            )

            if decision.action == "finish":
                if not observations and (
                    {"TOOL_EXECUTED", "TOOL_SUCCESS"}.intersection(decision.reason_codes)
                    or any(ref.startswith("tool:") for ref in decision.evidence_refs)
                ):
                    yield self._dynamic_terminal(
                        request,
                        "failed",
                        "claim_without_observation",
                        observations,
                        decisions,
                    )
                    return
                final_answer = self._apply_rag_disclosure(
                    str(decision.final_answer or ""),
                    observations,
                )
                verification = self._verify_dynamic_completion(
                    request,
                    observations,
                    decisions,
                    final_answer,
                )
                verification_payload = asdict(verification)
                if not verification.accepted:
                    yield self._event(
                        "verification_failed",
                        "verifier",
                        "Deterministic completion verification rejected the proposed answer.",
                        verification=verification_payload,
                        turn=turn,
                    )
                    if verification.required_next_actions and turn < self.max_turns:
                        messages.append(
                            {
                                "role": "assistant",
                                "content": json.dumps(
                                    decision_record,
                                    ensure_ascii=False,
                                    sort_keys=True,
                                ),
                            }
                        )
                        messages.append(
                            {
                                "role": "user",
                                "content": json.dumps(
                                    {
                                        "verification_failed": verification_payload,
                                        "instruction": (
                                            "Use the remaining budget to collect the required evidence."
                                        ),
                                    },
                                    ensure_ascii=False,
                                    sort_keys=True,
                                ),
                            }
                        )
                        continue
                    disclosure = (
                        "无法验证所提议的最终结论；未满足的证据门禁："
                        + ", ".join(verification.reason_codes)
                    )
                    yield self._dynamic_terminal(
                        request,
                        "failed",
                        "verification_failed",
                        observations,
                        decisions,
                        final_answer=disclosure,
                        verification=verification_payload,
                    )
                    return
                yield self._event(
                    "verification_passed",
                    "verifier",
                    "Completion verification passed.",
                    verification=verification_payload,
                    turn=turn,
                )
                yield self._event(
                    "answer_generated",
                    "answer",
                    "A grounded final answer is ready.",
                    final_answer=final_answer,
                    reason_codes=list(decision.reason_codes),
                    evidence_refs=list(decision.evidence_refs),
                )
                yield self._dynamic_terminal(
                    request,
                    "answer_generated",
                    "completed",
                    observations,
                    decisions,
                    final_answer=final_answer,
                    reason_codes=decision.reason_codes,
                    verification=verification_payload,
                )
                return
            if decision.action in {"fail", "request_confirmation"}:
                reason = "model_failed" if decision.action == "fail" else "invalid_model_output"
                yield self._dynamic_terminal(
                    request,
                    "failed",
                    reason,
                    observations,
                    decisions,
                )
                return

            tool_call = decision.tool_call
            if tool_call is None or not tool_call.id.strip() or not tool_call.name.strip():
                yield self._dynamic_terminal(
                    request,
                    "failed",
                    "invalid_model_output",
                    observations,
                    decisions,
                )
                return
            fingerprint = self._tool_fingerprint(tool_call.name, tool_call.arguments)
            if tool_call.id in seen_call_ids or fingerprint in seen_fingerprints:
                yield self._dynamic_terminal(
                    request,
                    "failed",
                    "duplicate_tool_call",
                    observations,
                    decisions,
                )
                return
            seen_call_ids.add(tool_call.id)
            seen_fingerprints.add(fingerprint)
            ledger_call_id = self._dynamic_tool_call_id(
                request,
                turn,
                tool_call.name,
                tool_call.arguments,
            )
            yield self._event(
                "tool_call_started",
                "tool_calling",
                f"Dynamic Agent requested tool: {tool_call.name}.",
                turn=turn,
                tool_call_id=ledger_call_id,
                model_tool_call_id=tool_call.id,
                tool=tool_call.name,
            )
            observation = self.gateway.execute(
                ToolCallRequest(
                    tool_call_id=ledger_call_id,
                    context=self._tool_context(request),
                    tool_name=tool_call.name,
                    arguments=dict(tool_call.arguments),
                )
            )
            observation_record = self._dynamic_observation(observation)
            observation_record["model_tool_call_id"] = tool_call.id
            observations.append(observation_record)
            safe_arguments = redact_sensitive_data(tool_call.arguments)
            assert isinstance(safe_arguments, dict)
            yield self._event(
                "tool_policy_decided",
                "tool_policy",
                f"ToolPolicyGateway decided: {observation.permission_action}.",
                tool_call_id=ledger_call_id,
                tool=tool_call.name,
                permission_action=observation.permission_action,
                requires_human_confirm=observation.requires_human_confirm,
                risk_tier=get_tool_risk_tier(tool_call.name),
                reason=observation.reason,
                arguments_summary=safe_arguments,
                trust=observation.trust,
                context_is_trusted=observation.context_is_trusted,
                context_sensitive_origin=observation.context_sensitive_origin,
                decision_escalated=observation.decision_escalated,
                budget=observation.budget,
                budget_approved=observation.budget_approved,
            )
            yield from self._governance_events(
                observation,
                emitted_context_boundaries,
            )
            yield self._event(
                "tool_call_completed",
                "tool_calling",
                f"ToolPolicyGateway returned: {observation.status}.",
                turn=turn,
                observation=self._safe_observation_projection(observation_record),
            )
            if observation.error_code == "HUMAN_REJECTED_TOOL_CALL":
                yield from self._human_rejection_terminal(
                    request,
                    observations,
                    decisions,
                    model_tool_call_id=tool_call.id,
                )
                return
            if observation.status == "waiting_confirmation":
                confirmation = self._prepare_confirmation(
                    request,
                    {
                        "executor_reports": [
                            {"observations": [{"tool_call_id": observation.tool_call_id}]}
                        ],
                        "user_query": request.query,
                        "requested_by": request.requested_by,
                        "user_role": request.user_role,
                        "agent_name": request.agent_name,
                        "task_id": request.task_id,
                        "session_id": request.session_id,
                        "tenant_id": request.tenant_id,
                        "permission_tags": list(request.permission_tags),
                        "workflow_status": "human_confirm_required",
                        "dynamic_decisions": decisions,
                        "dynamic_observations": observations,
                    },
                )
                result = self._dynamic_result(
                    request,
                    "human_confirm_required",
                    "waiting_confirmation",
                    observations,
                    decisions,
                )
                yield self._event(
                    "checkpoint_saved",
                    "checkpoint",
                    "A resumable checkpoint was saved before confirmation.",
                    tool_call_id=confirmation["tool_call_id"],
                    checkpoint_version=confirmation["checkpoint_version"],
                )
                yield self._event(
                    "human_confirm_required",
                    "agent_runtime",
                    "Dynamic Agent paused for ToolPolicyGateway confirmation.",
                    stop_reason="waiting_confirmation",
                    result=result,
                    **confirmation,
                )
                return
            if observation.status in {
                "permission_denied",
                "invalid_arguments",
                "invalid_request",
                "conflict",
                "failed",
            } and not self._is_recoverable_tool_failure(observation):
                stop_reason = self._observation_stop_reason(observation)
                yield self._dynamic_terminal(
                    request,
                    "failed",
                    stop_reason,
                    observations,
                    decisions,
                )
                return
            self._append_tool_messages(
                messages,
                model_tool_call_id=tool_call.id,
                tool_name=tool_call.name,
                arguments=tool_call.arguments,
                observation=observation_record,
            )

        yield self._dynamic_terminal(
            request,
            "failed",
            "max_turns",
            observations,
            decisions,
        )

    def _load_resumable_checkpoint(self, request: AgentRunRequest):
        db = getattr(self.gateway, "db", None)
        if db is None or request.task_id is None:
            return None
        checkpoint = get_latest_task_checkpoint(db, request.task_id)
        if checkpoint is None or checkpoint.pending_tool_call_id is None:
            return None
        ledger = (
            db.query(CodeAgentToolCall)
            .filter(
                CodeAgentToolCall.id == checkpoint.pending_tool_call_id,
                CodeAgentToolCall.task_id == request.task_id,
                CodeAgentToolCall.tenant_id == request.tenant_id,
            )
            .one_or_none()
        )
        if ledger is None or ledger.status not in {"approved", "canceled", "succeeded", "failed"}:
            return None
        return checkpoint, ledger, dict(checkpoint.state or {})

    @staticmethod
    def _tool_context(request: AgentRunRequest) -> ToolCallContext:
        return ToolCallContext(
            task_id=str(request.task_id),
            session_id=str(request.session_id),
            tenant_id=request.tenant_id,
            permission_tags=request.permission_tags,
            requested_by=request.requested_by,
            user_role=request.user_role,
            agent_name=request.agent_name,
        )

    def _ledger_arguments(
        self,
        request: AgentRunRequest,
        tool_call_id: str,
    ) -> dict[str, object] | None:
        db = getattr(self.gateway, "db", None)
        if db is None or not tool_call_id:
            return None
        ledger = (
            db.query(CodeAgentToolCall)
            .filter(
                CodeAgentToolCall.task_id == request.task_id,
                CodeAgentToolCall.tenant_id == request.tenant_id,
                CodeAgentToolCall.tool_call_id == tool_call_id,
            )
            .one_or_none()
        )
        return dict(ledger.normalized_arguments or {}) if ledger is not None else None

    def _restore_tool_messages(
        self,
        request: AgentRunRequest,
        messages: list[dict[str, object]],
        observations: list[dict[str, object]],
    ) -> None:
        for observation in observations:
            tool_call_id = str(observation.get("tool_call_id") or "")
            model_tool_call_id = str(observation.get("model_tool_call_id") or "")
            tool_name = str(observation.get("tool_name") or "")
            arguments = self._ledger_arguments(request, tool_call_id)
            if not model_tool_call_id or not tool_name or arguments is None:
                continue
            self._append_tool_messages(
                messages,
                model_tool_call_id=model_tool_call_id,
                tool_name=tool_name,
                arguments=arguments,
                observation=observation,
            )

    def _append_tool_messages(
        self,
        messages: list[dict[str, object]],
        *,
        model_tool_call_id: str,
        tool_name: str,
        arguments: dict[str, object],
        observation: dict[str, object],
    ) -> None:
        messages.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": model_tool_call_id,
                        "type": "function",
                        "function": {
                            "name": tool_name,
                            "arguments": json.dumps(
                                arguments,
                                ensure_ascii=False,
                                sort_keys=True,
                            ),
                        },
                    }
                ],
            }
        )
        messages.append(
            {
                "role": "tool",
                "tool_call_id": model_tool_call_id,
                "name": tool_name,
                "content": self._observation_content(observation),
            }
        )

    def _human_rejection_terminal(
        self,
        request: AgentRunRequest,
        observations: list[dict[str, object]],
        decisions: list[dict[str, object]],
        *,
        model_tool_call_id: str,
    ) -> Iterator[AgentEvent]:
        final_answer = "The requested tool call was rejected by the user; no tool execution occurred."
        yield self._event(
            "answer_generated",
            "answer",
            "The rejected confirmation was converted into a safe terminal answer.",
            final_answer=final_answer,
            reason_codes=["HUMAN_REJECTED_TOOL_CALL"],
            evidence_refs=[f"tool:{model_tool_call_id}"],
        )
        yield self._dynamic_terminal(
            request,
            "answer_generated",
            "completed",
            observations,
            decisions,
            final_answer=final_answer,
            reason_codes=("HUMAN_REJECTED_TOOL_CALL",),
        )

    @staticmethod
    def _validated_dynamic_decision(response: object) -> AgentDecision:
        if not isinstance(response, ModelAgentResponse):
            raise TypeError("chat_with_tools must return ModelAgentResponse.")
        decision = response.decision
        if len(decision.decision_summary) > 500 or not decision.decision_summary.strip():
            raise ValueError("decision_summary is invalid.")
        if decision.action == "call_tool" and decision.tool_call is None:
            raise ValueError("call_tool requires tool_call.")
        if decision.tool_call is not None and not isinstance(decision.tool_call.arguments, dict):
            raise TypeError("tool arguments must be a JSON object.")
        return decision

    def _deadline_exceeded(self, started_at: float) -> bool:
        return self.clock() - started_at >= self.total_timeout_seconds

    @staticmethod
    def _tool_fingerprint(name: str, arguments: dict[str, object]) -> str:
        encoded = json.dumps(arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(f"{name}:{encoded}".encode("utf-8")).hexdigest()

    @classmethod
    def _dynamic_tool_call_id(
        cls,
        request: AgentRunRequest,
        turn: int,
        name: str,
        arguments: dict[str, object],
    ) -> str:
        fingerprint = cls._tool_fingerprint(name, arguments)[:16]
        return f"{request.task_id}:dynamic:{turn}:{fingerprint}"[:120]

    @staticmethod
    def _dynamic_observation(observation: ToolObservation) -> dict[str, object]:
        return {
            "tool_call_id": observation.tool_call_id,
            "tool_name": observation.tool_name,
            "status": observation.status,
            "permission_action": observation.permission_action,
            "requires_human_confirm": observation.requires_human_confirm,
            "result": dict(observation.result),
            "error_code": observation.error_code,
            "reason": observation.reason,
            "trust": observation.trust,
            "context_is_trusted": observation.context_is_trusted,
            "context_sensitive_origin": observation.context_sensitive_origin,
            "decision_escalated": observation.decision_escalated,
            "budget": observation.budget,
            "budget_approved": observation.budget_approved,
        }

    def _governance_events(
        self,
        observation: ToolObservation,
        emitted_context_boundaries: set[str],
    ) -> Iterator[AgentEvent]:
        origin = observation.context_sensitive_origin
        if origin is None and observation.trust in {"untrusted", "blocked"}:
            origin = {
                "tool_call_id": observation.tool_call_id,
                "tool_name": observation.tool_name,
            }
        if origin is not None:
            boundary_call_id = str(origin.get("tool_call_id") or "")
            boundary_tool_name = str(origin.get("tool_name") or "")
            if boundary_call_id and boundary_call_id not in emitted_context_boundaries:
                emitted_context_boundaries.add(boundary_call_id)
                yield self._event(
                    "context_sensitive_boundary",
                    "tool_policy",
                    "The task context crossed an untrusted-result boundary.",
                    boundary_tool_call_id=boundary_call_id,
                    boundary_tool_name=boundary_tool_name,
                )
        if observation.decision_escalated:
            yield self._event(
                "tool_decision_escalated",
                "tool_policy",
                "A static tool decision was made more restrictive.",
                tool_call_id=observation.tool_call_id,
                tool=observation.tool_name,
                permission_action=observation.permission_action,
                context_sensitive_origin=observation.context_sensitive_origin,
            )
        budget = observation.budget or {}
        exceeded = budget.get("exceeded")
        if (
            isinstance(exceeded, list)
            and exceeded
            and observation.error_code
            in {"BUDGET_EXCEEDED", "BUDGET_APPROVAL_REQUIRED"}
        ):
            usage = exceeded[0] if isinstance(exceeded[0], dict) else {}
            yield self._event(
                "budget_exceeded",
                "tool_policy",
                "A task tool budget was exhausted before execution.",
                tool_call_id=observation.tool_call_id,
                tool=observation.tool_name,
                bucket_name=str(usage.get("bucket_name") or ""),
                used=int(usage.get("used") or 0),
                requested=int(usage.get("requested") or 0),
                limit=int(usage.get("limit") or 0),
                unit=str(usage.get("unit") or "count"),
                requires_approval=observation.requires_human_confirm,
            )
        if observation.budget_approved:
            yield self._event(
                "budget_approved",
                "tool_policy",
                "The approved budget overage was reserved for this tool call.",
                tool_call_id=observation.tool_call_id,
                tool=observation.tool_name,
            )

    @classmethod
    def _safe_observation_projection(
        cls,
        observation: dict[str, object],
    ) -> dict[str, object]:
        private_texts = cls._private_observation_texts(observation)
        projected = cls._safe_observation_value(observation)
        assert isinstance(projected, dict)
        redacted = redact_sensitive_data(projected)
        assert isinstance(redacted, dict)
        safe = cls._redact_private_observation_texts(redacted, private_texts)
        assert isinstance(safe, dict)
        return safe

    @classmethod
    def _safe_observation_value(cls, value: object) -> object:
        if isinstance(value, dict):
            return {
                str(key): cls._safe_observation_value(item)
                for key, item in value.items()
                if not cls._private_observation_key(key)
            }
        if isinstance(value, list):
            return [cls._safe_observation_value(item) for item in value]
        if isinstance(value, tuple):
            return [cls._safe_observation_value(item) for item in value]
        return value

    @staticmethod
    def _private_observation_key(key: object) -> bool:
        normalized = normalize_result_key(key)
        return (
            AgentRuntime._reason_observation_key(normalized)
            or normalized in {"raw", "response_body"}
            or normalized.startswith("raw_")
        )

    @staticmethod
    def _reason_observation_key(key: object) -> bool:
        normalized = normalize_result_key(key)
        return normalized == "reason" or normalized.endswith("_reason")

    @classmethod
    def _private_observation_texts(cls, value: object) -> tuple[str, ...]:
        texts: list[str] = []
        if isinstance(value, dict):
            for key, item in value.items():
                if cls._private_observation_key(key) or is_sensitive_result_key(key):
                    texts.extend(cls._nonempty_string_values(item))
                texts.extend(cls._private_observation_texts(item))
        elif isinstance(value, (list, tuple)):
            for item in value:
                texts.extend(cls._private_observation_texts(item))
        return tuple(dict.fromkeys(texts))

    @classmethod
    def _nonempty_string_values(cls, value: object) -> list[str]:
        if isinstance(value, str):
            return [value] if value else []
        if isinstance(value, dict):
            return [
                text
                for item in value.values()
                for text in cls._nonempty_string_values(item)
            ]
        if isinstance(value, (list, tuple)):
            return [
                text
                for item in value
                for text in cls._nonempty_string_values(item)
            ]
        return []

    @classmethod
    def _redact_private_observation_texts(
        cls,
        value: object,
        private_texts: tuple[str, ...],
    ) -> object:
        if isinstance(value, dict):
            return {
                str(key): cls._redact_private_observation_texts(item, private_texts)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [
                cls._redact_private_observation_texts(item, private_texts)
                for item in value
            ]
        if isinstance(value, str):
            safe = value
            for private_text in private_texts:
                safe = safe.replace(private_text, "[REDACTED]")
            return safe
        return value

    @classmethod
    def _is_recoverable_tool_failure(cls, observation: ToolObservation) -> bool:
        return (
            observation.status == "failed"
            and observation.permission_action == "allow"
            and get_tool_risk_tier(observation.tool_name) in {"T0", "T1"}
            and cls._observation_stop_reason(observation) == "failed"
        )

    @staticmethod
    def _observation_stop_reason(observation: ToolObservation) -> str:
        if observation.status == "permission_denied":
            return "permission_denied"
        if observation.status != "failed":
            return observation.status

        result = observation.result if isinstance(observation.result, dict) else {}
        error_code = str(result.get("error_code") or "").strip().casefold()
        nested = result.get("data")
        if not error_code and isinstance(nested, dict):
            error_code = str(nested.get("error_code") or "").strip().casefold()
        deterministic_sandbox_errors = {
            "sandbox_unknown_tool",
            "sandbox_patch_conflict",
            "sandbox_sensitive_path",
            "sandbox_path_blocked",
            "sandbox_path_readonly",
            "sandbox_invalid_arguments",
            "sandbox_context_missing",
            "sandbox_context_invalid",
            "sandbox_write_disabled",
            "sandbox_execution_disabled",
            "sandbox_output_limit",
            "sandbox_deadline_exhausted",
        }
        if error_code in deterministic_sandbox_errors:
            return "invalid_arguments"
        return "failed"

    def _observation_content(self, observation: dict[str, object]) -> str:
        safe_observation = self._safe_observation_projection(observation)
        encoded = json.dumps(safe_observation, ensure_ascii=False, sort_keys=True)
        limit = self.settings.codeagent_max_observation_bytes
        if len(encoded.encode("utf-8")) <= limit:
            return encoded
        summary = {
            "tool_call_id": safe_observation.get("tool_call_id"),
            "tool_name": safe_observation.get("tool_name"),
            "status": safe_observation.get("status"),
            "error_code": safe_observation.get("error_code"),
            "result_truncated": True,
        }
        return json.dumps(summary, ensure_ascii=False, sort_keys=True)

    def _bounded_messages(self, messages: list[dict[str, object]]) -> list[dict[str, object]]:
        budget_chars = self.settings.codeagent_agent_context_budget_tokens * 4
        selected = [dict(item) for item in messages]
        if not selected:
            return selected
        has_observations = len(selected) > 2
        system_limit = budget_chars // (6 if has_observations else 3)
        user_limit = budget_chars // 3 if has_observations else budget_chars - system_limit
        selected[0]["content"] = str(selected[0].get("content") or "")[:system_limit]
        if len(selected) > 1:
            selected[1]["content"] = str(selected[1].get("content") or "")[:user_limit]
        total = lambda: sum(len(str(item.get("content") or "")) for item in selected)
        while len(selected) > 3 and total() > budget_chars:
            selected.pop(2)
        if total() > budget_chars and len(selected) > 2:
            remaining = max(
                0,
                budget_chars
                - sum(len(str(item.get("content") or "")) for item in selected[:-1]),
            )
            selected[-1]["content"] = str(selected[-1].get("content") or "")[:remaining]
        return selected

    def _dynamic_result(
        self,
        request: AgentRunRequest,
        status: str,
        stop_reason: str,
        observations: list[dict[str, object]],
        decisions: list[dict[str, object]],
        *,
        final_answer: str = "",
        reason_codes: tuple[str, ...] = (),
        verification: dict[str, object] | None = None,
    ) -> dict[str, object]:
        public_observations = [
            self._safe_observation_projection(observation)
            for observation in observations
        ]
        return {
            "topic": request.query,
            "requested_by": request.requested_by,
            "status": status,
            "stop_reason": stop_reason,
            "route_type": "dynamic_agent",
            "runtime_version": "dynamic-agent-v1",
            "final_report": final_answer,
            "tool_results": public_observations,
            "mcp_tool_calls": list(public_observations),
            "decision_trace": list(decisions),
            "reason_codes": list(reason_codes),
            "verification": dict(verification or {}),
        }

    @staticmethod
    def _apply_rag_disclosure(
        answer: str,
        observations: list[dict[str, object]],
    ) -> str:
        degradations = [
            observation.get("result", {})
            for observation in observations
            if isinstance(observation.get("result"), dict)
        ]
        prefix = required_rag_disclosure(degradations)
        if not prefix:
            return answer
        normalized = answer.strip()
        known_prefixes = (
            RAG_UNAVAILABLE_DISCLOSURE,
            RAG_DEGRADED_DISCLOSURE,
            RAG_FAIL_CLOSED_DISCLOSURE,
        )
        stripped_prefix = True
        while stripped_prefix:
            stripped_prefix = False
            for stale_prefix in known_prefixes:
                if normalized.startswith(stale_prefix):
                    normalized = normalized[len(stale_prefix) :].lstrip()
                    stripped_prefix = True
                    break
        return f"{prefix}\n\n{normalized}" if normalized else prefix

    def _dynamic_terminal(
        self,
        request: AgentRunRequest,
        status: str,
        stop_reason: str,
        observations: list[dict[str, object]],
        decisions: list[dict[str, object]],
        *,
        final_answer: str = "",
        reason_codes: tuple[str, ...] = (),
        verification: dict[str, object] | None = None,
        error: str | None = None,
    ) -> AgentEvent:
        final_answer = self._apply_rag_disclosure(final_answer, observations)
        result = self._dynamic_result(
            request,
            status,
            stop_reason,
            observations,
            decisions,
            final_answer=final_answer,
            reason_codes=reason_codes,
            verification=verification,
        )
        event_name = "completed" if stop_reason == "completed" else "failed"
        message = (
            "Dynamic Agent completed with a grounded answer."
            if event_name == "completed"
            else f"Dynamic Agent stopped: {stop_reason}."
        )
        return self._event(
            event_name,
            "agent_runtime",
            message,
            stop_reason=stop_reason,
            result=result,
            error=error,
        )

    def _verify_dynamic_completion(
        self,
        request: AgentRunRequest,
        observations: list[dict[str, object]],
        decisions: list[dict[str, object]],
        proposed_answer: str,
    ):
        verifier_observations = self._completion_verifier_observations(observations)
        conflicts = [
            conflict
            for observation in verifier_observations
            for conflict in (
                list(observation.get("result", {}).get("conflicts") or [])
                if isinstance(observation.get("result"), dict)
                else []
            )
            if isinstance(conflict, dict)
        ]
        context = assemble_context(
            {
                "user_query": request.query,
                "tenant_id": request.tenant_id,
                "permission_tags": list(request.permission_tags),
                "dynamic_observations": verifier_observations,
                "dynamic_decisions": decisions[-1:],
                "conflicts": conflicts,
            },
            budget=self.settings.codeagent_agent_context_budget_tokens,
        )
        return verify_completion(
            context,
            proposed_answer,
            semantic_judge=self.semantic_judge,  # type: ignore[arg-type]
        )

    @classmethod
    def _completion_verifier_observations(
        cls,
        observations: list[dict[str, object]],
    ) -> list[dict[str, object]]:
        projected: list[dict[str, object]] = []
        has_succeeded_after = False
        for observation in reversed(observations):
            result = observation.get("result")
            candidate = ToolObservation(
                tool_call_id=str(observation.get("tool_call_id") or ""),
                tool_name=str(observation.get("tool_name") or ""),
                status=str(observation.get("status") or ""),
                permission_action=str(observation.get("permission_action") or ""),
                requires_human_confirm=bool(
                    observation.get("requires_human_confirm")
                ),
                result=dict(result) if isinstance(result, dict) else {},
                error_code=(
                    str(observation["error_code"])
                    if observation.get("error_code") is not None
                    else None
                ),
                reason=str(observation.get("reason") or ""),
            )
            if has_succeeded_after and cls._is_recoverable_tool_failure(candidate):
                continue
            projected.append(observation)
            if candidate.status == "succeeded":
                has_succeeded_after = True
        projected.reverse()
        return projected

    def _prepare_confirmation(
        self,
        request: AgentRunRequest,
        state: dict[str, object],
    ) -> dict[str, object]:
        reports = list(state.get("executor_reports") or [])
        latest_report = dict(reports[-1]) if reports else {}
        observations = list(latest_report.get("observations") or [])
        latest_observation = dict(observations[-1]) if observations else {}
        public_call_id = str(latest_observation.get("tool_call_id") or "")
        if not public_call_id:
            raise RuntimeError("Human confirmation requires a persisted tool_call_id.")
        db = self.gateway.db
        tool_call = (
            db.query(CodeAgentToolCall)
            .filter(
                CodeAgentToolCall.task_id == request.task_id,
                CodeAgentToolCall.tenant_id == request.tenant_id,
                CodeAgentToolCall.tool_call_id == public_call_id,
                CodeAgentToolCall.status == "waiting_confirmation",
            )
            .one()
        )
        task = (
            db.query(CodeAgentTask)
            .filter(
                CodeAgentTask.id == request.task_id,
                CodeAgentTask.tenant_id == request.tenant_id,
            )
            .one()
        )
        try:
            update_codeagent_task_waiting_confirmation(
                db,
                task,
                required_claim_id=request.execution_claim_id,
                commit=False,
            )
            token = issue_confirmation_token(
                db,
                tool_call,
                self.settings.codeagent_confirmation_secret,
                self.settings.codeagent_confirmation_ttl_seconds,
                commit=False,
            )
            latest_checkpoint = get_latest_task_checkpoint(db, task.id)
            checkpoint_version = (
                1 if latest_checkpoint is None else latest_checkpoint.checkpoint_version
            )
            if latest_checkpoint is None or latest_checkpoint.pending_tool_call_id != tool_call.id:
                checkpoint_version = (
                    1 if latest_checkpoint is None else latest_checkpoint.checkpoint_version + 1
                )
                checkpoint_state = dict(state)
                checkpoint_state.pop("tool_gateway", None)
                save_task_checkpoint(
                    db,
                    task.id,
                    checkpoint_version,
                    checkpoint_state,
                    tool_call.id,
                    commit=False,
                )
            db.commit()
        except Exception:
            db.rollback()
            raise
        db.refresh(tool_call)
        db.refresh(task)
        return {
            "tool_call_id": tool_call.tool_call_id,
            "checkpoint_version": checkpoint_version,
            "confirmation_token": token,
            "confirmation_expires_at": (
                tool_call.confirmation_expires_at.isoformat()
                if tool_call.confirmation_expires_at
                else None
            ),
        }

    def execute(self, request: AgentRunRequest) -> AgentRunResult:
        terminal: AgentEvent | None = None
        for event in self.run(request):
            terminal = event
        if terminal is None:
            raise RuntimeError("AgentRuntime produced no events.")
        state = dict(terminal.payload.get("result") or {})
        stop_reason = str(terminal.payload.get("stop_reason") or terminal.event)
        status = str(state.get("status") or terminal.event)
        return AgentRunResult(
            status=status,
            stop_reason=stop_reason,
            final_report=str(state.get("final_report") or ""),
            state=state,
        )
