from __future__ import annotations

import base64
import hashlib
import hmac
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.db.models import CodeAgentToolCall


class InvalidConfirmationToken(ValueError):
    pass


@dataclass(frozen=True)
class ConfirmationClaims:
    tenant_id: str
    task_id: str
    tool_call_id: str
    requested_by: str
    arguments_hash: str
    expires_at: datetime


# 生成适合令牌传输且省略填充符的 URL 安全 Base64 文本。
def _b64encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


# 恢复省略的填充符并解码令牌，统一转换无效编码异常。
def _b64decode(value: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except Exception as exc:
        raise InvalidConfirmationToken("Confirmation token is not valid base64.") from exc


# 统一确认令牌的时间基准，兼容数据库返回的无时区时间。
def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


# 将调用归属、参数哈希和有效期绑定到 HMAC 签名令牌。
def create_confirmation_token(
    tool_call: CodeAgentToolCall,
    secret: str,
    ttl_seconds: int,
    *,
    now: datetime | None = None,
) -> str:
    if not secret:
        raise ValueError("Confirmation secret must not be empty.")
    if ttl_seconds < 1:
        raise ValueError("Confirmation TTL must be at least one second.")
    active_now = _as_utc(now or datetime.now(timezone.utc))
    persisted_expiry = getattr(tool_call, "confirmation_expires_at", None)
    expires_at = _as_utc(persisted_expiry) if persisted_expiry else active_now + timedelta(seconds=ttl_seconds)
    payload = {
        "tenant_id": tool_call.tenant_id,
        "task_id": tool_call.task_id,
        "tool_call_id": tool_call.tool_call_id,
        "requested_by": tool_call.requested_by,
        "arguments_hash": tool_call.arguments_hash,
        "expires_at": int(expires_at.timestamp()),
    }
    encoded = _b64encode(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    )
    signature = _b64encode(hmac.new(secret.encode("utf-8"), encoded.encode("ascii"), hashlib.sha256).digest())
    return f"{encoded}.{signature}"


# 计算令牌摘要，供数据库保存绑定值而无需持久化令牌明文。
def hash_confirmation_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# 验证签名、调用归属、操作者及有效期，防止令牌跨调用复用。
def validate_confirmation_token(
    token: str,
    tool_call: CodeAgentToolCall,
    actor: str,
    secret: str,
    *,
    now: datetime | None = None,
) -> ConfirmationClaims:
    try:
        encoded, supplied_signature = token.split(".", 1)
    except ValueError as exc:
        raise InvalidConfirmationToken("Confirmation token format is invalid.") from exc
    expected_signature = _b64encode(
        hmac.new(secret.encode("utf-8"), encoded.encode("ascii"), hashlib.sha256).digest()
    )
    if not hmac.compare_digest(supplied_signature, expected_signature):
        raise InvalidConfirmationToken("Confirmation token signature is invalid.")
    try:
        payload = json.loads(_b64decode(encoded))
        expires_at = datetime.fromtimestamp(int(payload["expires_at"]), tz=timezone.utc)
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise InvalidConfirmationToken("Confirmation token claims are invalid.") from exc

    expected = {
        "tenant_id": tool_call.tenant_id,
        "task_id": tool_call.task_id,
        "tool_call_id": tool_call.tool_call_id,
        "requested_by": tool_call.requested_by,
        "arguments_hash": tool_call.arguments_hash,
    }
    for field, expected_value in expected.items():
        if str(payload.get(field) or "") != str(expected_value):
            raise InvalidConfirmationToken(f"Confirmation token {field} binding does not match.")
    if actor != tool_call.requested_by:
        raise InvalidConfirmationToken("Confirmation token actor binding does not match.")
    if _as_utc(now or datetime.now(timezone.utc)) >= expires_at:
        raise InvalidConfirmationToken("Confirmation token has expired.")
    return ConfirmationClaims(expires_at=expires_at, **expected)


# 固定首次过期时间并保存令牌摘要，可与调用方事务一同提交。
def issue_confirmation_token(
    db: Session,
    tool_call: CodeAgentToolCall,
    secret: str,
    ttl_seconds: int,
    *,
    commit: bool = True,
) -> str:
    if tool_call.confirmation_expires_at is None:
        tool_call.confirmation_expires_at = (
            datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)
        ).replace(microsecond=0)
    # 令牌使用持久化的固定有效期，重复签发不能延长原审批窗口。
    token = create_confirmation_token(tool_call, secret, ttl_seconds)
    tool_call.confirmation_token_hash = hash_confirmation_token(token)
    if commit:
        db.commit()
        db.refresh(tool_call)
    else:
        db.flush()
    return token


# 先验证尚未消费的持久化摘要，再核验签名声明与数据库有效期。
def validate_persisted_confirmation(
    token: str,
    tool_call: CodeAgentToolCall,
    actor: str,
    secret: str,
) -> ConfirmationClaims:
    if not tool_call.confirmation_token_hash:
        raise InvalidConfirmationToken("Confirmation token has already been consumed.")
    if not hmac.compare_digest(tool_call.confirmation_token_hash, hash_confirmation_token(token)):
        raise InvalidConfirmationToken("Confirmation token does not match the pending tool call.")
    claims = validate_confirmation_token(token, tool_call, actor, secret)
    if tool_call.confirmation_expires_at and claims.expires_at != _as_utc(tool_call.confirmation_expires_at):
        raise InvalidConfirmationToken("Confirmation token expiry binding does not match.")
    return claims
