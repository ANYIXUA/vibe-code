from __future__ import annotations

from app.services.model_gateway import (
    ModelChatResult as QwenChatResult,
    ModelGateway as QwenClient,
    ModelGatewayError as QwenClientError,
    model_status,
)


def qwen_status() -> dict[str, object]:
    return model_status()


def get_qwen_client() -> QwenClient:
    from app.core.runtime import get_runtime

    return get_runtime().model_gateway
