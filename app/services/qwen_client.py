from __future__ import annotations

from app.services.model_gateway import (
    ModelChatResult as QwenChatResult,
    ModelGateway as QwenClient,
    ModelGatewayError as QwenClientError,
    model_status,
)


# 通过统一模型网关返回兼容 Qwen 调用方的模型状态。
def qwen_status() -> dict[str, object]:
    return model_status()


# 从当前运行时取得统一模型网关，兼容旧 Qwen 客户端接口。
def get_qwen_client() -> QwenClient:
    from app.core.runtime import get_runtime

    return get_runtime().model_gateway
