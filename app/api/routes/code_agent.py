from __future__ import annotations

import re
import asyncio
import json
import logging
from http import HTTPStatus
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated, Literal

import anyio
from fastapi import APIRouter, Depends, Query, Request, WebSocket, WebSocketDisconnect, status
from pydantic import BaseModel, Field, StrictBool
from python_multipart.exceptions import MultipartParseError
from redis.exceptions import RedisError
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from app.api.dependencies.auth import (
    AuthenticatedUser,
    authenticate_access_token,
    get_current_user,
    get_internal_user,
)
from app.core.config import DEMO_ROLE
from app.core.errors import ApiError, ErrorCode
from app.core.logging import log_exception
from app.core.observability import get_trace_id
from app.core.retry import ExponentialBackoff
from app.core.runtime import bind_runtime, get_runtime
from app.db.session import get_db
from app.db.models import CURRENT_RUNTIME_VERSION, ChatSession, CodeAgentAttachment, CodeAgentAttachmentTask, CodeAgentToolCall
from app.services.codeagent_attachment_parser import MAX_FILE, SUPPORTED_TYPES
from app.services.codeagent_attachments import (
    AttachmentError, UPLOAD_SECONDS, attachment_model_status, bind_attachment,
    configured_attachment_model, discard_upload, public_attachment, reserve_upload, store_attachment,
)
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
from app.services.codeagent_intent import classify_codeagent_intent, intent_to_dict, _extract_entities
from app.services.codeagent_mcp_tools import mcp_tool_definitions_as_dicts
from app.services.codeagent_report_summary import build_summary_input, generate_summary
from app.services.codeagent_repository_binding import get_task_repository_binding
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
from app.services.codeagent_tool_call_store import ToolCallStateConflict, get_latest_task_checkpoint, transition_tool_call
from app.services.codeagent_tool_runtime import (
    execute_readonly_sql,
    query_api_reference,
    query_error_code,
    query_logs,
    query_tickets,
    runtime_result_to_dict,
)
from app.services.codeagent_tools import list_tool_specs, sql_validation_to_dict, validate_readonly_sql
from app.services.model_errors import ModelGatewayError
from app.services.model_gateway import get_model_gateway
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
    list_codeagent_task_ancestors,
    list_owned_codeagent_tasks,
    list_codeagent_task_events,
    serialize_codeagent_task_event,
    update_codeagent_task_failed,
    update_codeagent_task_queued_after_confirmation,
    request_codeagent_task_cancel,
)
from app.services.qwen_client import qwen_status
from app.services.rag_knowledge_client import (
    normalize_public_fallback_strategy,
    normalize_public_rag_status,
    project_public_rag_trace,
)
from app.services.task_queue import enqueue_codeagent_task
from app.services.codeagent_dispatch_outbox import flush_task_dispatch_outbox, stage_task_dispatch
from app.services.codeagent_skills import infer_skill_snapshot, load_skill


router = APIRouter()
logger = logging.getLogger(__name__)
RETRIEVAL_STRATEGY = "local_keyword"


# 根据外部 RAG 开关，生成公开检索策略的后缀。
def _external_rag_strategy_suffix() -> str:
    return "+external_rag" if get_runtime().settings.rag_node_enabled else ""


# 组合本地关键词检索与可选外部 RAG 的策略名称。
def _retrieval_strategy() -> str:
    return f"{RETRIEVAL_STRATEGY}{_external_rag_strategy_suffix()}"


class AttachmentTaskInput(BaseModel):
    query: str = Field(default="", max_length=4000)
    file_id: str | None = Field(default=None, min_length=36, max_length=36)
    web_search: StrictBool | None = None
    skill: str | None = Field(default=None, min_length=1, max_length=64)
    operation_id: str | None = Field(default=None, min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_.:-]+$")
    expected_repository_version: int | None = Field(default=None, ge=0, strict=True)


class AttachmentMultipartParser(MultiPartParser):
    ended = False

    def on_end(self) -> None:
        self.ended = True
        super().on_end()


class CodeAgentTaskRequest(AttachmentTaskInput):
    agent: str = Field(default="general", min_length=1, max_length=80)
    session_id: str | None = Field(default=None, min_length=1, max_length=36)
    context: dict[str, object] = Field(default_factory=dict)


class ForkCodeAgentTaskRequest(AttachmentTaskInput):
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


# 将任务 ORM 对象转换为包含状态、租约、重试和结果的接口字段。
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
        "web_search": getattr(task, "web_search", None),
        "agent": task.agent_name,
        "status": task.status,
        "cancel_requested_at": task.cancel_requested_at.isoformat() if task.cancel_requested_at else None,
        "heartbeat_at": task.heartbeat_at.isoformat() if task.heartbeat_at else None,
        "lease_expires_at": task.lease_expires_at.isoformat() if task.lease_expires_at else None,
        "retry_count": task.retry_count,
        "last_error": task.last_error,
        "next_retry_at": task.next_retry_at.isoformat() if task.next_retry_at else None,
        "plan": task.plan,
        "findings": task.findings,
        "final_answer": task.final_report,
        "created_at": task.created_at.isoformat() if task.created_at else None,
        "updated_at": task.updated_at.isoformat() if task.updated_at else None,
    }


