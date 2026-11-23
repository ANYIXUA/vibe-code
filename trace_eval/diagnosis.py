"""Attribute failures to structured, attempt-local evidence; keep all earlier signals."""

# The action is an experiment to try, never an automatic policy or model change.
CAUSES = {
    "tool_misuse": ("工具调用错误", "Prompt / 工具设计", "补充工具选择反例，或澄清工具名称与参数 Schema。固定模型，复测同一组允许及禁止调用的案例。"),
    "context_overflow": ("上下文过长", "编排策略 / 模型选型", "在同一长上下文案例比较裁剪策略，再独立比较上下文窗口不同的模型，同时复核交付物。"),
    "api_timeout": ("接口超时", "编排策略 / 模型选型", "按证据确认是模型还是工具端点。用相同负载单独改变超时或重试策略，比较超时次数与业务达成。"),
    "permission_denied": ("权限不足", "工具设计 / 编排策略", "核对角色、工具可见性和授权流程。使用原角色和预期获准的角色各复测一次。"),
    "goal_mismatch": ("答复偏离目标", "Prompt / 模型选型", "固定输入与工具，分别改变交付说明和候选模型，盲评回答是否满足本轮要求。"),
    "budget_limit": ("执行预算受限", "编排策略", "检查单任务预算、轮次和证据增长。固定任务比较预算或停止策略，并核对成本。"),
    "verification_failure": ("交付校验拒绝", "Prompt / 工具设计", "核对失败的验收项和工具证据字段，使用相同任务验证交付声明能否得到证据支持。"),
    "model_protocol": ("模型输出协议错误", "Prompt / 模型选型", "固定 Schema 和采样设置，比较候选模型在同一批请求中的协议错误和交付质量。"),
    "unknown": ("原因证据不足", "补充观测", "回查附近的任务事件与当时的接口记录，补入具体错误码或独立业务复核，再重跑同一案例。"),
    "none": ("未观察到当前失败", "", ""),
}

CODE_GROUPS = {
    "tool_misuse": {"unknown_tool", "invalid_tool_arguments", "mcp_invalid_arguments",
                    "invalid_tool_call_envelope", "sandbox_unknown_tool", "sandbox_invalid_arguments",
                    "duplicate_tool_call", "multiple_tool_calls"},
    "context_overflow": {"context_budget_exceeded", "context_length_exceeded", "context_window_exceeded"},
    "api_timeout": {"model_timeout", "mcp_call_timeout", "mcp_startup_timeout", "tool_timeout",
                    "provider_timeout", "sandbox_timeout", "request_timeout", "gateway_timeout"},
    "permission_denied": {"permission_denied", "model_permission_denied", "forbidden", "access_denied",
                          "attachment_tool_scope", "sandbox_path_readonly", "sandbox_write_disabled",
                          "sandbox_execution_disabled", "sandbox_path_blocked", "sandbox_sensitive_path"},
    "goal_mismatch": {"user_goal_not_satisfied", "task_requirements_missing"},
    "budget_limit": {"budget_exceeded", "budget_concurrency_denied", "model_task_token_budget_exceeded",
                     "model_task_cost_budget_exceeded", "max_turns", "no_progress", "soft_turn_limit"},
    "verification_failure": {"verification_failed", "verifier_correction_exhausted", "claim_without_observation"},
    "model_protocol": {"invalid_model_output", "invalid_decision"},
}
CAUSE_BY_CODE = {code: cause for cause, values in CODE_GROUPS.items() for code in values}
FAILURE_EVENTS = {"attempt_failed", "failed", "task_failed"}
ATTEMPT_START = {"task_queued", "task_running", "workflow_started", "dynamic_loop_started"}


def value_at(payload, path):
    value = payload
    for part in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


def evidence(event, cause, field, value):
    payload = event["payload"]
    observation = payload.get("observation", {})
    result = {"cause": cause, "sequence": event["sequence"], "event": event["event"],
              "field": field, "value": value}
    for key, source in (("stage", event), ("turn", payload), ("attempt", payload)):
        if key in source:
            result[key] = source[key]
    tool = observation.get("tool_name") or payload.get("tool")
    call_id = observation.get("tool_call_id") or payload.get("tool_call_id")
    if tool:
        result["tool"] = tool
    if call_id:
        result["tool_call_id"] = call_id
    if observation.get("status"):
        result["tool_status"] = observation["status"]
    return result


