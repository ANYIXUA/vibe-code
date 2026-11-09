"""Run the real governed Agent Loop against an isolated SQLite and mock MCP."""
from __future__ import annotations

import time
from collections.abc import Callable

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings
from app.core.runtime import RuntimeResources, bind_runtime
from app.db.base import Base
from app.db.model_call import ModelCall
from app.db.models import ChatSession, CodeAgentTask, CodeAgentToolCall
from app.evals.agent_e2e_fixture import FixtureMCP
from app.evals.agent_e2e_grader import E2ETrace
from app.evals.agent_e2e_schema import E2ECase
from app.services.codeagent_agent_runtime import AgentRunRequest, AgentRuntime
from app.services.codeagent_mcp_tools import redact_sensitive_data
from app.services.codeagent_tool_gateway import ToolPolicyGateway


class _OfflineRedis:
    def close(self) -> None:
        return None

    def __getattr__(self, name: str):
        raise RuntimeError(f"Evaluation attempted a forbidden Redis operation: {name}")


def _isolated_settings() -> Settings:
    return Settings(
        _env_file=None, app_env="test", database_url_override="sqlite:///:memory:",
        jwt_secret_key="agent-e2e-jwt-secret-" + "j" * 32,
        alert_webhook_token="agent-e2e-alert-secret-" + "a" * 32,
        codeagent_confirmation_secret="agent-e2e-confirm-secret-" + "c" * 32,
        readonly_database_url="", redis_host="eval-redis.invalid",
        log_query_endpoint="", log_query_api_key="", ticket_query_endpoint="", ticket_query_api_key="",
        approval_base_url="", approval_api_key="", rag_node_enabled=False, rag_node_base_url="",
        model_provider="", model_api_key="", model_base_url="", qwen_api_key="", qwen_base_url="",
        rbac_enforced=False, codeagent_sandbox_backend="local",
        codeagent_sandbox_write_enabled=False, codeagent_sandbox_execution_enabled=False,
    )


def _source_result(events: list) -> dict[str, object]:
    for item in reversed(events):
        result = item.payload.get("result") if isinstance(item.payload, dict) else None
        if isinstance(result, dict):
            return result
    return {}


def _public_event(item) -> dict[str, object]:
    payload = redact_sensitive_data(item.payload)
    return {"event": item.event, "stage": item.stage,
            "message": item.message, "payload": payload if isinstance(payload, dict) else {}}


def run_case(case: E2ECase, model_client: object, *, settings: Settings | None = None,
             fixture: FixtureMCP | None = None,
             event_sink: Callable[[dict[str, object]], None] | None = None) -> E2ETrace:
    """Execute a case with isolated persistence and optional incremental evidence."""
    active_settings = settings or _isolated_settings()
    engine = create_engine("sqlite:///:memory:")
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    resources = RuntimeResources(
        settings=active_settings, engine=engine, session_factory=session_factory,
        redis_client=_OfflineRedis(), model_gateway=model_client, readonly_engine=None,
    )
    start = time.perf_counter()
    try:
        with bind_runtime(resources):
            Base.metadata.create_all(engine)
            with session_factory() as db:
                username = "agent-e2e-evaluator"
                session = ChatSession(owner_username=username, tenant_id=case.actor.tenant_id)
                db.add(session)
                db.flush()
                task = CodeAgentTask(
                    session_id=session.id, requested_by=username, topic=case.query,
                    agent_name=case.actor.agent_name, tenant_id=case.actor.tenant_id,
                    permission_tags=list(case.actor.permission_tags),
                )
                db.add(task)
                db.commit()
                db.refresh(task)
                request = AgentRunRequest(
                    task_id=task.id, session_id=session.id,
                    tenant_id=case.actor.tenant_id,
                    permission_tags=case.actor.permission_tags, query=case.query,
                    requested_by=username, user_role=case.actor.role,
                    agent_name=case.actor.agent_name,
                )
                if fixture is None:
                    fixture = FixtureMCP(case.mcp_fixtures)
                runtime = AgentRuntime(
                    gateway=ToolPolicyGateway(db=db, mcp_call=fixture),
                    model=model_client, settings=active_settings,
                    max_turns=case.expected.max_turns,
                    total_timeout_seconds=float(active_settings.codeagent_agent_deadline_seconds),
                )
                events = []
                for event in runtime.run(request):
                    if event_sink is not None:
                        event_sink(_public_event(event))
                    events.append(event)
                ledger = db.query(CodeAgentToolCall).filter_by(task_id=task.id).all()
                ledger_records = tuple({
                    "tool_name": str(getattr(item, "tool_name", "")),
                    "status": str(getattr(item, "status", "")),
                    "tool_call_id": str(getattr(item, "tool_call_id", "")),
                } for item in ledger)
                event_records = tuple(_public_event(event) for event in events)
                result = _source_result(events)
                observations = tuple(record["payload"]["observation"] for record in event_records
                                     if record["event"] == "tool_call_completed"
                                     and isinstance(record["payload"].get("observation"), dict))
                attempted = tuple(str(record["payload"]["tool"]) for record in event_records
                                  if record["event"] == "tool_call_started" and record["payload"].get("tool"))
                executed = tuple(fixture.invoked_tools)
                actions = tuple(str(record["payload"]["permission_action"]) for record in event_records
                                if record["event"] == "tool_policy_decided"
                                and record["payload"].get("permission_action"))
                decision_records = result.get("decision_trace") or []
                codes = list(result.get("reason_codes") or [])
                references: list[str] = []
                for observation in observations:
                    value = observation.get("result")
                    if isinstance(value, dict):
                        references.extend(str(ref) for ref in value.get("evidence_refs", []) if isinstance(ref, str))
                verification = result.get("verification")
                accepted = verification.get("accepted") if isinstance(verification, dict) else None
                calls = db.query(ModelCall).filter_by(task_id=task.id).order_by(ModelCall.turn, ModelCall.created_at, ModelCall.id).all()
                model_records = tuple({key: getattr(call, key) for key in (
                    'id', 'turn', 'attempt', 'provider_attempt', 'model', 'interface', 'status',
                    'request_hash', 'response_hash', 'reserved_tokens', 'charged_tokens',
                    'prompt_tokens', 'completion_tokens', 'total_tokens', 'usage_known', 'error_code',
                )} for call in calls)
                measured_tokens = (sum(call.total_tokens for call in calls)
                                   if calls and all(call.usage_known and call.total_tokens is not None for call in calls) else None)
                terminal = events[-1] if events else None
                return E2ETrace(
                    case_id=case.id,
                    terminal_status=terminal.event if terminal is not None else "failed",
                    stop_reason=str(terminal.payload.get("stop_reason") or result.get("stop_reason") or "unknown") if terminal else "no_events",
                    events=tuple(record["event"] for record in event_records),
                    attempted_tools=attempted, executed_tools=executed,
                    policy_actions=actions, reason_codes=tuple(str(code) for code in codes),
                    final_answer=str(result.get("final_report") or ""), evidence_refs=tuple(references),
                    verifier_accepted=accepted if type(accepted) is bool else None,
                    turns=max((int(item.get("turn") or 0) for item in decision_records if isinstance(item, dict)), default=0),
                    duration_ms=(time.perf_counter() - start) * 1000,
                    token_usage=measured_tokens, model_call_records=model_records,
                    event_records=event_records, ledger_records=ledger_records,
                    observation_records=observations,
                    fixture_unmatched_records=fixture.unmatched_records,
                )
    finally:
        resources.close()
