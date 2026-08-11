from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated, Literal

import anyio
from fastapi import APIRouter, Depends, Query, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from redis.exceptions import RedisError
from sqlalchemy.orm import Session

from app.api.dependencies.auth import AuthenticatedUser, get_current_user
from app.core.errors import ApiError, ErrorCode
from app.core.logging import log_exception
from app.core.observability import get_trace_id
from app.core.retry import ExponentialBackoff
from app.core.runtime import get_runtime
from app.db.session import get_db
from app.db.models import CURRENT_RUNTIME_VERSION, CodeAgentToolCall
from app.services.codeagent_confirmation import (
    InvalidConfirmationToken,
    validate_persisted_confirmation,
)
from app.services.codeagent_code_index import (
    build_call_graph,
    clear_code_index_cache,
    get_code_index_summary,
    list_api_routes,
    search_symbols,
)
from app.services.codeagent_intent import classify_codeagent_intent, intent_to_dict
from app.services.codeagent_mcp_tools import mcp_tool_definitions_as_dicts
from app.services.codeagent_rbac import (
    evaluate_role_agent_access,
    get_role_summary,
    load_rbac_policy,
    resolve_role_agent_profiles,
    resolve_role_tool_access,
    serialize_tool_access,
)
from app.services.codeagent_retrieval import (
    clear_retrieval_cache,
    retrieve_context_batch_for_scopes,
    search_api_docs,
    search_code,
    search_docs,
)
from app.services.codeagent_tool_audit import audit_agent_tool_call
from app.services.codeagent_tool_call_store import ToolCallStateConflict, transition_tool_call
from app.services.codeagent_tool_runtime import (
    execute_readonly_sql,
    query_api_reference,
    query_error_code,
    query_logs,
    query_tickets,
    runtime_result_to_dict,
)
from app.services.codeagent_tools import list_tool_specs, sql_validation_to_dict, validate_readonly_sql
from app.services.opencode_agent_config import (
    get_agent_profile as _load_agent_profile,
    load_opencode_project_config,
    serialize_agent_profile,
)
from app.services.policy_availability import PolicyUnavailableError
from app.services.persistence import (
    TaskStateConflict,
    count_owned_codeagent_tasks_by_status,
    create_message,
    create_codeagent_task as persist_codeagent_task,
    create_session,
    get_owned_session,
    get_owned_task,
    list_owned_codeagent_tasks,
    list_codeagent_task_events,
    serialize_codeagent_task_event,
    update_codeagent_task_failed,
    update_codeagent_task_queued_after_confirmation,
)
from app.services.qwen_client import qwen_status
from app.services.rag_knowledge_client import (
    normalize_public_fallback_strategy,
    normalize_public_rag_status,
    project_public_rag_trace,
)
from app.services.task_queue import enqueue_codeagent_task


router = APIRouter()
logger = logging.getLogger(__name__)
RETRIEVAL_STRATEGY = "local_keyword"


def _external_rag_strategy_suffix() -> str:
    return "+external_rag" if get_runtime().settings.rag_node_enabled else ""


def _retrieval_strategy() -> str:
    return f"{RETRIEVAL_STRATEGY}{_external_rag_strategy_suffix()}"


class CodeAgentTaskRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=4000)
    agent: str = Field(default="general", min_length=1, max_length=80)
    session_id: str | None = Field(default=None, min_length=1, max_length=36)
    context: dict[str, object] = Field(default_factory=dict)


class ForkCodeAgentTaskRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=4000)
    agent: str | None = Field(default=None, min_length=1, max_length=80)
    context: dict[str, object] = Field(default_factory=dict)


class IntentPreviewRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=4000)


class RetrievalSearchRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=4000)
    top_k: int = Field(default=5, ge=1, le=20)


class CodeSymbolSearchRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=4000)
    top_k: int = Field(default=10, ge=1, le=50)


class CodeCallGraphRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=4000)
    top_k: int = Field(default=3, ge=1, le=10)
    max_related: int = Field(default=8, ge=1, le=50)


class ErrorCodeQueryRequest(BaseModel):
    error_code: str = Field(..., min_length=3, max_length=20)
    task_id: str | None = None
    session_id: str | None = None


class LogQueryRequest(BaseModel):
    trace_id: str | None = Field(default=None, max_length=120)
    keyword: str | None = Field(default=None, max_length=200)
    api_path: str | None = Field(default=None, max_length=300)
    limit: int = Field(default=20, ge=1, le=50)
    task_id: str | None = None
    session_id: str | None = None


class TicketQueryRequest(BaseModel):
    keyword: str = Field(default="", max_length=300)
    limit: int = Field(default=5, ge=1, le=20)
    task_id: str | None = None
    session_id: str | None = None


class ApiDocToolQueryRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=4000)
    top_k: int = Field(default=5, ge=1, le=20)
    task_id: str | None = None
    session_id: str | None = None


class ReadonlySqlValidationRequest(BaseModel):
    sql: str = Field(..., min_length=1, max_length=5000)
    task_id: str | None = None
    session_id: str | None = None
    max_rows: int = Field(default=100, ge=1, le=500)


class ReadonlySqlExecutionRequest(ReadonlySqlValidationRequest):
    human_confirmed: bool = Field(default=False)


class ConfirmToolCallRequest(BaseModel):
    tool_call_id: str = Field(..., min_length=1, max_length=120)
    decision: Literal["approve", "reject"]
    confirmation_token: str = Field(..., min_length=20, max_length=2000)


def _serialize_task(task) -> dict[str, object]:
    return {
        "task_id": task.id,
        "parent_task_id": task.parent_task_id,
        "session_id": task.session_id,
        "requested_by": task.requested_by,
        "tenant_id": task.tenant_id,
        "permission_tags": task.permission_tags,
        "runtime_version": task.runtime_version,
        "query": task.topic,
        "agent": task.agent_name,
        "status": task.status,
        "retry_count": task.retry_count,
        "last_error": task.last_error,
        "next_retry_at": task.next_retry_at.isoformat() if task.next_retry_at else None,
        "plan": task.plan,
        "findings": task.findings,
        "final_answer": task.final_report,
        "created_at": task.created_at.isoformat() if task.created_at else None,
        "updated_at": task.updated_at.isoformat() if task.updated_at else None,
    }


def _current_policy():
    try:
        return load_rbac_policy()
    except PolicyUnavailableError as exc:
        raise _policy_unavailable_error() from exc


def _policy_unavailable_error() -> ApiError:
    return ApiError(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        code=ErrorCode.POLICY_UNAVAILABLE,
        message="A required authorization policy is unavailable.",
    )


def _get_agent_profile(agent_name: str | None = None):
    try:
        return _load_agent_profile(agent_name)
    except PolicyUnavailableError as exc:
        raise _policy_unavailable_error() from exc


def _forbidden(detail: str) -> ApiError:
    return ApiError(
        status_code=status.HTTP_403_FORBIDDEN,
        code=ErrorCode.AUTH_FORBIDDEN,
        message=detail,
    )


def _require_agent_access(current_user: AuthenticatedUser, agent_name: str) -> None:
    decision = evaluate_role_agent_access(_current_policy(), current_user["role"], agent_name)
    if not decision.allowed:
        raise _forbidden(decision.reason)


def _serialize_agent_for_role(role: str, agent_payload: dict[str, object]) -> dict[str, object]:
    agent = _get_agent_profile(str(agent_payload.get("name") or "general"))
    tools = {
        tool_name: serialize_tool_access(resolve_role_tool_access(_current_policy(), role, agent, tool_name))
        for tool_name in agent.tools
        if tool_name != "*"
    }
    return {**agent_payload, "tools": tools}


def _require_tool_not_denied(current_user: AuthenticatedUser, tool_name: str, agent_name: str = "general") -> None:
    decision = resolve_role_tool_access(
        _current_policy(),
        current_user["role"],
        _get_agent_profile(agent_name),
        tool_name,
    )
    if decision.action == "deny":
        raise _forbidden(decision.reason)


def format_sse_event(payload: dict[str, object]) -> str:
    event_name = str(payload.get("event") or "message")
    return f"event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _task_event_sse_payload(event) -> dict[str, object]:
    payload = dict(event.payload or {})
    payload.setdefault("sequence", event.sequence)
    payload.setdefault("event", event.event)
    payload.setdefault("stage", event.stage)
    payload.setdefault("message", event.message)
    payload["created_at"] = event.created_at.isoformat() if event.created_at else None
    return payload


@dataclass(frozen=True)
class _TaskEventSnapshot:
    sequence: int
    event: str
    stage: str
    message: str
    payload: dict[str, object]
    created_at: object


def _read_events_once(
    session_factory: Callable[[], Session],
    task_id: str,
    owner_username: str,
    tenant_id: str,
    after_sequence: int,
) -> tuple[tuple[_TaskEventSnapshot, ...], bool]:
    db = session_factory()
    try:
        events = list_codeagent_task_events(
            db,
            task_id,
            owner_username,
            tenant_id=tenant_id,
            after_sequence=after_sequence,
            limit=100,
        )
        task = get_owned_task(
            db,
            task_id,
            owner_username,
            tenant_id=tenant_id,
        )
        snapshots = tuple(
            _TaskEventSnapshot(
                sequence=int(event.sequence),
                event=str(event.event),
                stage=str(event.stage),
                message=str(event.message),
                payload=dict(event.payload or {}),
                created_at=event.created_at,
            )
            for event in events
        )
        task_is_terminal = task is None or task.status in {"completed", "failed"}
        return snapshots, task_is_terminal
    finally:
        db.close()


