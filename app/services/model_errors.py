class ModelGatewayError(RuntimeError):
    """稳定的提供方错误契约；网关负责重试及耗尽后的处理。"""

    # 保存稳定错误码、重试属性和预算消耗信息，供调用方统一处理提供方失败。
    def __init__(self, message: str, *, code: str = "invalid_model_output", retryable: bool = False,
                 status: int | None = None, attempts: int = 0, retry_budget_consumed: bool = True) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.status = status
        self.attempts = attempts
        self.retry_budget_consumed = retry_budget_consumed

    # 输出机器可读的网关错误元数据，避免上层依赖异常文本。
    def as_payload(self) -> dict[str, object]:
        return {"code": self.code, "retryable": self.retryable, "status": self.status,
                "attempts": self.attempts, "retry_budget_consumed": self.retry_budget_consumed}


class ModelProtocolError(ModelGatewayError):
    """A parsed assistant message violated the decision protocol; no tool ran."""
