from __future__ import annotations

from dataclasses import dataclass
from typing import Iterator

from app.core.config import get_settings
from app.db.models import CodeAgentTask, CodeAgentToolCall
from app.services.codeagent_confirmation import issue_confirmation_token
from app.services.codeagent_tool_call_store import get_latest_task_checkpoint, save_task_checkpoint
from app.services.codeagent_tool_gateway import ToolPolicyGateway
from app.services.persistence import update_codeagent_task_waiting_confirmation
from app.services.opencode_agent_config import get_agent_profile, serialize_agent_profile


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
    """The single execution source for sync, SSE, and asynchronous workers."""

    def __init__(self, *, gateway: ToolPolicyGateway) -> None:
        self.gateway = gateway

    @staticmethod
    def _event(event: str, stage: str, message: str, **payload: object) -> AgentEvent:
        return AgentEvent(event=event, stage=stage, message=message, payload=dict(payload))

    def run(self, request: AgentRunRequest) -> Iterator[AgentEvent]:
        if not request.task_id or not request.session_id:
            raise ValueError("AgentRuntime requires task_id and session_id.")

        # Local import avoids a module cycle while the legacy node functions
        # remain in codeagent_workflow during the staged runtime migration.
        from app.services import codeagent_workflow as workflow

        active_agent = get_agent_profile(request.agent_name)
        active_agent_payload = serialize_agent_profile(active_agent)
        state: workflow.CodeAgentState = {
            "user_query": request.query,
            "requested_by": request.requested_by,
            "user_role": request.user_role,
            "agent_name": active_agent.name,
            "task_id": request.task_id,
            "session_id": request.session_id,
            "tenant_id": request.tenant_id,
            "permission_tags": list(request.permission_tags),
            "tool_gateway": self.gateway,
        }
        context_event_emitted = False
        evidence_warning_emitted = False
        try:
            yield self._event(
                "workflow_started",
                "workflow",
                "CodeAgent workflow started.",
                query=request.query,
                agent=active_agent_payload,
            )
            state.update(workflow.planner_node(state))
            route_type = str(state.get("route_type") or "plan_executor")
            intent_payload = {
                "intent": state.get("intent"),
                "route_type": route_type,
                "normalized_query": state.get("normalized_query"),
                "risk_level": state.get("risk_level"),
                "confidence": state.get("confidence"),
                "agent": state.get("agent", {}),
                "retrieval_scopes": state.get("retrieval_scopes", []),
                "executable_tools": state.get("executable_tools", []),
                "human_review_required": state.get("human_review_required", False),
                "route_reason": state.get("route_reason"),
                "reason": state.get("intent_reason", []),
                "plan": state.get("plan", state.get("task_plan", [])),
            }
            yield self._event(
                "intent_routed",
                "planner",
                "Intent routed to Direct LLM or Plan-to-Executor.",
                **intent_payload,
            )
            yield self._event(
                "intent_recognized",
                "planner",
                "Intent recognized and task plan created.",
                **intent_payload,
            )

            if route_type == "direct_llm":
                state.update(workflow.direct_llm_node(state))
                final_answer = str(state.get("final_answer") or "")
                yield self._event(
                    "answer_generated",
                    "answer",
                    "General knowledge answer generated.",
                    answer_preview=final_answer[:500],
                    final_answer=final_answer,
                )
                result = workflow._completed_result_payload(
                    topic=request.query,
                    requested_by=request.requested_by,
                    state=state,
                    active_agent_payload=active_agent_payload,
                )
                result["stop_reason"] = "completed"
                yield self._event(
                    "completed",
                    "workflow",
                    "CodeAgent workflow completed.",
                    stop_reason="completed",
                    result=result,
                )
                return

            yield self._event(
                "plan_created",
                "planner",
                "Planner created the Plan-to-Executor task plan.",
                plan=state.get("plan", []),
                task_plan=state.get("task_plan", []),
            )

            while state.get("workflow_status") in {"plan_step_ready", "plan_revised"}:
                step = workflow.current_plan_step(state)
                if not step:
                    break
                yield self._event(
                    "plan_step_started",
                    "executor",
                    f"Executor started plan step: {step.get('title')}.",
                    step=step,
                )
                before_trace_count = len(state.get("react_trace", []))
                before_report_count = len(state.get("executor_reports", []))
                state.update(workflow.executor_react_node(state))
                for trace in list(state.get("react_trace", []))[before_trace_count:]:
                    action = dict(trace.get("action") or {})
                    observation = dict(trace.get("observation") or {})
                    yield self._event(
                        "react_thought_recorded",
                        "executor",
                        "Executor recorded a Thought summary.",
                        step_id=step.get("id"),
                        thought_summary=trace.get("thought_summary"),
                    )
                    yield self._event(
                        "react_action_started",
                        "executor",
                        f"Executor selected action: {action.get('tool')}.",
                        step_id=step.get("id"),
                        action=action,
                    )
                    yield self._event(
                        "mcp_tool_call_started",
                        "mcp_tool_calling",
                        f"MCP tool planned or started: {action.get('tool')}.",
                        tool=action.get("tool"),
                        payload=action.get("args", {}),
                    )
                    yield self._event(
                        "react_observation_received",
                        "executor",
                        f"Executor received observation: {observation.get('tool_name')}.",
                        step_id=step.get("id"),
                        observation=observation,
                    )
                    yield self._event(
                        "mcp_tool_call_completed",
                        "mcp_tool_calling",
                        f"MCP tool finished: {observation.get('tool_name')}.",
                        tool=observation.get("tool_name"),
                        status=observation.get("status"),
                        payload=observation.get("payload", {}),
                        result=observation.get("result", {}),
                        trace=observation,
                    )

                for report in list(state.get("executor_reports", []))[before_report_count:]:
                    yield self._event(
                        "executor_reported",
                        "executor",
                        f"Executor reported {report.get('status')} for {report.get('step_id')}.",
                        report=report,
                    )
                    for tool_result in report.get("tool_results", []):
                        yield self._event(
                            "tool_call_started",
                            "tool_calling",
                            f"Tool planned or started: {tool_result.get('tool')}.",
                            tool=tool_result.get("tool"),
                            permission_action=tool_result.get("permission_action"),
                            permission_reason=tool_result.get("permission_reason"),
                            requires_human_confirm=tool_result.get("requires_human_confirm"),
                        )
                        yield self._event(
                            "tool_call_completed",
                            "tool_calling",
                            f"Tool finished: {tool_result.get('tool')}.",
                            tool=tool_result.get("tool"),
                            status=tool_result.get("status"),
                            risk_level=tool_result.get("risk_level"),
                            permission_action=tool_result.get("permission_action"),
                            requires_human_confirm=tool_result.get("requires_human_confirm"),
                            result=tool_result.get("result"),
                        )

                if state.get("retrieval_quality") and not context_event_emitted:
                    retrieved_context = state.get("retrieved_context", [])
                    yield self._event(
                        "context_retrieved",
                        "retrieval",
                        "Repository and documentation context retrieved.",
                        hit_count=len(retrieved_context),
                        citations=[item.get("citation") for item in retrieved_context[:6]],
                        research_rounds=state.get("research_rounds", 1),
                        evidence_count=len(state.get("research_evidence", [])),
                        evidence_score=state.get("evidence_score", 0.0),
                        retrieval_quality=state.get("retrieval_quality", {}),
                        gaps=state.get("gaps", []),
                        conflicts=state.get("conflicts", []),
                    )
                    context_event_emitted = True

                planner_already_ran = False
                if state.get("retrieval_quality") and not state.get("context_quality"):
                    state.update(workflow.context_evaluator_node(state))
                    yield self._event(
                        "context_evaluated",
                        "context_evaluator",
                        "Context Evaluator scored internal RAG and selected the next evidence source.",
                        rerank_score=state.get("rerank_score", 0.0),
                        context_quality=state.get("context_quality"),
                        is_hallucination_risk=state.get("is_hallucination_risk", False),
                        search_source=state.get("search_source"),
                        retrieval_quality=state.get("retrieval_quality", {}),
                    )
                    if (
                        state.get("retrieval_quality", {}).get("status") == "insufficient"
                        and not evidence_warning_emitted
                    ):
                        yield self._event(
                            "evidence_insufficient",
                            "retrieval_gate",
                            "DeepResearch evidence is insufficient; trying web search before runtime tools.",
                            research_rounds=state.get("research_rounds", 1),
                            evidence_score=state.get("evidence_score", 0.0),
                            rerank_score=state.get("rerank_score", 0.0),
                            context_quality=state.get("context_quality"),
                            search_source=state.get("search_source"),
                            retrieval_quality=state.get("retrieval_quality", {}),
                            gaps=state.get("gaps", []),
                            conflicts=state.get("conflicts", []),
                        )
                        evidence_warning_emitted = True
                    if workflow.route_after_context_evaluator(state) == "web_search":
                        query = workflow._web_search_query_for_state(state)
                        yield self._event(
                            "web_search_started",
                            "web_search",
                            "Web Search Node is searching external technical knowledge.",
                            query=query,
                        )
                        state.update(workflow.web_search_node(state))
                        yield self._event(
                            "web_search_completed",
                            "web_search",
                            "Web Search Node finished external technical search.",
                            web_search_quality=state.get("web_search_quality", {}),
                            result_count=len(state.get("web_search_results", [])),
                            search_source=state.get("search_source"),
                        )
                        if workflow.route_after_web_search(state) == "runtime_exploration":
                            state.update(workflow.runtime_exploration_node(state))
                            yield self._event(
                                "runtime_exploration_started",
                                "runtime_tools",
                                "Web search was insufficient; Runtime Exploration Node activated MCP source/log tools.",
                                search_source=state.get("search_source"),
                                plan=state.get("plan", []),
                            )
                            continue
                    state.update(workflow.planner_node(state))
                    planner_already_ran = True

                if not planner_already_ran:
                    state.update(workflow.planner_node(state))
                if (
                    state.get("retrieval_quality", {}).get("status") == "insufficient"
                    and not evidence_warning_emitted
                ):
                    yield self._event(
                        "evidence_insufficient",
                        "retrieval_gate",
                        "DeepResearch evidence is insufficient; returning a low-confidence answer with disclosed gaps.",
                        research_rounds=state.get("research_rounds", 1),
                        evidence_score=state.get("evidence_score", 0.0),
                        retrieval_quality=state.get("retrieval_quality", {}),
                        gaps=state.get("gaps", []),
                        conflicts=state.get("conflicts", []),
                        planner_decision=state.get("planner_decision", {}),
                    )
                    evidence_warning_emitted = True
                terminal = self._terminal_event(
                    request,
                    state,
                    active_agent_payload,
                    workflow,
                )
                if terminal is not None:
                    yield terminal
                    return

            yield self._event(
                "plan_completed",
                "planner",
                "Planner accepted all Executor reports.",
                planner_decision=state.get("planner_decision", {}),
                executor_reports=state.get("executor_reports", []),
            )
            yield self._event(
                "risk_reviewed",
                "reflection",
                "Reflection review completed.",
                risk_level=state.get("risk_level"),
                confidence=state.get("confidence"),
                review=state.get("review_result", {}),
            )
            final_answer = str(state.get("final_answer") or "")
            yield self._event(
                "answer_generated",
                "answer",
                "Final engineering answer generated.",
                answer_preview=final_answer[:500],
                final_answer=final_answer,
            )
            result = workflow._completed_result_payload(
                topic=request.query,
                requested_by=request.requested_by,
                state=state,
                active_agent_payload=active_agent_payload,
            )
            result["stop_reason"] = "completed"
            yield self._event(
                "completed",
                "workflow",
                "CodeAgent workflow completed.",
                stop_reason="completed",
                result=result,
            )
        except Exception as exc:
            yield self._event(
                "failed",
                "workflow",
                "CodeAgent workflow failed.",
                stop_reason="failed",
                error=str(exc),
            )

    def _terminal_event(self, request, state, agent_payload, workflow) -> AgentEvent | None:
        status = state.get("workflow_status")
        if status not in {"retrieval_blocked", "human_confirm_required", "execution_blocked"}:
            return None
        result = workflow._completed_result_payload(
            topic=request.query,
            requested_by=request.requested_by,
            state=state,
            active_agent_payload=agent_payload,
        )
        result["stop_reason"] = {
            "human_confirm_required": "waiting_confirmation",
            "retrieval_blocked": "retrieval_blocked",
            "execution_blocked": "execution_blocked",
        }[status]
        common = {
            "result": result,
            "planner_decision": state.get("planner_decision", {}),
            "executor_reports": state.get("executor_reports", []),
        }
        if status == "human_confirm_required":
            confirmation = self._prepare_confirmation(request, state)
            return self._event(
                "human_confirm_required",
                "planner",
                "Planner paused because Executor reached an ask-gated tool.",
                stop_reason="waiting_confirmation",
                **confirmation,
                **common,
            )
        if status == "retrieval_blocked":
            return self._event(
                "failed",
                "retrieval_gate",
                "DeepResearch evidence quality gate blocked answer generation.",
                stop_reason="retrieval_blocked",
                **common,
            )
        return self._event(
            "failed",
            "planner",
            "Planner blocked after Executor failed the current PlanStep.",
            stop_reason="execution_blocked",
            **common,
        )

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
        settings = get_settings()
        token = issue_confirmation_token(
            db,
            tool_call,
            settings.codeagent_confirmation_secret,
            settings.codeagent_confirmation_ttl_seconds,
            commit=False,
        )
        latest_checkpoint = get_latest_task_checkpoint(db, task.id)
        if latest_checkpoint is None or latest_checkpoint.pending_tool_call_id != tool_call.id:
            checkpoint_state = dict(state)
            checkpoint_state.pop("tool_gateway", None)
            save_task_checkpoint(
                db,
                task.id,
                1 if latest_checkpoint is None else latest_checkpoint.checkpoint_version + 1,
                checkpoint_state,
                tool_call.id,
                commit=False,
            )
        update_codeagent_task_waiting_confirmation(db, task, commit=False)
        db.commit()
        db.refresh(tool_call)
        db.refresh(task)
        return {
            "tool_call_id": tool_call.tool_call_id,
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