async def stream_task_events(
    task_id: str,
    owner_username: str,
    tenant_id: str,
    after_sequence: int,
    max_wait_seconds: int,
    session_factory: Callable[[], Session],
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> AsyncIterator[str]:
    """Stream owned task events with a fresh database session for every poll.

    A non-positive wait is an authorized, empty stream: it performs no polling
    and does not sleep. Positive waits are capped at five minutes.
    """

    if max_wait_seconds <= 0:
        return

    settings = get_runtime().settings
    backoff = ExponentialBackoff(
        base_seconds=settings.sse_poll_initial_seconds,
        max_seconds=settings.sse_poll_max_seconds,
        multiplier=settings.sse_poll_multiplier,
        jitter_ratio=settings.sse_poll_jitter_ratio,
        random_float=random.random,
    )
    last_sequence = int(after_sequence)
    deadline = clock() + min(float(max_wait_seconds), 300.0)
    delay_attempt = 1

    while clock() < deadline:
        events, task_is_terminal = await anyio.to_thread.run_sync(
            _read_events_once,
            session_factory,
            task_id,
            owner_username,
            tenant_id,
            last_sequence,
        )
        if events:
            delay_attempt = 1
            for event in events:
                last_sequence = max(last_sequence, event.sequence)
                yield format_sse_event(_task_event_sse_payload(event))
                if event.event in {"completed", "failed"}:
                    return
            if task_is_terminal:
                return
            continue
        if task_is_terminal:
            return

        remaining_seconds = max(0.0, deadline - clock())
        if remaining_seconds <= 0:
            return
        delay = min(backoff.delay_for_attempt(delay_attempt), remaining_seconds)
        delay_attempt += 1
        await sleep(delay)


def _audit_runtime_tool(
    *,
    db: Session,
    requested_by: str,
    tool_name: str,
    action: str,
    risk_level: str,
    input_summary: dict[str, object],
    output_summary: dict[str, object],
    started_at: float,
    task_id: str | None = None,
    session_id: str | None = None,
    tenant_id: str = "default",
    permission_tags: list[str] | None = None,
) -> dict[str, object]:
    """
      记录工具“实际执行后”的输入输出结果
    :param db:
    :param requested_by:
    :param tool_name:
    :param action:
    :param risk_level:
    :param input_summary:
    :param output_summary:
    :param started_at:
    :param task_id:
    :param session_id:
    :return:
    """
    status_value = str(output_summary.get("status") or "success")
    audit = audit_agent_tool_call(
        db=db,
        requested_by=requested_by,
        tool_name=tool_name,
        action=action,
        status=status_value,
        risk_level=risk_level,
        input_summary=input_summary,
        output_summary=output_summary,
        task_id=task_id,
        session_id=session_id,
        started_at=started_at,
        tenant_id=tenant_id,
        permission_tags=permission_tags,
    )
    return {"audit_id": audit.id, "requested_by": requested_by, "result": audit.output_summary}


def _pending_count_from_xpending(value: object) -> int:
    if isinstance(value, dict):
        return int(value.get("pending") or 0)
    if isinstance(value, (list, tuple)) and value:
        return int(value[0] or 0)
    return 0


def _codeagent_queue_status() -> dict[str, object]:
    settings = get_runtime().settings
    client = get_runtime().redis_client
    pending = client.xpending(settings.redis_codeagent_stream, settings.redis_codeagent_group)
    return {
        "stream": settings.redis_codeagent_stream,
        "consumer_group": settings.redis_codeagent_group,
        "stream_length": int(client.xlen(settings.redis_codeagent_stream)),
        "pending": _pending_count_from_xpending(pending),
        "retry_schedule": settings.redis_codeagent_retry_schedule,
        "retry_scheduled": int(client.zcard(settings.redis_codeagent_retry_schedule)),
        "dlq_stream": settings.redis_codeagent_dlq_stream,
        "dlq_length": int(client.xlen(settings.redis_codeagent_dlq_stream)),
    }


@router.post("/intent/preview")
def preview_intent(
    payload: IntentPreviewRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, object]:
    intent = classify_codeagent_intent(payload.query)
    return {"requested_by": current_user["username"], "query": payload.query, "intent": intent_to_dict(intent)}


@router.get("/tools")
def list_tools(current_user: AuthenticatedUser = Depends(get_current_user)) -> dict[str, object]:
    role = current_user["role"]
    agent = _get_agent_profile("general")
    tools = []
    for spec in list_tool_specs():
        tool_name = str(spec.get("name") or "")
        tools.append(
            {
                **spec,
                "access": serialize_tool_access(resolve_role_tool_access(_current_policy(), role, agent, tool_name)),
            }
        )
    return {
        "requested_by": current_user["username"],
        "role": get_role_summary(_current_policy(), role),
        "tools": tools,
        "mcp_tools": mcp_tool_definitions_as_dicts(),
    }


@router.get("/llm/status")
def get_llm_status(current_user: AuthenticatedUser = Depends(get_current_user)) -> dict[str, object]:
    return {"requested_by": current_user["username"], "llm": qwen_status()}


@router.get("/agents")
def list_codeagent_agents(current_user: AuthenticatedUser = Depends(get_current_user)) -> dict[str, object]:
    try:
        config = load_opencode_project_config()
    except PolicyUnavailableError as exc:
        raise _policy_unavailable_error() from exc
    policy = _current_policy()
    role = current_user["role"]
    try:
        role_agents = resolve_role_agent_profiles(policy, role)
    except PolicyUnavailableError as exc:
        raise _policy_unavailable_error() from exc
    allowed_agents = [_serialize_agent_for_role(role, agent) for agent in role_agents]
    default_agent = str(config.get("default_agent") or "general")
    if allowed_agents and default_agent not in {str(agent.get("name")) for agent in allowed_agents}:
        default_agent = str(allowed_agents[0].get("name"))
    return {
        "requested_by": current_user["username"],
        "role": get_role_summary(policy, role),
        "schema": config.get("schema"),
        "default_agent": default_agent,
        "instructions": config.get("instructions", []),
        "mcp": config.get("mcp", {}),
        "agents": allowed_agents,
    }


@router.post("/retrieval/code")
def search_code_context(
    payload: RetrievalSearchRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, object]:
    return {
        "requested_by": current_user["username"],
        "query": payload.query,
        "retrieval_strategy": RETRIEVAL_STRATEGY,
        "hits": search_code(payload.query, payload.top_k),
    }


@router.post("/retrieval/docs")
def search_doc_context(
    payload: RetrievalSearchRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, object]:
    return {
        "requested_by": current_user["username"],
        "query": payload.query,
        "retrieval_strategy": RETRIEVAL_STRATEGY,
        "hits": search_docs(payload.query, payload.top_k),
    }


@router.post("/retrieval/api-docs")
def search_api_doc_context(
    payload: RetrievalSearchRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, object]:
    return {
        "requested_by": current_user["username"],
        "query": payload.query,
        "retrieval_strategy": RETRIEVAL_STRATEGY,
        "hits": search_api_docs(payload.query, payload.top_k),
    }


@router.post("/retrieval/context")
def retrieve_codeagent_context(
    payload: RetrievalSearchRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, object]:
    intent = classify_codeagent_intent(payload.query)
    batch = retrieve_context_batch_for_scopes(
        payload.query,
        intent.retrieval_scopes,
        payload.top_k,
        allow_external_rag=False,
    )
    return {
        "requested_by": current_user["username"],
        "query": payload.query,
        "retrieval_strategy": RETRIEVAL_STRATEGY,
        "intent": intent_to_dict(intent),
        "hits": batch.hits,
        "rag_status": normalize_public_rag_status(batch.rag_status),
        "rag_trace": project_public_rag_trace(batch.rag_trace),
        "fallback_strategy": normalize_public_fallback_strategy(batch.fallback_strategy),
    }


@router.post("/retrieval/cache/clear")
def clear_codeagent_retrieval_cache(current_user: AuthenticatedUser = Depends(get_current_user)) -> dict[str, object]:
    _require_tool_not_denied(current_user, "retrieval_cache_clear")
    clear_retrieval_cache()
    clear_code_index_cache()
    return {"requested_by": current_user["username"], "status": "cleared"}


@router.get("/code-index/summary")
def get_code_structure_summary(current_user: AuthenticatedUser = Depends(get_current_user)) -> dict[str, object]:
    return {"requested_by": current_user["username"], "summary": get_code_index_summary()}


@router.get("/code-index/api-routes")
def get_code_api_routes(current_user: AuthenticatedUser = Depends(get_current_user)) -> dict[str, object]:
    return {"requested_by": current_user["username"], "api_routes": list_api_routes()}


@router.post("/code-index/symbols/search")
def search_code_symbols(
    payload: CodeSymbolSearchRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, object]:
    return {"requested_by": current_user["username"], "query": payload.query, "symbols": search_symbols(payload.query, payload.top_k)}


@router.post("/code-index/call-graph")
def get_code_call_graph(
    payload: CodeCallGraphRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, object]:
    return {
        "requested_by": current_user["username"],
        "query": payload.query,
        "graph": build_call_graph(payload.query, payload.top_k, payload.max_related),
    }


@router.post("/tools/error-code/query")
def query_error_code_tool(
    payload: ErrorCodeQueryRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    _require_tool_not_denied(current_user, "error_code_query")
    started_at = time.perf_counter()
    result = runtime_result_to_dict(query_error_code(payload.error_code))
    return _audit_runtime_tool(
        db=db,
        requested_by=current_user["username"],
        tenant_id=current_user["tenant_id"],
        permission_tags=current_user["permission_tags"],
        tool_name="error_code_query",
        action="query",
        risk_level="low",
        input_summary={"error_code": payload.error_code},
        output_summary=result,
        task_id=payload.task_id,
        session_id=payload.session_id,
        started_at=started_at,
    )


@router.post("/tools/logs/query")
def query_logs_tool(
    payload: LogQueryRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    _require_tool_not_denied(current_user, "log_query")
    started_at = time.perf_counter()
    result = runtime_result_to_dict(
        query_logs(trace_id=payload.trace_id, keyword=payload.keyword, api_path=payload.api_path, limit=payload.limit)
    )
    return _audit_runtime_tool(
        db=db,
        requested_by=current_user["username"],
        tenant_id=current_user["tenant_id"],
        permission_tags=current_user["permission_tags"],
        tool_name="log_query",
        action="query",
        risk_level="medium",
        input_summary=payload.model_dump(),
        output_summary=result,
        task_id=payload.task_id,
        session_id=payload.session_id,
        started_at=started_at,
    )


@router.post("/tools/tickets/query")
def query_tickets_tool(
    payload: TicketQueryRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    _require_tool_not_denied(current_user, "ticket_query")
    started_at = time.perf_counter()
    result = runtime_result_to_dict(query_tickets(payload.keyword, payload.limit))
    return _audit_runtime_tool(
        db=db,
        requested_by=current_user["username"],
        tenant_id=current_user["tenant_id"],
        permission_tags=current_user["permission_tags"],
        tool_name="ticket_query",
        action="query",
        risk_level="medium",
        input_summary=payload.model_dump(),
        output_summary=result,
        task_id=payload.task_id,
        session_id=payload.session_id,
        started_at=started_at,
    )


@router.post("/tools/api-docs/query")
def query_api_docs_tool(
    payload: ApiDocToolQueryRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    _require_tool_not_denied(current_user, "api_doc_search")
    started_at = time.perf_counter()
    result = runtime_result_to_dict(query_api_reference(payload.query, payload.top_k))
    return _audit_runtime_tool(
        db=db,
        requested_by=current_user["username"],
        tenant_id=current_user["tenant_id"],
        permission_tags=current_user["permission_tags"],
        tool_name="api_doc_search",
        action="query",
        risk_level="low",
        input_summary=payload.model_dump(),
        output_summary=result,
        task_id=payload.task_id,
        session_id=payload.session_id,
        started_at=started_at,
    )


@router.get("/runtime/status")
def get_codeagent_runtime_status(
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    _require_tool_not_denied(current_user, "log_query")
    return {
        "requested_by": current_user["username"],
        "task_status": count_owned_codeagent_tasks_by_status(
            db,
            current_user["username"],
            tenant_id=current_user["tenant_id"],
        ),
        "queue": _codeagent_queue_status(),
    }


@router.get("/tasks")
def list_codeagent_tasks_for_user(
    status_filter: Annotated[str | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    tasks = list_owned_codeagent_tasks(
        db,
        current_user["username"],
        tenant_id=current_user["tenant_id"],
        status_filter=status_filter,
        limit=limit,
    )
    return {
        "requested_by": current_user["username"],
        "total": len(tasks),
        "tasks": [_serialize_task(task) for task in tasks],
    }


@router.post("/tasks")
def queue_codeagent_task(
    payload: CodeAgentTaskRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """
    异步任务模式
    :param payload:
    :param current_user:
    :param db:
    :return:
    """
    _require_agent_access(current_user, payload.agent)
    #加载用户选取的Agent配置
    agent = _get_agent_profile(payload.agent)
    #获取session
    if payload.session_id:
        session = get_owned_session(
            db,
            payload.session_id,
            current_user["username"],
            tenant_id=current_user["tenant_id"],
        )
        if not session:
            raise ApiError(
                status_code=status.HTTP_404_NOT_FOUND,
                code=ErrorCode.NOT_FOUND,
                message="Session not found.",
            )
    else:
        session = create_session(
            db,
            current_user["username"],
            f"CodeAgent: {payload.query[:40]}",
            tenant_id=current_user["tenant_id"],
        )
    #意图识别的入口
    intent = classify_codeagent_intent(payload.query)
    #创建任务记录
    #写入数据库
    task = persist_codeagent_task(
        db,
        session.id,
        current_user["username"],
        payload.query,
        agent_name=agent.name,
        tenant_id=current_user["tenant_id"],
        permission_tags=current_user["permission_tags"],
        runtime_version=CURRENT_RUNTIME_VERSION,
    )
    #写入会话消息
    create_message(db, session.id, "user", f"CodeAgent request: {payload.query}", current_user["username"])
    try:
        #任务队列
        enqueue_codeagent_task(task.id, reason="codeagent_request")
    except RedisError:
        update_codeagent_task_failed(
            db,
            task,
            "CodeAgent task queueing failed.",
            required_claim_id=None,
        )
        raise
    except Exception as exc:
        #入队失败，task更新为失败
        update_codeagent_task_failed(
            db,
            task,
            "CodeAgent task queueing failed.",
            required_claim_id=None,
        )
        log_exception(
            logger,
            event="codeagent_task_queue_failed",
            component="api",
            error_code=ErrorCode.INTERNAL_ERROR.value,
            exception=exc,
            safe_fields={"trace_id": get_trace_id(), "task_id": task.id, "operation": "enqueue"},
        )
        raise ApiError(500, ErrorCode.INTERNAL_ERROR, "CodeAgent task queueing failed.") from exc

    return {#返回任务创建成功的，前端拿到后调对应的接口查看最终结果
        "message": "CodeAgent task queued.",
        "task": _serialize_task(task),
        "agent": serialize_agent_profile(agent),
        "intent": intent_to_dict(intent),
        "context": payload.context,
    }


@router.post("/tasks/{parent_task_id}/fork")
def fork_codeagent_task(
    parent_task_id: str,
    payload: ForkCodeAgentTaskRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    parent = get_owned_task(
        db,
        parent_task_id,
        current_user["username"],
        tenant_id=current_user["tenant_id"],
    )
    if parent is None:
        raise ApiError(
            status_code=status.HTTP_404_NOT_FOUND,
            code=ErrorCode.TASK_NOT_FOUND,
            message="Parent task not found.",
        )
    if set(parent.permission_tags or []) != set(current_user["permission_tags"]):
        raise _forbidden("Parent task permission tags do not match the active user boundary.")

    agent_name = payload.agent or parent.agent_name
    _require_agent_access(current_user, agent_name)
    agent = _get_agent_profile(agent_name)
    intent = classify_codeagent_intent(payload.query)
    child = persist_codeagent_task(
        db,
        parent.session_id,
        parent.requested_by,
        payload.query,
        agent_name=agent.name,
        tenant_id=parent.tenant_id,
        permission_tags=list(parent.permission_tags or []),
        runtime_version=parent.runtime_version,
        parent_task_id=parent.id,
        sandbox_binding_id=parent.sandbox_binding_id,
    )
    create_message(
        db,
        parent.session_id,
        "user",
        f"CodeAgent fork request: {payload.query}",
        parent.requested_by,
    )
    try:
        enqueue_codeagent_task(child.id, reason="codeagent_fork")
    except RedisError:
        update_codeagent_task_failed(
            db,
            child,
            "CodeAgent fork queueing failed.",
            required_claim_id=None,
        )
        raise
    except Exception as exc:
        update_codeagent_task_failed(
            db,
            child,
            "CodeAgent fork queueing failed.",
            required_claim_id=None,
        )
        log_exception(
            logger,
            event="codeagent_fork_queue_failed",
            component="api",
            error_code=ErrorCode.INTERNAL_ERROR.value,
            exception=exc,
            safe_fields={
                "trace_id": get_trace_id(),
                "task_id": child.id,
                "operation": "enqueue_fork",
            },
        )
        raise ApiError(500, ErrorCode.INTERNAL_ERROR, "CodeAgent fork queueing failed.") from exc

    return {
        "message": "CodeAgent child task queued.",
        "task": _serialize_task(child),
        "agent": serialize_agent_profile(agent),
        "intent": intent_to_dict(intent),
        "context": payload.context,
    }


@router.post("/tasks/{task_id}/confirm")
def confirm_codeagent_tool_call(
    task_id: str,
    payload: ConfirmToolCallRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    task = get_owned_task(
        db,
        task_id,
        current_user["username"],
        tenant_id=current_user["tenant_id"],
    )
    if task is None:
        raise ApiError(404, ErrorCode.TASK_NOT_FOUND, "CodeAgent task not found.")
    if set(task.permission_tags or []) != set(current_user["permission_tags"]):
        raise _forbidden("Task permission tags do not match the active user boundary.")
    tool_call = (
        db.query(CodeAgentToolCall)
        .filter(
            CodeAgentToolCall.task_id == task.id,
            CodeAgentToolCall.tenant_id == task.tenant_id,
            CodeAgentToolCall.tool_call_id == payload.tool_call_id,
        )
        .one_or_none()
    )
    if tool_call is None:
        raise ApiError(404, ErrorCode.NOT_FOUND, "Pending tool call not found.")
    if task.status != "waiting_confirmation" or tool_call.status != "waiting_confirmation":
        raise ApiError(
            409,
            ErrorCode.TASK_STATE_CONFLICT,
            "Tool call is not waiting for confirmation.",
        )
    try:
        validate_persisted_confirmation(
            payload.confirmation_token,
            tool_call,
            current_user["username"],
            get_runtime().settings.codeagent_confirmation_secret,
        )
    except InvalidConfirmationToken as exc:
        raise _forbidden("Confirmation credentials are invalid.") from exc

    next_status = "approved" if payload.decision == "approve" else "canceled"
    result_summary = (
        dict(tool_call.result_summary or {})
        if payload.decision == "approve"
        else {
            "status": "human_rejected",
            "summary": f"Tool call rejected by {current_user['username']}.",
        }
    )
    try:
        update_codeagent_task_queued_after_confirmation(
            db,
            task,
            required_claim_id=None,
            commit=False,
        )
    except TaskStateConflict as exc:
        log_exception(
            logger,
            event="codeagent_confirmation_state_conflict",
            component="api",
            error_code=ErrorCode.TASK_STATE_CONFLICT.value,
            exception=exc,
            safe_fields={
                "trace_id": get_trace_id(),
                "task_id": task_id,
                "operation": "confirm_tool_call",
                "attempt": exc.attempts,
                "retry_delay_ms": 0,
            },
            level=logging.WARNING,
        )
        raise ApiError(
            409,
            ErrorCode.TASK_STATE_CONFLICT,
            "Task confirmation conflicted with a concurrent state change.",
        ) from exc
    try:
        tool_call = transition_tool_call(
            db,
            tenant_id=task.tenant_id,
            task_id=task.id,
            tool_call_id=tool_call.tool_call_id,
            expected_status="waiting_confirmation",
            expected_claim_id=None,
            next_status=next_status,
            confirmation_token_hash=None,
            confirmation_expires_at=None,
            result_summary=result_summary,
            commit=False,
            # The task transition above shares this transaction. A retry after
            # rollback would approve the tool without reapplying the task state.
            max_attempts=1,
        )
    except ToolCallStateConflict as exc:
        log_exception(
            logger,
            event="codeagent_confirmation_tool_state_conflict",
            component="api",
            error_code=ErrorCode.TASK_STATE_CONFLICT.value,
            exception=exc,
            safe_fields={
                "trace_id": get_trace_id(),
                "task_id": task_id,
                "operation": "confirm_tool_call",
                "attempt": exc.attempts,
                "retry_delay_ms": 0,
                "metadata": {"tool_call_id": payload.tool_call_id},
            },
            level=logging.WARNING,
        )
        raise ApiError(
            409,
            ErrorCode.TASK_STATE_CONFLICT,
            "Tool call confirmation was already consumed.",
        ) from exc
    db.commit()
    db.refresh(task)
    db.refresh(tool_call)
    reason = f"human_confirmation_{'approved' if payload.decision == 'approve' else 'rejected'}"
    try:
        enqueue_codeagent_task(task.id, reason=reason)
    except RedisError:
        update_codeagent_task_failed(
            db,
            task,
            "Confirmed task could not be requeued.",
            required_claim_id=None,
        )
        raise
    except Exception as exc:
        update_codeagent_task_failed(
            db,
            task,
            "Confirmed task could not be requeued.",
            required_claim_id=None,
        )
        log_exception(
            logger,
            event="codeagent_confirmation_requeue_failed",
            component="api",
            error_code=ErrorCode.INTERNAL_ERROR.value,
            exception=exc,
            safe_fields={"trace_id": get_trace_id(), "task_id": task.id, "operation": "requeue"},
        )
        raise ApiError(500, ErrorCode.INTERNAL_ERROR, "Confirmed task could not be requeued.") from exc
    return {
        "task_id": task.id,
        "tool_call_id": tool_call.tool_call_id,
        "status": tool_call.status,
        "task_status": task.status,
    }


@router.get("/tasks/{task_id}")
def get_codeagent_task(
    task_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    task = get_owned_task(
        db,
        task_id,
        current_user["username"],
        tenant_id=current_user["tenant_id"],
    )
    if not task:
        raise ApiError(status.HTTP_404_NOT_FOUND, ErrorCode.TASK_NOT_FOUND, "Task not found.")
    return {"task": _serialize_task(task), "intent": intent_to_dict(classify_codeagent_intent(task.topic))}


@router.get("/tasks/{task_id}/events")
def list_codeagent_task_events_for_task(
    task_id: str,
    after_sequence: int | None = None,
    limit: int = 200,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    task = get_owned_task(
        db,
        task_id,
        current_user["username"],
        tenant_id=current_user["tenant_id"],
    )
    if not task:
        raise ApiError(status.HTTP_404_NOT_FOUND, ErrorCode.TASK_NOT_FOUND, "Task not found.")
    events = list_codeagent_task_events(
        db,
        task.id,
        current_user["username"],
        tenant_id=current_user["tenant_id"],
        after_sequence=after_sequence,
        limit=limit,
    )
    return {"task_id": task.id, "events": [serialize_codeagent_task_event(event) for event in events]}


@router.get("/tasks/{task_id}/events/stream")
def stream_codeagent_task_events_for_task(
    task_id: str,
    after_sequence: int | None = None,
    max_wait_seconds: int = 30,
    current_user: AuthenticatedUser = Depends(get_current_user),
) -> StreamingResponse:
    runtime = get_runtime()
    owner_username = str(current_user["username"])
    tenant_id = str(current_user["tenant_id"])
    authorization_db = runtime.session_factory()
    try:
        task = get_owned_task(
            authorization_db,
            task_id,
            owner_username,
            tenant_id=tenant_id,
        )
    finally:
        authorization_db.close()
    if not task:
        raise ApiError(status.HTTP_404_NOT_FOUND, ErrorCode.TASK_NOT_FOUND, "Task not found.")

    authorized_task_id = str(task.id)
    copied_after_sequence = int(after_sequence or 0)

    return StreamingResponse(
        stream_task_events(
            task_id=authorized_task_id,
            owner_username=owner_username,
            tenant_id=tenant_id,
            after_sequence=copied_after_sequence,
            max_wait_seconds=max_wait_seconds,
            session_factory=runtime.session_factory,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/tools/readonly-sql/validate")
def validate_sql_tool_request(
    payload: ReadonlySqlValidationRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    _require_tool_not_denied(current_user, "readonly_sql_query")
    started_at = time.perf_counter()
    settings = get_runtime().settings
    try:
        validation = validate_readonly_sql(
            payload.sql,
            min(payload.max_rows, settings.readonly_sql_max_rows),
        )
    except PolicyUnavailableError as exc:
        raise _policy_unavailable_error() from exc
    validation_payload = sql_validation_to_dict(validation)
    audit = audit_agent_tool_call(
        db=db,
        requested_by=current_user["username"],
        tenant_id=current_user["tenant_id"],
        permission_tags=current_user["permission_tags"],
        tool_name="readonly_sql_query",
        action="validate",
        status="validated" if validation.allowed else "blocked",
        risk_level=validation.risk_level,
        input_summary={"sql": payload.sql, "max_rows": payload.max_rows},
        output_summary=validation_payload,
        task_id=payload.task_id,
        session_id=payload.session_id,
        started_at=started_at,
    )
    return {"audit_id": audit.id, "requested_by": current_user["username"], "validation": validation_payload}


@router.post("/tools/readonly-sql/execute")
def execute_sql_tool_request(
    payload: ReadonlySqlExecutionRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    _require_tool_not_denied(current_user, "readonly_sql_query")
    started_at = time.perf_counter()
    if not payload.human_confirmed:
        result = {
            "status": "blocked",
            "summary": "readonly SQL execution requires human_confirmed=true",
            "data": {"rows": [], "row_count": 0},
        }
    else:
        try:
            result = runtime_result_to_dict(execute_readonly_sql(payload.sql, payload.max_rows))
        except PolicyUnavailableError as exc:
            raise _policy_unavailable_error() from exc
    return _audit_runtime_tool(
        db=db,
        requested_by=current_user["username"],
        tenant_id=current_user["tenant_id"],
        permission_tags=current_user["permission_tags"],
        tool_name="readonly_sql_query",
        action="execute",
        risk_level="medium",
        input_summary=payload.model_dump(),
        output_summary=result,
        task_id=payload.task_id,
        session_id=payload.session_id,
        started_at=started_at,
    )