def _serialize_task_with_attachment(db: Session, task) -> dict[str, object]:
    result = _serialize_task(task)
    binding = db.get(CodeAgentAttachmentTask, task.id)
    if binding is not None:
        row = db.get(CodeAgentAttachment, binding.file_id)
        result["attachment"] = (public_attachment(row) if row and row.status == "ready"
                                else {"file_id": binding.file_id, "expired": True})
        result["attachment_result"] = binding.result
    return result


def _attachment_binding(db, payload, user, session_id, file_id):
    if not file_id:
        if not payload.query.strip():
            raise ApiError(422, ErrorCode.VALIDATION_ERROR, "请输入问题或添加附件。")
        return None, None
    settings = get_runtime().settings
    try:
        row = bind_attachment(db, file_id, user["tenant_id"], user["username"], session_id)
        return row, configured_attachment_model(settings) if payload.query.strip() else None
    except AttachmentError as exc:
        db.rollback()
        raise ApiError(exc.status, exc.code, str(exc)) from exc


def _public_turn(turn) -> dict[str, object]:
    return {
        "task_id": turn.id,
        "query": turn.topic,
        "status": turn.status,
        "final_answer": turn.final_report if turn.status == "completed" else "",
    }


def _previous_turns(db: Session, task, current_user: AuthenticatedUser) -> list[dict[str, object]]:
    if set(task.permission_tags or []) != set(current_user["permission_tags"]):
        return []
    return [_public_turn(turn) for turn in list_codeagent_task_ancestors(db, task)]


# 加载当前 RBAC 策略，并将读取失败转换为统一的服务不可用错误。
def _current_policy():
    try:
        return load_rbac_policy()
    except PolicyUnavailableError as exc:
        raise _policy_unavailable_error() from exc


# 构造策略不可用时的 503 错误，阻止在缺少授权规则时继续执行。
def _policy_unavailable_error() -> ApiError:
    return ApiError(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        code=ErrorCode.POLICY_UNAVAILABLE,
        message="A required authorization policy is unavailable.",
    )


# 读取指定 Agent 的配置，并统一处理策略文件不可用的情况。
def _get_agent_profile(agent_name: str | None = None):
    try:
        return _load_agent_profile(agent_name)
    except PolicyUnavailableError as exc:
        raise _policy_unavailable_error() from exc


# 将权限拒绝原因封装为统一的 403 错误。
def _forbidden(detail: str) -> ApiError:
    return ApiError(
        status_code=status.HTTP_403_FORBIDDEN,
        code=ErrorCode.AUTH_FORBIDDEN,
        message=detail,
    )


# 检查当前角色能否使用指定 Agent，未获授权时立即拒绝。
def _require_agent_access(current_user: AuthenticatedUser, agent_name: str) -> None:
    decision = evaluate_role_agent_access(_current_policy(), current_user["role"], agent_name)
    if not decision.allowed:
        raise _forbidden(decision.reason)


# 将 Agent 的工具权限与当前角色约束合并后返回。
def _serialize_agent_for_role(
    role: str, agent_payload: dict[str, object], *, include_role_access: bool = False
) -> dict[str, object]:
    if role == DEMO_ROLE:
        return {"name": agent_payload["name"], "description": agent_payload["description"]}
    if not include_role_access:
        return agent_payload
    agent = _get_agent_profile(str(agent_payload.get("name") or "general"))
    tools = {
        tool_name: serialize_tool_access(resolve_role_tool_access(_current_policy(), role, agent, tool_name))
        for tool_name in agent.tools
        if tool_name != "*"
    }
    return {**agent_payload, "tools": tools}


# 叠加角色与 Agent 的工具策略，阻止被明确禁止的工具请求。
def _require_tool_not_denied(current_user: AuthenticatedUser, tool_name: str, agent_name: str = "general") -> None:
    decision = resolve_role_tool_access(
        _current_policy(),
        current_user["role"],
        _get_agent_profile(agent_name),
        tool_name,
    )
    if decision.action == "deny":
        raise _forbidden(decision.reason)


def _require_web_search_access(payload: AttachmentTaskInput, current_user: AuthenticatedUser, agent_name: str) -> None:
    if payload.web_search is not True:
        return
    if current_user["role"] == DEMO_ROLE:
        raise _forbidden("联网检索需要登录账号。")
    if not payload.query.strip():
        raise ApiError(status.HTTP_422_UNPROCESSABLE_ENTITY, ErrorCode.VALIDATION_ERROR, "联网检索需要输入关键词或问题。")
    _require_tool_not_denied(current_user, "web_search_engine", agent_name)
    settings = get_runtime().settings
    if not settings.web_research_enabled or not settings.bocha_api_key.strip():
        raise ApiError(status.HTTP_503_SERVICE_UNAVAILABLE, ErrorCode.DEPENDENCY_UNAVAILABLE,
                       "联网检索暂未启用，请联系管理员配置博查搜索。")


