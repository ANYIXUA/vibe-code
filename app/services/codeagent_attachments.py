from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy import and_, case, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.db.models import CodeAgentAttachment, CodeAgentAttachmentCapacity, CodeAgentAttachmentTask, CodeAgentTask
from app.db.model_call import ModelCall
from app.services.codeagent_attachment_parser import MAX_FILE, MAX_ZIP, ParseError, detect_type
from app.services.codeagent_execution_store import begin_write, task_lease_expired
from app.services.model_errors import ModelGatewayError


logger = logging.getLogger(__name__)
# One immutable original, at most one published ZIP and the running staging area.
FILE_RESERVATION = MAX_FILE + MAX_ZIP * 2 + 48 * 1024**2
UPLOAD_SECONDS = 120
CONSENT_VERSION = 1


class AttachmentError(ValueError):
    def __init__(self, code: str, message: str, status: int = 409):
        super().__init__(message)
        self.code, self.status = code, status


def utc(value: datetime) -> datetime:
    return value.replace(tzinfo=value.tzinfo or timezone.utc)


def attachment_root(settings) -> Path:
    root = Path(settings.codeagent_attachment_root).resolve()
    workspace = Path(settings.codeagent_workspace_root).resolve()
    if root == workspace or (root.is_relative_to(workspace) and root.name != ".codeagent-attachments"):
        raise AttachmentError("attachment_capacity_exceeded", "附件存储目录配置无效。", 503)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


def attachment_directory(settings, file_id: str) -> Path:
    return attachment_root(settings) / str(uuid.UUID(file_id))


def public_attachment(row: CodeAgentAttachment) -> dict:
    return {"file_id": row.id, "filename": row.filename, "detected_type": row.detected_type,
            "size_bytes": row.size_bytes, "expires_at": utc(row.expires_at).isoformat()}


def configured_attachment_model(settings) -> dict | None:
    path = settings.model_chat_path
    endpoint = path if path.startswith(("http://", "https://")) else (
        f"{settings.active_model_base_url.rstrip('/')}/{path.lstrip('/')}"
    )
    try:
        url = urlsplit(endpoint)
        host = url.netloc
        if url.port == 0:
            return None
    except ValueError:
        return None
    if (not settings.model_has_api_key or url.scheme not in {"http", "https"}
            or not url.hostname or url.username or url.password or url.query or url.fragment
            or (url.scheme == "http" and url.hostname not in {"127.0.0.1", "localhost", "::1"})):
        return None
    identity = {"provider": settings.model_provider_name, "model": settings.active_model_chat_model,
                "endpoint": endpoint}
    version = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    return {**identity, "model_config_version": version, "host": host}


def attachment_model_status(settings) -> dict | None:
    model = configured_attachment_model(settings)
    return {key: model[key] for key in ("provider", "model", "host", "model_config_version")} if model else None


def make_consent(settings, version: str | None) -> dict | None:
    if version is None:
        return None
    model = configured_attachment_model(settings)
    if model is None or model["model_config_version"] != version:
        raise AttachmentError("attachment_model_config_changed", "模型配置已更新，请重新选择本轮授权。")
    return {**model, "consent_version": CONSENT_VERSION, "authorized_at": datetime.now(timezone.utc).isoformat()}


