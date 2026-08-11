from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Header, status
from pydantic import BaseModel

from app.core.errors import ApiError, ErrorCode
from app.core.runtime import get_runtime


router = APIRouter()


class AlertAckRequest(BaseModel):
    acknowledged_by: str = "operator"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _require_alert_webhook_token(authorization: str | None) -> None:
    expected = f"Bearer {get_runtime().settings.alert_webhook_token}"
    if authorization != expected:
        raise ApiError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code=ErrorCode.AUTH_UNAUTHORIZED,
            message="Invalid alert webhook credentials.",
            headers={"WWW-Authenticate": "Bearer"},
        )


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _json_loads(value: str, default: Any) -> Any:
    try:
        return json.loads(value)
    except Exception:
        return default


def _delivery_from_stream_entry(entry_id: str, fields: dict[str, str]) -> dict[str, Any]:
    return {
        "entry_id": entry_id,
        "received_at": fields.get("received_at"),
        "status": fields.get("status"),
        "group_key": fields.get("group_key"),
        "alerts": _json_loads(fields.get("alerts", "[]"), []),
        "acknowledged_by": fields.get("acknowledged_by") or None,
        "acknowledged_at": fields.get("acknowledged_at") or None,
    }


@router.post("/webhook")
async def receive_alertmanager_webhook(
    payload: dict[str, Any],
    authorization: str | None = Header(default=None),
) -> dict[str, object]:
    _require_alert_webhook_token(authorization)
    settings = get_runtime().settings
    entry_id = get_runtime().redis_client.xadd(
        settings.alert_delivery_stream,
        {
            "received_at": _utc_now_iso(),
            "status": str(payload.get("status") or "unknown"),
            "group_key": str(payload.get("groupKey") or ""),
            "alerts": _json_dumps(payload.get("alerts") or []),
        },
    )
    return {"status": "received", "entry_id": str(entry_id)}


@router.get("/deliveries/latest")
def list_latest_alert_deliveries(limit: int = 20) -> dict[str, object]:
    settings = get_runtime().settings
    entries = get_runtime().redis_client.xrevrange(
        settings.alert_delivery_stream,
        count=max(1, min(limit, 100)),
    )
    return {"deliveries": [_delivery_from_stream_entry(str(entry_id), fields) for entry_id, fields in entries]}


@router.post("/deliveries/{entry_id}/ack")
def acknowledge_alert_delivery(entry_id: str, payload: AlertAckRequest) -> dict[str, object]:
    settings = get_runtime().settings
    client = get_runtime().redis_client
    raw = client.xrange(settings.alert_delivery_stream, min=entry_id, max=entry_id, count=1)
    if not raw:
        raise ApiError(
            status_code=status.HTTP_404_NOT_FOUND,
            code=ErrorCode.NOT_FOUND,
            message="Alert delivery not found.",
        )
    client.xadd(
        settings.alert_delivery_stream,
        {
            **raw[0][1],
            "acknowledged_by": payload.acknowledged_by,
            "acknowledged_at": _utc_now_iso(),
        },
    )
    return {"status": "acknowledged", "entry_id": entry_id, "acknowledged_by": payload.acknowledged_by}