def _resolve_skill_snapshot(
    payload: AttachmentTaskInput,
    *,
    agent_name: str,
    file_id: str | None,
    parent_snapshot: dict[str, str] | None = None,
) -> dict[str, str] | None:
    name = payload.skill
    if name is None:
        if ("skill" not in payload.model_fields_set and agent_name == "general"
                and file_id is None and payload.web_search is not True):
            return infer_skill_snapshot(payload.query, parent_snapshot)
        return None

    try:
        return load_skill(name)
    except KeyError as exc:
        raise ApiError(
            HTTPStatus.UNPROCESSABLE_ENTITY,
            ErrorCode.VALIDATION_ERROR,
            "未知的 Skill。",
        ) from exc


# 补齐事件序号、阶段和时间字段，生成 WebSocket 的公开事件载荷。
def _task_event_payload(event) -> dict[str, object]:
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


# 使用短生命周期数据库会话，读取租户和用户可见的任务状态与一页事件。
def _read_events_once(
    session_factory: Callable[[], Session],
    task_id: str,
    owner_username: str,
    tenant_id: str,
    after_sequence: int,
    include_preview: bool = False,
    load_finished_previews: bool = False,
):
    db = session_factory()
    try:
        task = get_owned_task(db, task_id, owner_username, tenant_id=tenant_id)
        task_status = None if task is None else str(task.status)
        events = list_codeagent_task_events(
            db,
            task_id,
            owner_username,
            tenant_id=tenant_id,
            after_sequence=after_sequence,
            limit=100,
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
        if include_preview:
            from app.services.codeagent_response_preview import read_finished_response_previews, read_response_preview

            preview, finished_previews = None, ()
            claim = getattr(task, "execution_claim_id", None)
            if claim and task_status in {"running", "completed", "failed"} and not getattr(task, "cancel_requested_at", None):
                redis = get_runtime().redis_client
                scope = dict(task_id=task_id, execution_claim_id=claim, tenant_id=tenant_id, owner_username=owner_username)
                if task_status == "running":
                    preview = read_response_preview(redis, **scope)
                if load_finished_previews or (not snapshots and task_status in {"completed", "failed"}) or any(
                    event.event in {"model_response_discarded", "answer_generated", "verification_passed"}
                    for event in snapshots
                ):
                    finished_previews = read_finished_response_previews(redis, **scope)
            return snapshots, task_status, preview, finished_previews
        return snapshots, task_status
    finally:
        db.close()


async def _wait_for_websocket_activity(websocket: WebSocket, delay: float) -> bool:
    """在事件流空闲退避期间等待断连或心跳消息。

    断连时返回 False；等待超时则表示可以继续下一次数据库轮询。
    """

    try:
        message = await asyncio.wait_for(websocket.receive(), timeout=delay)
    except TimeoutError:
        return True
    if message["type"] == "websocket.disconnect":
        return False
    text = message.get("text")
    if text:
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            payload = {}
        if payload.get("type") == "ping":
            await websocket.send_json({"type": "pong"})
    return True


async def stream_task_events_over_websocket(
    websocket: WebSocket,
    task_id: str,
    owner_username: str,
    tenant_id: str,
    after_sequence: int,
    session_factory: Callable[[], Session],
    wait_for_activity: Callable[[WebSocket, float], Awaitable[bool]] = _wait_for_websocket_activity,
) -> None:
    """通过已认证的 WebSocket 回放并持续跟随持久化任务事件。"""

    settings = get_runtime().settings
    backoff = ExponentialBackoff(
        base_seconds=settings.websocket_poll_initial_seconds,
        max_seconds=settings.websocket_poll_max_seconds,
        multiplier=settings.websocket_poll_multiplier,
        jitter_ratio=settings.websocket_poll_jitter_ratio,
        random_float=random.random,
    )
    last_sequence = max(0, int(after_sequence))
    delay_attempt = 1
    last_preview_revision = None
    sent_finished_previews = set()
    load_finished_previews = True

    try:
        while True:
            events, task_status, preview, finished_previews = await anyio.to_thread.run_sync(
                _read_events_once,
                session_factory,
                task_id,
                owner_username,
                tenant_id,
                last_sequence,
                True,
                load_finished_previews,
            )
            load_finished_previews = False
            if events:
                delay_attempt = 1
                for event in events:
                    last_sequence = max(last_sequence, event.sequence)
                    await websocket.send_json(
                        {
                            "type": "task_event",
                            "task_id": task_id,
                            "sequence": event.sequence,
                            "task_status": task_status,
                            "event": _task_event_payload(event),
                        }
                    )
            for finished in finished_previews:
                if finished["stream_id"] not in sent_finished_previews:
                    await websocket.send_json({"type": "finished_response_preview", "task_id": task_id, "preview": finished})
                    sent_finished_previews.add(finished["stream_id"])
            if events:
                # 继续排空所有历史分页，不能被较早的暂停或终态事件截断。
                continue
            if task_status is None or task_status in {"completed", "failed", "cancelled", "waiting_confirmation"}:
                await websocket.send_json(
                    {
                        "type": "stream_paused" if task_status == "waiting_confirmation" else "stream_end",
                        "task_id": task_id,
                        "last_sequence": last_sequence,
                        "task_status": task_status,
                    }
                )
                await websocket.close(code=1000)
                return

            if preview is not None:
                identity = (preview["stream_id"], preview["revision"])
                if identity != last_preview_revision:
                    await websocket.send_json({"type": "response_preview", "task_id": task_id, "preview": preview})
                    last_preview_revision = identity
                    delay_attempt = 1

            delay = backoff.delay_for_attempt(delay_attempt)
            if preview is not None and preview["state"] in {"generating", "received"}:
                delay = min(delay, 0.1)
            delay_attempt += 1
            if not await wait_for_activity(websocket, delay):
                return
    except WebSocketDisconnect:
        return
    except Exception as exc:
        await _close_websocket_after_internal_error(
            websocket,
            exception=exc,
            task_id=task_id,
            operation="stream_task_events",
        )


# 先发送约定的错误消息，再使用指定状态码关闭 WebSocket。
async def _close_websocket_with_error(
    websocket: WebSocket,
    *,
    code: ErrorCode,
    message: str,
    close_code: int,
) -> None:
    await websocket.send_json(
        {
            "type": "error",
            "error": {"code": code.value, "message": message},
        }
    )
    await websocket.close(code=close_code)


# 记录脱敏的内部异常，并尽力通知客户端及关闭事件流。
async def _close_websocket_after_internal_error(
    websocket: WebSocket,
    *,
    exception: Exception,
    task_id: str,
    operation: str,
) -> None:
    log_exception(
        logger,
        event="codeagent_websocket_internal_error",
        component="api",
        error_code=ErrorCode.INTERNAL_ERROR.value,
        exception=exception,
        safe_fields={
            "trace_id": get_trace_id(),
            "task_id": task_id,
            "operation": operation,
        },
    )
    try:
        await websocket.send_json(
            {
                "type": "error",
                "error": {
                    "code": ErrorCode.INTERNAL_ERROR.value,
                    "message": "The task event stream failed.",
                },
            }
        )
    except Exception:
        pass
    try:
        await websocket.close(code=1011)
    except Exception:
        pass


# 在独立会话中验证令牌和任务归属，返回已校验的用户及租户身份。
def _authorize_websocket_task(
    session_factory: Callable[[], Session],
    token: str,
    task_id: str,
) -> tuple[str, str, str | None]:
    db = session_factory()
    try:
        current_user = authenticate_access_token(db, token)
        owner_username = str(current_user["username"])
        tenant_id = str(current_user["tenant_id"])
        task = get_owned_task(
            db,
            task_id,
            owner_username,
            tenant_id=tenant_id,
        )
        return owner_username, tenant_id, str(task.id) if task else None
    finally:
        db.close()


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


# 兼容 Redis 客户端不同的 XPENDING 返回格式，提取待确认数量。
def _pending_count_from_xpending(value: object) -> int:
    if isinstance(value, dict):
        return int(value.get("pending") or 0)
    if isinstance(value, (list, tuple)) and value:
        return int(value[0] or 0)
    return 0


# 汇总任务流、消费组、重试队列与死信队列的当前积压。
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


# 预览请求的意图分类，供调用方了解后续处理方向。
@router.post("/intent/preview")
def preview_intent(
    payload: IntentPreviewRequest,
    current_user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, object]:
    intent = classify_codeagent_intent(payload.query)
    return {"requested_by": current_user["username"], "query": payload.query, "intent": intent_to_dict(intent)}


# 返回完整工具目录，并附加当前角色与 general Agent 的工具权限信息。
@router.get("/tools")
def list_tools(current_user: AuthenticatedUser = Depends(get_internal_user)) -> dict[str, object]:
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


# 返回当前模型接入状态和治理能力摘要。
@router.get("/llm/status")
def get_llm_status(current_user: AuthenticatedUser = Depends(get_internal_user)) -> dict[str, object]:
    return {"requested_by": current_user["username"], "llm": qwen_status(),
            "attachment_model": attachment_model_status(get_runtime().settings),
            "attachment_types": sorted(SUPPORTED_TYPES | {"yml"})}


@router.post("/files", status_code=201)
async def upload_codeagent_file(
    request: Request,
    current_user: AuthenticatedUser = Depends(get_internal_user),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    max_body = MAX_FILE + 64 * 1024
    size = 0

    async def bounded_body():
        nonlocal size
        async for chunk in request.stream():
            size += len(chunk)
            if size > max_body:
                raise MultiPartException("attachment_too_large")
            yield chunk

    if request.headers.get("content-type", "").split(";", 1)[0].lower().strip() != "multipart/form-data":
        raise ApiError(415, ErrorCode.VALIDATION_ERROR, "请使用 multipart 上传文件。")
    # Parser closes partial spools when the bounded stream raises MultiPartException.
    spool = AttachmentMultipartParser(request.headers, bounded_body(), max_files=1, max_fields=0)
    settings = get_runtime().settings
    tenant, user = current_user["tenant_id"], current_user["username"]
    reservation = None
    form = None
    try:
        reservation = await anyio.to_thread.run_sync(reserve_upload, db, settings, tenant, user)
        with anyio.fail_after(UPLOAD_SECONDS):
            form = await spool.parse()
        if not spool.ended:
            raise ApiError(422, ErrorCode.VALIDATION_ERROR, "附件上传未完成。")
        file = form.get("file")
        if not isinstance(file, UploadFile):
            raise ApiError(422, ErrorCode.VALIDATION_ERROR, "请在 file 字段提交一个附件。")
        row = await anyio.to_thread.run_sync(store_attachment, db, settings, file.file, file.filename or "",
            tenant, user, reservation)
        reservation = None
        return public_attachment(row)
    except MultiPartException as exc:
        if exc.message == "attachment_too_large":
            raise ApiError(413, ErrorCode.ATTACHMENT_TOO_LARGE, "单个附件不能超过 20 MiB。") from exc
        raise ApiError(422, ErrorCode.VALIDATION_ERROR, "请在 file 字段提交一个附件。") from exc
    except MultipartParseError as exc:
        raise ApiError(422, ErrorCode.VALIDATION_ERROR, "附件上传格式无效。") from exc
    except TimeoutError as exc:
        raise ApiError(408, ErrorCode.ATTACHMENT_EXPIRED, "文件上传已超时。") from exc
    except AttachmentError as exc:
        raise ApiError(exc.status, exc.code, str(exc)) from exc
    finally:
        with anyio.CancelScope(shield=True):
            if form is not None:
                await form.close()
            for temporary in spool._files_to_close_on_error:
                temporary.close()
            if reservation is not None:
                await anyio.to_thread.run_sync(discard_upload, db, settings, reservation)


# 列出当前角色可以使用的 Agent 配置及其有效工具权限。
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
    default_agent = str(config.get("default_agent") or "general")
    if role_agents and default_agent not in {str(agent.get("name")) for agent in role_agents}:
        default_agent = str(role_agents[0].get("name"))
    profiles = {
        "requested_by": current_user["username"],
        "role": get_role_summary(policy, role),
        "schema": config.get("schema"),
        "default_agent": default_agent,
    }
    if role == DEMO_ROLE:
        return {
            **profiles,
            "agents": [_serialize_agent_for_role(role, agent) for agent in role_agents],
        }
    return {
        **profiles,
        "instructions": config.get("instructions", []),
        "mcp": config.get("mcp", {}),
        "agents": [_serialize_agent_for_role(role, agent, include_role_access=True) for agent in role_agents],
    }


# 为已认证用户按关键词查询本地源码上下文。
@router.post("/retrieval/code")
def search_code_context(
    payload: RetrievalSearchRequest,
    current_user: AuthenticatedUser = Depends(get_internal_user),
) -> dict[str, object]:
    return {
        "requested_by": current_user["username"],
        "query": payload.query,
        "retrieval_strategy": RETRIEVAL_STRATEGY,
        "hits": search_code(payload.query, payload.top_k),
    }


# 为已认证用户查询项目文档中的相关片段。
@router.post("/retrieval/docs")
def search_doc_context(
    payload: RetrievalSearchRequest,
    current_user: AuthenticatedUser = Depends(get_internal_user),
) -> dict[str, object]:
    return {
        "requested_by": current_user["username"],
        "query": payload.query,
        "retrieval_strategy": RETRIEVAL_STRATEGY,
        "hits": search_docs(payload.query, payload.top_k),
    }


# 为已认证用户查询本地 API 文档中的接口说明。
@router.post("/retrieval/api-docs")
def search_api_doc_context(
    payload: RetrievalSearchRequest,
    current_user: AuthenticatedUser = Depends(get_internal_user),
) -> dict[str, object]:
    return {
        "requested_by": current_user["username"],
        "query": payload.query,
        "retrieval_strategy": RETRIEVAL_STRATEGY,
        "hits": search_api_docs(payload.query, payload.top_k),
    }


# 根据请求意图选择检索范围，并组合本地上下文；此接口不直接调用外部 RAG。
@router.post("/retrieval/context")
def retrieve_codeagent_context(
    payload: RetrievalSearchRequest,
    current_user: AuthenticatedUser = Depends(get_internal_user),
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


# 在通过权限检查后清除检索缓存及相关代码索引。
@router.post("/retrieval/cache/clear")
def clear_codeagent_retrieval_cache(current_user: AuthenticatedUser = Depends(get_current_user)) -> dict[str, object]:
    _require_tool_not_denied(current_user, "retrieval_cache_clear")
    clear_retrieval_cache()
    clear_code_index_cache()
    return {"requested_by": current_user["username"], "status": "cleared"}


# 返回代码索引汇总，供调用方了解项目结构。
@router.get("/code-index/summary")
def get_code_structure_summary(current_user: AuthenticatedUser = Depends(get_internal_user)) -> dict[str, object]:
    return {"requested_by": current_user["username"], "summary": get_code_index_summary()}


# 读取静态代码索引中的 API 路由清单。
@router.get("/code-index/api-routes")
def get_code_api_routes(current_user: AuthenticatedUser = Depends(get_internal_user)) -> dict[str, object]:
    return {"requested_by": current_user["username"], "api_routes": list_api_routes()}


# 按名称或关键词查找代码索引中的函数、类等符号。
@router.post("/code-index/symbols/search")
def search_code_symbols(
    payload: CodeSymbolSearchRequest,
    current_user: AuthenticatedUser = Depends(get_internal_user),
) -> dict[str, object]:
    return {"requested_by": current_user["username"], "query": payload.query, "symbols": search_symbols(payload.query, payload.top_k)}


# 围绕匹配符号查询调用关系，并限制相关节点数量。
@router.post("/code-index/call-graph")
def get_code_call_graph(
    payload: CodeCallGraphRequest,
    current_user: AuthenticatedUser = Depends(get_internal_user),
) -> dict[str, object]:
    return {
        "requested_by": current_user["username"],
        "query": payload.query,
        "graph": build_call_graph(payload.query, payload.top_k, payload.max_related),
    }


# 校验权限、查询错误码说明，并记录工具实际执行结果的审计。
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


# 校验日志查询权限，执行有数量限制的查询并保存审计摘要。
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


# 校验工单查询权限，返回匹配工单并记录审计。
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


# 执行受权限约束的 API 参考查询，并保存输入输出审计摘要。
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


# 返回当前用户的任务状态计数，以及任务流、重试和死信队列积压。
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


# 按用户和租户隔离条件查询任务列表，并可按状态筛选。
@router.get("/tasks")
def list_codeagent_tasks_for_user(
    status_filter: Annotated[str | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    latest_per_session: bool = False,
) -> dict[str, object]:
    tasks = list_owned_codeagent_tasks(
        db,
        current_user["username"],
        tenant_id=current_user["tenant_id"],
        status_filter=status_filter,
        limit=limit,
        latest_per_session=latest_per_session,
    )
    serialized = [_serialize_task(task) for task in tasks]
    if latest_per_session and tasks:
        titles = dict(db.query(ChatSession.id, ChatSession.title).filter(
            ChatSession.id.in_([task.session_id for task in tasks]),
            ChatSession.owner_username == current_user["username"],
            ChatSession.tenant_id == current_user["tenant_id"],
            ChatSession.is_deleted.is_(False),
        ).all())
        for item in serialized:
            item["session_title"] = titles.get(item["session_id"])
    return {
        "requested_by": current_user["username"],
        "total": len(tasks),
        "tasks": serialized,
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
    _require_web_search_access(payload, current_user, payload.agent)
    # 加载用户选定的 Agent 配置，并检查当前角色的访问权限。
    agent = _get_agent_profile(payload.agent)
    skill_snapshot = _resolve_skill_snapshot(payload, agent_name=agent.name, file_id=payload.file_id)
    from app.services.codeagent_repository_binding import admit_repository_request
    admission = admit_repository_request(db, current_user, payload,
        enabled=get_runtime().settings.codeagent_repository_reading_enabled,
        session_id=payload.session_id, attached=bool(payload.file_id))
    if admission.replay is not None:
        return {"message": "Repository operation already processed.",
                "task": _serialize_task_with_attachment(db, admission.replay)}
    # 获取当前用户和租户可见的会话，未指定会话时创建新会话。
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
        entity = _extract_entities(payload.query)  # 提炼实体
        temp_title=_title_from_entities(entity,payload.query)
        title = f"CodeAgent: {temp_title}" if temp_title else f"CodeAgent: {payload.query[:40]}"
        session = create_session(
            db,
            current_user["username"],
            # f"CodeAgent: {payload.query[:40]}",
            title,
            tenant_id=current_user["tenant_id"],
            commit=False,
        )
    attachment, model_route = _attachment_binding(db, payload, current_user, session.id, payload.file_id)
    if attachment and not payload.query.strip() and not payload.session_id:
        session.title = attachment.filename[:200]
    # 识别请求意图，将分类结果保存到任务上下文供后续执行使用。
    intent = classify_codeagent_intent(payload.query)
    # 持久化任务记录，后续投递通过与任务关联的 Outbox 保存恢复依据。
    task = persist_codeagent_task(
        db,
        session.id,
        current_user["username"],
        payload.query,
        agent_name=agent.name,
        tenant_id=current_user["tenant_id"],
        permission_tags=current_user["permission_tags"],
        runtime_version=CURRENT_RUNTIME_VERSION,
        web_search=payload.web_search,
        skill_snapshot=skill_snapshot,
        repository_reading=bool(admission.repository_url),
        immediate_answer=admission.final_answer,
        saved_notice=admission.saved_notice,
        commit=False,
    )
    admission.attach(db, task)
    # 保存用户消息，使会话历史能够关联本次任务。
    if attachment:
        db.add(CodeAgentAttachmentTask(task_id=task.id, file_id=attachment.id, sha256=attachment.sha256,
                                      model_route=model_route))
    else:
        create_message(db, session.id, "user", f"CodeAgent request: {payload.query}", current_user["username"], commit=False)
    db.commit()
    # 提交后的投递由 Outbox 负责重试，避免丢失任务或审批恢复消息。
    flush_task_dispatch_outbox(db, publisher=enqueue_codeagent_task, task_id=task.id, limit=1)

    return {#返回任务创建成功的，前端拿到后调对应的接口查看最终结果
        "message": "CodeAgent task queued.",
        "task": _serialize_task_with_attachment(db, task),
        "agent": _serialize_agent_for_role(current_user["role"], serialize_agent_profile(agent)),
        "intent": intent_to_dict(intent),
        "context": payload.context,
    }


# 从有权访问的父任务创建子任务，继承安全边界和沙盒绑定后投递。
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
    _require_web_search_access(payload, current_user, agent_name)
    agent = _get_agent_profile(agent_name)
    parent_attachment = db.get(CodeAgentAttachmentTask, parent.id)
    file_id = payload.file_id
    if "file_id" not in payload.model_fields_set and parent_attachment:
        file_id = parent_attachment.file_id
    skill_snapshot = _resolve_skill_snapshot(
        payload, agent_name=agent.name, file_id=file_id, parent_snapshot=parent.skill_snapshot,
    )
    attachment, model_route = _attachment_binding(db, payload, current_user, parent.session_id, file_id)
    from app.services.codeagent_repository_binding import admit_repository_request
    admission = admit_repository_request(db, current_user, payload,
        enabled=get_runtime().settings.codeagent_repository_reading_enabled,
        session_id=parent.session_id, parent=parent, attached=bool(file_id))
    if admission.replay is not None:
        return {"message": "Repository operation already processed.",
                "task": _serialize_task_with_attachment(db, admission.replay)}
    intent = classify_codeagent_intent(payload.query)
    # 先保存任务事实，队列消息只负责调度，不能替代数据库中的任务状态。
    child = persist_codeagent_task(
        db,
        parent.session_id,
        parent.requested_by,
        payload.query,
        agent_name=agent.name,
        tenant_id=parent.tenant_id,
        permission_tags=list(parent.permission_tags or []),
        runtime_version=CURRENT_RUNTIME_VERSION,
        parent_task_id=parent.id,
        sandbox_binding_id=parent.sandbox_binding_id,
        web_search=payload.web_search,
        skill_snapshot=skill_snapshot,
        repository_reading=bool(admission.repository_url),
        immediate_answer=admission.final_answer,
        saved_notice=admission.saved_notice,
        commit=False,
    )
    admission.attach(db, child)
    if attachment:
        db.add(CodeAgentAttachmentTask(task_id=child.id, file_id=attachment.id, sha256=attachment.sha256,
                                      model_route=model_route))
    else:
        create_message(db, parent.session_id, "user", f"CodeAgent fork request: {payload.query}",
                       parent.requested_by, commit=False)
    db.commit()
    # 提交后的投递由 Outbox 负责重试，避免丢失任务或审批恢复消息。
    flush_task_dispatch_outbox(db, publisher=enqueue_codeagent_task, task_id=child.id, limit=1)

    return {
        "message": "CodeAgent child task queued.",
        "task": _serialize_task_with_attachment(db, child),
        "previous_turns": _previous_turns(db, child, current_user),
        "agent": _serialize_agent_for_role(current_user["role"], serialize_agent_profile(agent)),
        "intent": intent_to_dict(intent),
        "context": payload.context,
    }


# 验证持久化审批凭证，并原子更新工具审批、任务状态和恢复投递意图。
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
        # 校验 token、任务、工具调用和有效期，审批不能转用于其他调用。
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
        # 通过账本状态转换消费审批决定，阻止重复确认改变既定结果。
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
            # 上述任务状态变更属于同一事务；回滚后不能只重试工具批准，
            # 否则工具已获批准而任务状态没有同步恢复。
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
    reason = f"human_confirmation_{'approved' if payload.decision == 'approve' else 'rejected'}"
    # 将待投递意图与任务状态放入同一事务，保留 Redis 暂时不可用时的恢复依据。
    stage_task_dispatch(db, task, reason)
    db.commit()
    db.refresh(task)
    db.refresh(tool_call)
    # 提交后的投递由 Outbox 负责重试，避免丢失任务或审批恢复消息。
    flush_task_dispatch_outbox(db, publisher=enqueue_codeagent_task, task_id=task.id, limit=1)
    return {
        "task_id": task.id,
        "tool_call_id": tool_call.tool_call_id,
        "status": tool_call.status,
        "task_status": task.status,
    }


# 为当前用户可见的任务记录取消意图，由执行安全点完成取消。
@router.post("/tasks/{task_id}/cancel")
def cancel_codeagent_task_request(
    task_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, object]:
    task = get_owned_task(db, task_id, current_user["username"], tenant_id=current_user["tenant_id"])
    if task is None:
        raise ApiError(status.HTTP_404_NOT_FOUND, ErrorCode.TASK_NOT_FOUND, "Task not found.")
    # 先记录取消意图；正在进行的外部副作用不能靠请求取消直接撤销。
    task = request_codeagent_task_cancel(db, task)
    return {"task": _serialize_task_with_attachment(db, task)}


# 按用户和租户归属返回单个任务，避免暴露其他账号的数据。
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
    return {
        "task": _serialize_task_with_attachment(db, task),
        "intent": intent_to_dict(classify_codeagent_intent(task.topic)),
        "previous_turns": _previous_turns(db, task, current_user),
    }


@router.post("/tasks/{task_id}/summary")
def summarize_codeagent_task(
    task_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    """Summarize the selected branch without adding a task, message or event."""
    task = get_owned_task(db, task_id, current_user["username"], tenant_id=current_user["tenant_id"])
    if not task or not get_owned_session(db, task.session_id, current_user["username"], tenant_id=task.tenant_id):
        raise ApiError(status.HTTP_404_NOT_FOUND, ErrorCode.TASK_NOT_FOUND, "Task not found.")
    if set(task.permission_tags or []) != set(current_user["permission_tags"]):
        raise _forbidden("当前权限与任务不一致。")
    if task.status != "completed" or not (task.final_report or "").strip():
        raise ApiError(status.HTTP_409_CONFLICT, ErrorCode.TASK_STATE_CONFLICT, "任务尚无可总结的报告。")

    branch = [*list_codeagent_task_ancestors(db, task), task]
    for agent in {turn.agent_name for turn in branch}:
        _require_agent_access(current_user, agent)
    for turn in branch:
        if turn.repository_reading and (
            not get_runtime().settings.codeagent_repository_reading_enabled
            or not get_task_repository_binding(
                db, task_id=turn.id, tenant_id=task.tenant_id, username=current_user["username"],
            )
        ):
            raise _forbidden("仓库读取授权已失效。")
    # Attachment authorization is scoped to the original live execution.
    if db.query(CodeAgentAttachmentTask).filter(
        CodeAgentAttachmentTask.task_id.in_([turn.id for turn in branch])
    ).first():
        raise _forbidden("含附件的对话不支持再次发送给模型。")
    transcript = build_summary_input([_public_turn(turn) for turn in branch])
    checkpoint = get_latest_task_checkpoint(db, task.id)
    policy = checkpoint.state.get("loop_policy", {}) if checkpoint else {}
    db.rollback()  # Release the read transaction before provider I/O and independent accounting.
    try:
        markdown = generate_summary(
            get_model_gateway(), transcript, task_id=task_id, tenant_id=current_user["tenant_id"],
            permission_tags=current_user["permission_tags"], policy=policy,
        )
    except (ModelGatewayError, ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
        raise ApiError(status.HTTP_503_SERVICE_UNAVAILABLE, ErrorCode.DEPENDENCY_UNAVAILABLE,
                       "AI 总结暂时不可用，请重试或下载原始报告。") from exc
    return {"task_id": task_id, "markdown": markdown}


# 从指定序号之后分页读取当前用户有权查看的任务事件。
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


# 完成 WebSocket 认证和任务归属检查后，回放并跟随已持久化事件。
@router.websocket("/tasks/{task_id}/events/ws")
async def websocket_codeagent_task_events_for_task(
    websocket: WebSocket,
    task_id: str,
    after_sequence: int = Query(default=0, ge=0),
) -> None:
    runtime = websocket.app.state.runtime
    await websocket.accept()
    with bind_runtime(runtime):
        try:
            try:
                message = await asyncio.wait_for(
                    websocket.receive_json(),
                    timeout=runtime.settings.websocket_auth_timeout_seconds,
                )
            except (TimeoutError, ValueError, json.JSONDecodeError):
                await _close_websocket_with_error(
                    websocket,
                    code=ErrorCode.AUTH_UNAUTHORIZED,
                    message="WebSocket authentication is required.",
                    close_code=4401,
                )
                return
            if not isinstance(message, dict) or message.get("type") != "authenticate":
                await _close_websocket_with_error(
                    websocket,
                    code=ErrorCode.AUTH_UNAUTHORIZED,
                    message="WebSocket authentication is required.",
                    close_code=4401,
                )
                return
            token = message.get("token")
            if not isinstance(token, str) or not token:
                await _close_websocket_with_error(
                    websocket,
                    code=ErrorCode.AUTH_UNAUTHORIZED,
                    message="WebSocket authentication is required.",
                    close_code=4401,
                )
                return

            try:
                owner_username, tenant_id, authorized_task_id = await anyio.to_thread.run_sync(
                    _authorize_websocket_task,
                    runtime.session_factory,
                    token,
                    task_id,
                )
            except ApiError:
                await _close_websocket_with_error(
                    websocket,
                    code=ErrorCode.AUTH_UNAUTHORIZED,
                    message="Could not validate credentials.",
                    close_code=4401,
                )
                return
            if not authorized_task_id:
                await _close_websocket_with_error(
                    websocket,
                    code=ErrorCode.TASK_NOT_FOUND,
                    message="Task not found.",
                    close_code=4404,
                )
                return

            await websocket.send_json(
                {
                    "type": "ready",
                    "task_id": authorized_task_id,
                    "after_sequence": after_sequence,
                }
            )
            await stream_task_events_over_websocket(
                websocket=websocket,
                task_id=authorized_task_id,
                owner_username=owner_username,
                tenant_id=tenant_id,
                after_sequence=after_sequence,
                session_factory=runtime.session_factory,
            )
        except WebSocketDisconnect:
            return
        except Exception as exc:
            await _close_websocket_after_internal_error(
                websocket,
                exception=exc,
                task_id=task_id,
                operation="websocket_handshake",
            )


# 检查只读 SQL 的策略、参数和权限，并记录校验结果。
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


# 执行通过治理检查的只读 SQL，返回受限结果并保存审计。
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
def _title_from_entities(entities: dict[str, str], fallback_query: str) -> str:
    # 按信息量优先级取第一个；status_code 放最后，因为它单独当标题没意义
    for key in ("api_path", "table", "trace_id", "status_code"):
        value = entities.get(key)
        if value:
            return value[:40]
    return fallback_query[:40]