def authorize_attachment_request(db, settings, context, endpoint, model, interface):
    task = db.query(CodeAgentTask).filter_by(id=context.task_id, tenant_id=context.tenant_id).with_for_update().one_or_none()
    if (task is None or task.is_deleted or task.status != "running" or task.cancel_requested_at
            or not context.execution_claim_id or task.execution_claim_id != context.execution_claim_id
            or task_lease_expired(task)):
        raise ModelGatewayError("Attachment execution claim is unavailable.", code="attachment_execution_lost")
    binding = db.get(CodeAgentAttachmentTask, task.id)
    if not binding or not binding.consent or not binding.deadline_at or not context.attachment_refs:
        raise ModelGatewayError("This attachment task lacks model authorization.", code="attachment_model_consent_required")
    file = db.query(CodeAgentAttachment).filter_by(id=binding.file_id, sha256=binding.sha256,
        tenant_id=task.tenant_id, owner_username=task.requested_by, session_id=task.session_id, status="ready").one_or_none()
    if file is None or utc(binding.deadline_at) <= datetime.now(timezone.utc):
        raise ModelGatewayError("Attachment execution deadline exceeded.", code="model_deadline_exceeded")
    current = configured_attachment_model(settings)
    if (not current or endpoint != current["endpoint"] or model != current["model"] or interface != "chat"
            or any(current[key] != binding.consent.get(key) for key in ("model_config_version", "endpoint", "model", "provider"))):
        raise ModelGatewayError("Attachment model configuration changed.", code="attachment_model_config_changed")
    if not set(context.attachment_refs).issubset((binding.state or {}).get("refs", [])):
        raise ModelGatewayError("Attachment evidence is outside this task.", code="invalid_attachment_ref")
    calls = db.scalar(select(func.count()).select_from(ModelCall).where(ModelCall.task_id == task.id))
    if calls >= 4:
        raise ModelGatewayError("Attachment model request limit reached.", code="attachment_model_call_limit")


def _capacity_lock(db) -> None:
    begin_write(db)
    table = CodeAgentAttachmentCapacity.__table__
    insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
    db.execute(insert(table).values(id=1).on_conflict_do_nothing(index_elements=["id"]))
    db.execute(select(table.c.id).where(table.c.id == 1).with_for_update()).scalar_one()


def reserve_upload(db, settings, tenant_id: str, owner: str) -> str:
    root = attachment_root(settings)
    _capacity_lock(db)
    count, owned = db.execute(select(
        func.count(), func.sum(case((and_(CodeAgentAttachment.tenant_id == tenant_id,
            CodeAgentAttachment.owner_username == owner), 1), else_=0)),
    ).select_from(CodeAgentAttachment)).one()
    # A conservative reservation also covers parsing while the file is retained.
    if (count >= settings.codeagent_attachment_max_total
            or (owned or 0) >= settings.codeagent_attachment_max_per_owner
            or shutil.disk_usage(root).free < (count + 2) * FILE_RESERVATION):
        db.rollback()
        raise AttachmentError("attachment_capacity_exceeded", "附件空间不足，请稍后重试。", 429)
    row = CodeAgentAttachment(id=str(uuid.uuid4()), tenant_id=tenant_id, owner_username=owner,
                              expires_at=datetime.now(timezone.utc) + timedelta(seconds=UPLOAD_SECONDS + 60))
    db.add(row)
    db.commit()
    return row.id


def discard_upload(db, settings, file_id: str) -> None:
    db.rollback()
    begin_write(db)
    row = db.query(CodeAgentAttachment).filter_by(id=file_id, status="uploading").with_for_update().one_or_none()
    if row is None:
        db.rollback()
        return
    try:
        directory = attachment_directory(settings, file_id)
        if directory.is_dir():
            shutil.rmtree(directory)
    except OSError:
        db.rollback()
        logger.warning("Attachment cleanup will retry", extra={"file_id": file_id})
    else:
        db.delete(row)
        db.commit()


