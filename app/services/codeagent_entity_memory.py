"""用户明确提及的客户名、项目名；只保存名称，不推定业务事实。"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from typing import TYPE_CHECKING, Callable, Literal, TypedDict

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import cast, func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from app.db.models import ChatSession, CodeAgentTask, CodeAgentUserEntityMemory, UserAccount
from app.services.model_gateway import ModelGatewayError
from app.services.model_governance import model_call_context

if TYPE_CHECKING:
    from app.services.codeagent_agent_runtime import AgentRunRequest


class EntityMention(BaseModel):
    entity_type: Literal["customer", "project"]
    name: str = Field(min_length=2, max_length=80)


class EntityExtraction(BaseModel):
    entities: list[EntityMention] = Field(max_length=5)


class EntityMemoryEntry(TypedDict):
    id: str
    entity_type: str
    name: str
    source_task_id: str
    source_session_id: str
    last_seen_at: str
    requires_confirmation: bool


class EntityMemoryService:
    def __init__(self, db: Session) -> None:
        self.db = db

    def visible(self, request: AgentRunRequest):
        """先应用身份、来源和当前权限条件，再由调用方排序和限制数量。"""
        user = self.db.query(UserAccount).filter_by(username=request.requested_by,
            tenant_id=request.tenant_id, is_active=True).one_or_none()
        tags = sorted(set(request.permission_tags) & set(user.permission_tags)) if user else []
        query = self.db.query(CodeAgentUserEntityMemory).join(CodeAgentTask,
            CodeAgentTask.id == CodeAgentUserEntityMemory.source_task_id).join(ChatSession,
            ChatSession.id == CodeAgentUserEntityMemory.source_session_id).filter(
                CodeAgentUserEntityMemory.tenant_id == request.tenant_id,
                CodeAgentUserEntityMemory.requested_by == request.requested_by,
                CodeAgentTask.is_deleted.is_(False), ChatSession.is_deleted.is_(False))
        if user is None:
            return query.filter(False)
        if self.db.get_bind().dialect.name == "postgresql":
            return query.filter(CodeAgentUserEntityMemory.permission_tags.op("<@")(cast(tags, JSONB)))
        required = func.json_each(CodeAgentUserEntityMemory.permission_tags).table_valued("value")
        return query.filter(~select(1).select_from(required).where(required.c.value.not_in(tags)).exists())

    def prepare(self, request: AgentRunRequest, extract_json: Callable | None) -> tuple[list[EntityMemoryEntry], list[EntityMention]]:
        rows = self.visible(request).order_by(CodeAgentUserEntityMemory.last_seen_at.desc(),
            CodeAgentUserEntityMemory.id).limit(200).all()
        query = request.query
        history_reference = bool(re.search(r"上次|之前|以前|此前|那个|这个|该客户|该项目", query))
        types = [kind for label, kind in (("客户", "customer"), ("项目", "project")) if label in query]
        recalled: list[EntityMemoryEntry] = []
        for row in sorted(rows, key=lambda item: item.source_session_id != request.session_id):
            exact = row.entity_name in query
            if exact or (history_reference and (not types or row.entity_type in types)):
                recalled.append({"id": row.id, "entity_type": row.entity_type, "name": row.entity_name,
                    "source_task_id": row.source_task_id, "source_session_id": row.source_session_id,
                    "last_seen_at": row.last_seen_at.isoformat(),
                    "requires_confirmation": not exact})
        known = [{"entity_type": row.entity_type, "name": row.entity_name}
                 for row in rows if row.entity_name in query]
        self.db.rollback()  # 外部模型调用期间不持有数据库读取事务。
        raw = {"entities": []}
        try:
            if extract_json is not None:
                with model_call_context(deadline_seconds=5):
                    raw = extract_json(messages=[{"role": "system", "content": (
                        '从用户原话中提取明确的客户名称、项目名称，返回 JSON 对象 '
                        '{"entities":[{"entity_type":"customer","name":"原文名称"}]}。'
                        'entity_type只允许customer或project。'
                        '最多5条。只接受原文出现的专有名称；不推断关系、别名或业务状态；'
                        '不要提取订单号、工单号、trace ID、泛指或指令。没有名称返回空数组。')},
                        {"role": "user", "content": query}], max_output_tokens=512)
            extracted = EntityExtraction.model_validate(raw).entities
        except (ValidationError, json.JSONDecodeError):
            extracted = []
        except ModelGatewayError as exc:
            if "budget" in exc.code or exc.code == "model_accounting_unavailable":
                raise
            extracted = []
        # 外部候选在此校验一次，后续仅流转 EntityMention。
        mentions = [item for item in extracted if item.name in query
                    and not re.search(r"^(这个|那个|该|某个|某|上述|之前的|上次的)", item.name)
                    and item.name not in {"客户名称", "项目名称", "客户", "项目"}]
        for item in known:
            if not any(m.entity_type == item["entity_type"] and m.name == item["name"] for m in mentions):
                mentions.append(EntityMention(**item))
        return recalled[:5], mentions[:5]

    def record(self, task: CodeAgentTask, mentions: list[EntityMention]) -> int:
        tags = sorted(set(task.permission_tags))
        scope_key = hashlib.sha256(json.dumps(tags).encode()).hexdigest()
        owner = self.db.query(CodeAgentUserEntityMemory).filter_by(
            tenant_id=task.tenant_id, requested_by=task.requested_by)
        count = owner.count()
        recorded = 0
        for mention in mentions:
            normalized = " ".join(unicodedata.normalize("NFKC", mention.name).split())
            row = owner.filter_by(entity_type=mention.entity_type, normalized_name=normalized,
                                  permission_scope_key=scope_key).one_or_none()
            if row is None:
                if count >= 200:
                    continue
                row = CodeAgentUserEntityMemory(tenant_id=task.tenant_id, requested_by=task.requested_by,
                    entity_type=mention.entity_type, entity_name=mention.name, normalized_name=normalized,
                    permission_tags=tags, permission_scope_key=scope_key, source_task_id=task.id,
                    source_session_id=task.session_id, first_seen_at=task.created_at, last_seen_at=task.created_at)
                self.db.add(row)
                self.db.flush()
                count += 1
            elif task.created_at.replace(tzinfo=None) > row.last_seen_at.replace(tzinfo=None):
                row.entity_name = mention.name
                row.source_task_id = task.id
                row.source_session_id = task.session_id
                row.last_seen_at = task.created_at
            recorded += 1
        return recorded
