class ModelGatewayError(RuntimeError):
    """Stable provider contract. The gateway owns retries, including exhaustion."""

    def __init__(self, message: str, *, code: str = "invalid_model_output", retryable: bool = False,
                 status: int | None = None, attempts: int = 0, retry_budget_consumed: bool = True) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.status = status
        self.attempts = attempts
        self.retry_budget_consumed = retry_budget_consumed

    def as_payload(self) -> dict[str, object]:
        return {"code": self.code, "retryable": self.retryable, "status": self.status,
                "attempts": self.attempts, "retry_budget_consumed": self.retry_budget_consumed}
