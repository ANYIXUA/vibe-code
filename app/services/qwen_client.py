from __future__ import annotations

from functools import lru_cache

from app.core.config import get_settings
from app.services.model_gateway import (
    ModelChatResult as QwenChatResult,
    ModelGateway as QwenClient,
    ModelGatewayError as QwenClientError,
    model_status,
)


def qwen_status() -> dict[str, object]:
    return model_status()


@lru_cache(maxsize=1)
def get_qwen_client() -> QwenClient:
    return QwenClient(get_settings())