def store_attachment(db, settings, source, filename: str, tenant_id: str, owner: str, reservation: str | None = None):
    root = attachment_root(settings)
    file_id = reservation or reserve_upload(db, settings, tenant_id, owner)
    directory = root / file_id
    temporary = directory / "uploading"
    filename = "".join(c for c in filename.replace("\\", "/").split("/")[-1] if c.isprintable())[:255] or "attachment"
    try:
        directory.mkdir(mode=0o700)
        size = 0
        digest = hashlib.sha256()
        with temporary.open("xb") as destination:
            head = source.read(8192)
            try:
                detected_type = detect_type(filename, head)
            except (ParseError, UnicodeError) as exc:
                raise AttachmentError("unsupported_file_type", "不支持该附件格式。", 415) from exc
            chunk = head
            while chunk:
                size += len(chunk)
                if size > MAX_FILE:
                    raise AttachmentError("attachment_too_large", "单个附件不能超过 20 MiB。", 413)
                digest.update(chunk)
                destination.write(chunk)
                chunk = source.read(64 * 1024)
            destination.flush()
            os.fsync(destination.fileno())
        begin_write(db)
        row = db.query(CodeAgentAttachment).filter_by(id=file_id, status="uploading", tenant_id=tenant_id,
            owner_username=owner).with_for_update().one_or_none()
        if row is None or utc(row.expires_at) <= datetime.now(timezone.utc):
            raise AttachmentError("attachment_expired", "文件上传已超时。", 410)
        os.replace(temporary, directory / "original")
        row.filename = filename
        row.detected_type = detected_type
        row.size_bytes = size
        row.sha256 = digest.hexdigest()
        row.status = "ready"
        row.expires_at = datetime.now(timezone.utc) + timedelta(seconds=settings.codeagent_attachment_ttl_seconds)
        db.commit()
        return row
    except Exception:
        discard_upload(db, settings, file_id)
        raise


def bind_attachment(db, file_id: str, tenant_id: str, owner: str, session_id: str) -> CodeAgentAttachment:
    begin_write(db)
    row = db.query(CodeAgentAttachment).filter_by(
        id=file_id, tenant_id=tenant_id, owner_username=owner,
    ).populate_existing().with_for_update().one_or_none()
    if row is None or row.status != "ready" or row.session_id not in {None, session_id}:
        if row is None and db.query(CodeAgentAttachmentTask).join(CodeAgentTask,
                CodeAgentTask.id == CodeAgentAttachmentTask.task_id).filter(
                    CodeAgentAttachmentTask.file_id == file_id, CodeAgentTask.tenant_id == tenant_id,
                    CodeAgentTask.requested_by == owner, CodeAgentTask.session_id == session_id).first():
            raise AttachmentError("attachment_expired", "附件已过期，请重新上传。", 410)
        logger.info("Attachment binding denied", extra={"file_id": file_id, "tenant_id": tenant_id})
        raise AttachmentError("attachment_not_found", "Attachment not found.", 404)
    if utc(row.expires_at) <= datetime.now(timezone.utc):
        raise AttachmentError("attachment_expired", "附件已过期，请重新上传。", 410)
    row.session_id = session_id
    return row


def reclaim_expired_attachments(db, settings, *, limit=16):
    now = datetime.now(timezone.utc)
    ids = db.scalars(select(CodeAgentAttachment.id).where(CodeAgentAttachment.expires_at <= now)
                     .order_by(CodeAgentAttachment.expires_at).limit(limit)).all()
    db.rollback()
    for file_id in ids:
        begin_write(db)
        row = db.query(CodeAgentAttachment).filter_by(id=file_id).with_for_update().one_or_none()
        if row is None or utc(row.expires_at) > now:
            db.rollback()
            continue
        protected = db.query(CodeAgentAttachmentTask).join(CodeAgentTask,
            CodeAgentTask.id == CodeAgentAttachmentTask.task_id).filter(
                CodeAgentAttachmentTask.file_id == file_id, CodeAgentAttachmentTask.deadline_at > now,
                CodeAgentTask.status == "running", CodeAgentTask.lease_expires_at > now,
            ).first()
        if protected:
            db.rollback()
            continue
        row.status = "deleting"
        db.commit()
        try:
            directory = attachment_directory(settings, file_id)
            if directory.is_dir():
                shutil.rmtree(directory)
        except OSError:
            logger.warning("Attachment cleanup will retry", extra={"file_id": file_id})
            continue
        db.query(CodeAgentAttachment).filter_by(id=file_id, status="deleting").delete()
        db.commit()