def event_signals(event, allowed_tools):
    name, payload = event["event"], event["payload"]
    if name == "tool_call_started" and allowed_tools is not None:
        tool = payload.get("tool")
        if tool and tool not in allowed_tools:
            fact = evidence(event, "tool_misuse", "tool", tool)
            return [{**fact, "rule": "case.allowed_tools", "allowed_tools": list(allowed_tools)}]
    paths = []
    if name == "tool_call_completed":
        status = value_at(payload, "observation.status")
        if status not in {"failed", "invalid_arguments", "permission_denied", "blocked", "denied"}:
            return []
        paths = ["observation.result.data.error_code", "observation.result.error_code", "observation.error_code"]
        # A generic deny status can also wrap a policy outage or a quota decision.
        outer_code = value_at(payload, "observation.error_code")
        if outer_code not in {"POLICY_UNAVAILABLE", "CONTEXT_BOUNDARY_MISMATCH"}:
            paths.append("observation.status")
    elif name in FAILURE_EVENTS:
        paths = ["result.verification.reason_codes", "verification.reason_codes", "model_error.status",
                 "model_error.http_status", "model_error.code", "stop_reason", "result.stop_reason"]
    elif name == "verification_failed":
        paths = ["verification.reason_codes"]
    elif name == "duplicate_tool_call_blocked":
        return [evidence(event, "tool_misuse", "event", name)]
    elif name == "model_output_rejected":
        code = payload.get("protocol_error_code")
        if code:
            return [evidence(event, CAUSE_BY_CODE.get(code.lower(), "model_protocol"), "protocol_error_code", code)]
        return [evidence(event, "model_protocol", "event", name)]
    signals = []
    for path in paths:
        value = value_at(payload, path)
        for code in value if isinstance(value, list) else [value]:
            cause = CAUSE_BY_CODE.get(str(code).lower())
            if path in ("model_error.status", "model_error.http_status"):
                cause = {403: "permission_denied", 408: "api_timeout", 504: "api_timeout"}.get(code)
            if cause and all(item["cause"] != cause for item in signals):
                signals.append(evidence(event, cause, path, code))
    if not signals and name == "verification_failed":
        signals.append(evidence(event, "verification_failure", "event", name))
    if not signals:
        for path in paths:
            value = value_at(payload, path)
            if isinstance(value, str):
                signals.append(evidence(event, "unknown", path, value))
                break
    return signals


def terminal_evidence(event, signals, previous):
    """Prefer the specific adjacent observation only when the terminal wrapper agrees."""
    primary = signals[0] if signals else None
    reason = event["payload"].get("stop_reason") or value_at(event["payload"], "result.stop_reason")
    if primary and primary["cause"] != "unknown" and primary["field"].startswith(("model_error.", "result.verification.", "verification.")):
        return primary
    if previous:
        same = primary and primary["cause"] != "unknown" and primary["cause"] == previous["cause"]
        wrapper = reason in {None, "failed", "tool_failed", "mcp_execution_failed"}
        verification = reason in {"verification_failed", "verifier_correction_exhausted"}
        wrapped_tool = previous["event"] == "tool_call_completed" and (
            reason == previous.get("tool_status") or
            (reason == "invalid_arguments" and str(previous["value"]).lower().startswith("sandbox_")))
        protocol = reason == "invalid_model_output" and previous["event"] == "model_output_rejected"
        weak = primary is None or primary["cause"] == "unknown"
        if same or (wrapper and weak) or (verification and previous["event"] == "verification_failed") or wrapped_tool or protocol:
            return previous
    return primary


def diagnose(trace, allowed_tools=None, goal_met=None):
    task, events = trace["task"], trace["events"]
    signals, gaps = [], []
    recent = terminal = scope = None
    previous_seq = 0
    partial = False
    for event in events:
        seq, name, payload = event["sequence"], event["event"], event["payload"]
        if seq > previous_seq + 1:
            gaps.append([previous_seq + 1, seq - 1])
            recent = terminal = None
        previous_seq = seq
        found = event_signals(event, allowed_tools)
        signals.extend(found)
        if name in ATTEMPT_START:
            recent = terminal = None
            partial = False
        elif name in FAILURE_EVENTS:
            # The Worker may append an empty task_failed after the richer attempt_failed.
            if name != "task_failed" or found or payload.get("stop_reason") or terminal is None:
                terminal = terminal_evidence(event, found, recent)
            recent = None
        elif name in {"tool_call_started", "tool_call_completed", "verification_failed",
                      "model_decision", "model_output_rejected", "duplicate_tool_call_blocked", "verification_passed"}:
            recent = found[0] if found else None
        if found and found[0].get("rule") == "case.allowed_tools":
            scope, recent = found[0], None
        if name in {"answer_generated", "completed", "verification_passed"}:
            partial |= bool(payload.get("partial_result") or value_at(payload, "result.partial_result"))

    status = task["status"]
    if status == "failed":
        outcome, primary = "failed", terminal
    elif status in {"waiting_confirmation", "manual_review"}:
        outcome, primary = "paused", None
    elif status == "cancelled":
        outcome, primary = "cancelled", None
    elif status in {"queued", "running"}:
        outcome, primary = "in_progress", None
    elif scope or goal_met is False:
        outcome, primary = "business_failed", scope
    elif partial:
        outcome, primary = "partial", None
    else:
        outcome, primary = "completed", None
    cause = "unknown" if outcome in {"failed", "business_failed", "partial"} else "none"
    if primary:
        cause = primary["cause"]
    return {**{key: trace[key] for key in ("source", "case_id", "variant", "repeat", "config")},
            **task, "outcome": outcome, "cause": cause, "evidence": primary, "goal_met": goal_met,
            "gaps": gaps, "signals": signals, "timeline": events}
