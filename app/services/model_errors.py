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

    def __init__(self, message: str) -> None:
        super().__init__(message)
        # 仅返回固定诊断，模型输出中的字段名和内容不能混入公开事件或纠正指令。
        diagnostics = (
            ("Model decision contains unknown fields", "unexpected_decision_fields", "finish 只允许约定字段，请移除轮次、预算和其他额外字段。"),
            ("Model must request exactly one tool", "multiple_tool_calls", "每轮只返回一个原生工具调用。"),
            ("This turn requires a direct answer", "answer_only_tool_call", "直接提供答复正文，不要请求工具。"),
            ("Public web search is managed by the task", "web_search_not_available", "本轮的公网检索由任务开关控制。请根据现有资料回答或使用本地检索。"),
            ("Model tool arguments", "invalid_tool_arguments", "工具 arguments 必须是合法 JSON 对象。"),
            ("Model tool call", "invalid_tool_call", "工具调用需有合法的 id、函数名和 arguments。"),
            ("Model function call", "invalid_tool_call", "函数调用只允许 name 和 arguments 字段。"),
            ("Model returned text tool-call markup", "text_tool_call", "执行工具使用原生 tool_calls，不要输出 XML 或文本调用标记。"),
            ("Model returned a malformed structured", "malformed_decision", "请返回完整合法的 JSON finish 决策，或直接返回无工具声明的答复正文。"),
            ("tool_claims", "invalid_tool_claims", "tool_claims 必须逐条使用约定的字段、声明类型和实际调用引用。"),
        )
        self.protocol_error_code = "invalid_decision"
        self.correction_hint = "请按约定格式重新生成答复或单个原生工具调用。"
        for prefix, code, hint in diagnostics:
            if message.startswith(prefix):
                self.protocol_error_code = code
                self.correction_hint = hint
                break


class ModelOutputTruncated(ModelProtocolError):
    """The provider hit the output limit before completing its turn."""

    def __init__(self, *, visible_draft: str = "") -> None:
        super().__init__("Model response reached its output limit.")
        self.code = "model_output_truncated"
        self.protocol_error_code = "output_truncated"
        self.correction_hint = "上一份答复达到输出上限。总结现有内容，优先给出结论、关键依据和必要限制。"
        self.visible_draft = visible_draft.strip()[:1200]
