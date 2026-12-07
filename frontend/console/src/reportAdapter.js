import { formatFirstToken } from "./responsePreview.js";

const TASK_STATES = {
  analyzing: { key: "analyzing", label: "正在准备下一步", tone: "running" },
  calling_tool: { key: "calling_tool", label: "调用工具", tone: "running" },
  waiting_confirmation: { key: "waiting_confirmation", label: "等待确认", tone: "waiting" },
  modifying: { key: "modifying", label: "正在修改", tone: "running" },
  verifying: { key: "verifying", label: "正在验证", tone: "running" },
  completed: { key: "completed", label: "已完成", tone: "success" },
  failed: { key: "failed", label: "失败", tone: "danger" },
  cancelled: { key: "cancelled", label: "已取消", tone: "waiting" },
};

const SENSITIVE_ARGUMENT = /(api[_-]?key|authorization|credential|password|private[_-]?key|secret|token)/i;

const INTERNAL_REPLACEMENTS = [
  [/```[\s\S]*?```/g, "已省略内部结构化片段。"],
  [/\bjson\b/gi, "结构化片段"],
  [/\bThought\b/gi, "处理判断"],
  [/\bAction\b/gi, "处理动作"],
  [/\bObservation\b/gi, "核查结果"],
  [/\btool_call(?:ed|s)?\b/gi, "内部工具调用"],
  [/\btool_result(?:s)?\b/gi, "内部工具结果"],
  [/\btrace_id\b/gi, "追踪编号"],
  [/\bevent_stream\b/gi, "事件流"],
  [/\bexecutor_event\b/gi, "执行事件"],
  [/\bplan_json\b/gi, "计划结构"],
  [/\bcodeagent_tasks_stream\b/gi, "任务事件流"],
  [/\bRedis\b/g, "运行缓存"],
  [/\bWebSocket\b/gi, "实时事件"],
  [/\bSSE\b/g, "实时事件"],
  [/\bR[eE]Act\b/g, "内部分析流程"],
  [/\bPlan-to-[A-Za-z]+\b/g, "任务执行流程"],
  [/\bpayload\b/gi, "内部数据"],
  [/\btoken\b/gi, "访问凭据"],
  [/\bexecutor_react\b/gi, "执行步骤"],
  [/[{}[\]`]/g, ""],
];

// 按优先级返回第一个非空文本。
function firstText(...values) {
  return values.find((value) => typeof value === "string" && value.trim()) || "";
}

// 替换内部术语并清理标记，将文本整理成可展示的句子。
function toSentence(value) {
  let text = String(value || "").trim();
  for (const [pattern, replacement] of INTERNAL_REPLACEMENTS) {
    text = text.replace(pattern, replacement);
  }
  text = text
    .replace(/^#+\s*/gm, "")
    .replace(/^[-*]\s+/gm, "")
    .replace(/\s+/g, " ")
    .replace(/\s+([。；，、：])/g, "$1")
    .trim();

  if (!text) {
    return "";
  }
  return /[。！？]$/.test(text) ? text : `${text}。`;
}

// 兼容不同事件结构，提取最具体的错误码或停止原因。
function eventErrorCode(event) {
  return firstText(
    event?.result?.error_code,
    event?.result?.data?.error_code,
    event?.observation?.result?.error_code,
    event?.observation?.result?.data?.error_code,
    event?.error_code,
    event?.model_error?.code,
    event?.observation?.error_code,
    event?.result?.stop_reason,
    event?.stop_reason,
    event?.observation?.status,
    event?.status,
  );
}

// 从工具返回值中提取失败摘要。
function eventFailureSummary(event) {
  return firstText(
    event?.result?.summary,
    event?.observation?.result?.summary,
  );
}

const UNKNOWN_FAILURE_MESSAGE = "任务未能完成，可以重试。";

const VERIFICATION_PROBLEMS = {
  UNVERIFIED_TEST_CLAIM: "现有执行记录无法证明测试通过。",
  UNVERIFIED_BUILD_CLAIM: "现有执行记录无法证明构建成功。",
  REQUESTED_TEST_NOT_VERIFIED: "尚未取得本轮要求的测试结果。",
  REQUESTED_BUILD_NOT_VERIFIED: "尚未取得本轮要求的构建结果。",
  REQUESTED_PATCH_NOT_VERIFIED: "尚未核实本轮要求的文件修改。",
  PATCH_DIFF_NOT_VERIFIED: "最后一次修改后缺少差异检查。",
  PATCH_TEST_NOT_VERIFIED: "最后一次修改后缺少测试或构建结果。",
  PATCH_TEST_FAILED: "最后一次修改后的测试或构建未通过。",
  EVIDENCE_REF_NOT_OBSERVED: "答复中的引用缺少对应的工具记录。",
  UNGROUNDED_ROOT_CAUSE: "现有证据无法确认答复中的根因。",
  CLAIM_WITHOUT_OBSERVATION: "答复中提到的工具操作缺少执行记录。",
  EXECUTION_NOT_OBSERVED: "答复中提到的文件修改或命令缺少对应的执行记录。",
  TASK_REQUIREMENTS_MISSING: "答复尚未提供本轮要求的交付内容。",
  USER_GOAL_NOT_SATISFIED: "答复未解决本轮提出的问题。",
  attachment_model_missing_citation: "答复缺少所用附件片段的引用。",
  attachment_model_invalid_citation: "答复引用了本轮未读取的附件片段。",
  RAG_DEGRADATION_NOT_DISCLOSED: "答复缺少本轮检索降级的说明。",
  UNDISCLOSED_TOOL_FAILURE: "答复遗漏了工具执行失败的情况。",
  UNDISCLOSED_CONFLICT: "答复遗漏了证据之间的冲突。",
  EXTERNAL_SOURCE_AS_PROJECT_FACT: "答复将外部来源作为项目事实，缺少项目内的佐证。",
  FACT_WITHOUT_EVIDENCE: "答复中的事实缺少可核对的来源。",
};

function verificationProblem(event) {
  const reasons = (event?.verification || event?.result?.verification)?.reason_codes;
  if (!Array.isArray(reasons)) return "";
  const details = reasons.flatMap((reason) => {
    if (typeof reason !== "string") return [];
    if (Object.hasOwn(VERIFICATION_PROBLEMS, reason)) return [VERIFICATION_PROBLEMS[reason]];
    return reason.startsWith("TOOL_CLAIM_")
      ? ["答复中的工具声明与执行记录不一致。"] : [];
  });
  return [...new Set(details)].join("");
}

// 根据错误码和公开摘要生成用户可理解的失败说明。
function friendlyFailure(event) {
  const code = eventErrorCode(event).toLowerCase();
  if (["model_deadline_exceeded", "model_timeout", "model request deadline exceeded."].includes(code)) {
    return "模型请求超时，本轮已停止，可稍后重试。";
  }
  if (["model_transport_error", "model_unavailable"].includes(code)) return "暂时无法连接模型服务，可稍后重试。";
  if (code.includes("web_search_unavailable")) return "公开网页检索暂不可用。";
  if (code.includes("model_output_truncated")) return "答复达到模型输出上限，本轮未生成完整答案。";
  if (code === "model_response_too_large") return "模型响应超过接收大小上限，本轮已停止。";
  if (code.includes("model_protocol") || code.includes("invalid_model_output")) {
    return "模型输出格式未通过校验，本轮已停止。";
  }
  if (code.includes("context_budget")) return "本轮上下文超过模型预算，任务已停止。";
  if (code.includes("model_task_token_budget")) return "本轮模型用量已达到预算上限。";
  if (code.includes("verification_failed") || code.includes("verifier_correction") || code.includes("claim_without_observation")) {
    return verificationProblem(event) || "答复与实际执行结果未能通过校验，本轮已停止。";
  }
  if (code.includes("no_progress") || code.includes("soft_turn_limit")) return "连续检索未获得新增证据，本轮已结束。";
  if (code.includes("max_turns")) return "本轮已达到执行次数上限。";
  if (code.includes("timeout") || code.includes("deadline")) {
    return "执行超过安全时限，任务已停止，可稍后重试。";
  }
  if (code.includes("sandbox")) {
    return "操作触及工作区安全边界，已阻止且未修改工作区外文件。";
  }
  if (code.includes("invalid") || code.includes("argument")) {
    return "工具参数未通过安全校验，未执行任何操作。";
  }
  if (code.includes("permission") || code.includes("policy_deny") || code.includes("human_rejected")) {
    return "该操作未获授权，任务已安全停止。";
  }
  if (code.includes("mcp_execution_failed")) {
    const summary = eventFailureSummary(event).toLowerCase();
    if (summary.includes("file_path does not exist")) {
      return "请求的源码路径不存在，该次读取未修改任何文件。";
    }
    return "工具未能返回结果，请查看该步骤的公开错误摘要。";
  }
  return UNKNOWN_FAILURE_MESSAGE;
}

// 限制参数展示数量与长度，并隐藏敏感字段值。
function safeArgumentSummary(value) {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return {};
  }
  return Object.fromEntries(
    Object.entries(value)
      .slice(0, 8)
      .map(([key, rawValue]) => {
        if (SENSITIVE_ARGUMENT.test(key)) {
          return [key, "[已隐藏]"];
        }
        if (["string", "number", "boolean"].includes(typeof rawValue)) {
          return [key, String(rawValue).slice(0, 160)];
        }
        return [key, "[结构化参数]"];
      }),
  );
}

// 将内部事件转换为面向用户的安全状态说明。
function publicEventMessage(event) {
  const name = String(event?.event || "");
  if (name === "model_request_started") return "已发起模型请求，等待首字。";
  if (name === "model_response_streaming") return "模型已开始返回数据。";
  if (name === "model_response_received") {
    return event.action === "call_tool" ? "模型已返回工具请求。" : "已收到模型响应。";
  }
  if (name === "model_response_error") {
    const failure = friendlyFailure(event);
    return failure === UNKNOWN_FAILURE_MESSAGE ? "模型请求失败。" : failure;
  }
  if (name === "model_response_discarded") return "该次答复预览已结束。";
  if (name === "attempt_failed") return "本次尝试未完成，任务状态以最新执行结果为准。";
  if (name === "cancel_requested") return "已收到取消请求，正在等待当前操作结束。";
  if (name === "cancelled" || name === "task_cancelled") return "任务已取消，已经发生的操作结果已保留。";
  if (name === "failed" || name === "connection_error") {
    return friendlyFailure(event);
  }
  if (name === "human_confirm_required" || name === "waiting_confirmation") {
    return "高风险操作等待你的确认。";
  }
  if (name === "checkpoint_saved") {
    return "任务进度已保存，可在刷新或重启后安全恢复。";
  }
  if (name === "tool_policy_decided") {
    const action = event?.permission_action;
    if (action === "deny") return "安全策略已拒绝该工具调用。";
    if (action === "ask") return "安全策略要求人工确认后再执行。";
    return "安全策略已允许该工具调用。";
  }
  if (name === "context_sensitive_boundary") return "会话已进入敏感上下文，后续工具权限会自动收紧。";
  if (name === "tool_decision_escalated") return "上下文或预算防线已收紧该工具权限。";
  if (name === "budget_exceeded") return "任务工具预算已达到上限，执行已暂停或拒绝。";
  if (name === "budget_approved") return "本次预算超额已获批准并完成预留。";
  if (name === "tool_call_started" || name === "mcp_tool_call_started") {
    return `正在调用 ${firstText(event?.tool, event?.tool_name) || "受控工具"}。`;
  }
  if (name === "tool_call_completed" || name === "mcp_tool_call_completed") {
    const observation = event?.observation || {};
    if (["waiting_confirmation", "manual_review"].includes(observation.status)) {
      return `${observation.tool_name || event?.tool || "工具"} 等待确认，工具尚未执行。`;
    }
    if (["permission_denied", "invalid_arguments", "failed"].includes(observation.status)) {
      return friendlyFailure(observation);
    }
    return `${observation.tool_name || event?.tool || "工具"} 已返回受控结果。`;
  }
  if (name === "verification_failed") {
    return event.correction_scheduled === false
      ? verificationProblem(event) || "本轮未形成可交付的答复。" : "正在核查并完善答复。";
  }
  if (name === "verification_passed") {
    return event.partial_result ? "已核验现有证据，仍有检查项待确认。" : "修改与证据校验已通过。";
  }
  if (name === "answer_generated") {
    if (event.completion_outcome === "blocked") return "原答复未通过核验，已提供可公开的运行状态。";
    if (event.completion_outcome === "direct") return "已生成答复。";
    return event.partial_result ? "已生成部分结果，详情见答复。" : "已生成经过验证的结果。";
  }
  if (name === "completed") return "任务已完成。";
  if (name === "model_decision" || name === "dynamic_loop_started" || name === "workflow_started") {
    return "正在进行受控分析并选择下一步。";
  }
  return toSentence(firstText(event?.customer_message, event?.public_message)) || "任务状态已更新。";
}

// 根据事件类型和工具名称推导当前展示阶段。
function stateFromEvent(event) {
  const name = String(event?.event || "");
  const toolName = firstText(event?.tool, event?.observation?.tool_name);
  if (name === "failed" || name === "connection_error") return TASK_STATES.failed;
  if (name === "completed" || name === "task_completed") return TASK_STATES.completed;
  if (name === "cancelled" || name === "task_cancelled") return TASK_STATES.cancelled;
  if (name === "task_failed") return TASK_STATES.failed;
  if (name === "human_confirm_required" || name === "waiting_confirmation") return TASK_STATES.waiting_confirmation;
  if (name.startsWith("verification_") || ["run_test", "run_build", "git_diff"].includes(toolName)) {
    return TASK_STATES.verifying;
  }
  if (toolName === "apply_patch") return TASK_STATES.modifying;
  if (name.includes("tool_call") || name === "tool_policy_decided") return TASK_STATES.calling_tool;
  if (["context_sensitive_boundary", "tool_decision_escalated", "budget_exceeded", "budget_approved"].includes(name)) {
    return TASK_STATES.calling_tool;
  }
  return TASK_STATES.analyzing;
}

// 从预算超限记录中提取确认卡片需要的用量信息。
function safeBudgetUsage(policy) {
  const exceeded = policy?.budget?.exceeded;
  const usage = Array.isArray(exceeded) && exceeded.length ? exceeded[0] : null;
  if (!usage || typeof usage !== "object") {
    return null;
  }
  return {
    bucketName: String(usage.bucket_name || ""),
    used: Number(usage.used || 0),
    requested: Number(usage.requested || 0),
    limit: Number(usage.limit || 0),
    unit: String(usage.unit || "count"),
  };
}

// 结合任务当前状态与调用标识，组装最新待确认操作。
function pendingConfirmation(events, task) {
  const eventList = Array.isArray(events) ? events : [];
  const waiting = [...eventList]
    .reverse()
    .find((event) => ["human_confirm_required", "waiting_confirmation"].includes(event?.event));
  if (!waiting || (task?.status && task.status !== "waiting_confirmation")) {
    return null;
  }
  const toolCallId = String(waiting.tool_call_id || "");
  const policy = [...eventList]
    .reverse()
    .find((event) => event?.event === "tool_policy_decided" && String(event?.tool_call_id || "") === toolCallId);
  const observation = [...eventList]
    .reverse()
    .find((event) => String(event?.observation?.tool_call_id || "") === toolCallId)?.observation;
  return {
    toolCallId,
    confirmationToken: String(waiting.confirmation_token || ""),
    card: {
      toolName: firstText(policy?.tool, observation?.tool_name, "受控工具"),
      riskTier: firstText(policy?.risk_tier, "待评估"),
      reason: firstText(policy?.reason, observation?.reason, "该操作需要你明确批准。"),
      arguments: safeArgumentSummary(policy?.arguments_summary),
      expiresAt: waiting.confirmation_expires_at || null,
      budgetUsage: safeBudgetUsage(policy),
    },
  };
}

// 读取最近的敏感上下文边界，生成可信度展示信息。
function contextTrust(events) {
  const boundary = [...events]
    .reverse()
    .find((event) => event?.event === "context_sensitive_boundary");
  if (!boundary) {
    return {
      isSensitive: false,
      label: "上下文可信",
      boundaryToolName: "",
      boundaryToolCallId: "",
    };
  }
  return {
    isSensitive: true,
    label: "上下文敏感",
    boundaryToolName: String(boundary.boundary_tool_name || ""),
    boundaryToolCallId: String(boundary.boundary_tool_call_id || ""),
  };
}

const TOOL_STATUS_LABELS = {
  running: "调用中", succeeded: "已返回", failed: "失败", waiting_confirmation: "等待确认",
  permission_denied: "已拒绝", invalid_arguments: "参数无效", interrupted: "已中断",
};

const NUMERIC_RESULT_LABELS = {
  exit_code: "退出码", tests_passed: "通过", tests_failed: "失败", total_tests: "检查数",
  match_count: "匹配数", file_count: "文件数", row_count: "行数", bytes_read: "读取字节",
  parsed_chars: "解析字符", characters: "解析字符", entry_count: "文件数", total_chars: "总字符", pages: "页数", count: "数量",
};

function toolResultSummary(observation) {
  if (typeof observation.public_summary === "string" && observation.public_summary.trim()) {
    return observation.public_summary.trim().replace(/[\u0000-\u001f\u007f]/g, " ")
      .replace(/\bBearer\s+\S+/gi, "Bearer [已隐藏]")
      .replace(/\b(api[_-]?key|authorization|password|secret|token)\s*[:=]\s*[^\s,;，；]+/gi, "$1=[已隐藏]")
      .slice(0, 280);
  }
  const result = observation.result || {};
  if (result.repository_id) {
    const path = result.file_path || result.path || "";
    const range = Number.isInteger(result.line_start) ? `${result.line_start}–${result.line_end} 行` : "";
    const state = result.error_code || (result.content_truncated || result.result_truncated
      ? "内容已截断" : result.scan_complete === false ? "扫描未完成" : "");
    return [result.repository_url || result.repository_id, path, range, state].filter(Boolean).join(" · ");
  }
  return Object.entries(NUMERIC_RESULT_LABELS).flatMap(([field, label]) => {
    const value = result[field] ?? result.data?.[field];
    return typeof value === "number" && Number.isFinite(value) ? [`${label} ${value}`] : [];
  }).slice(0, 4).join(" · ");
}

const MODEL_STATUS_LABELS = {
  waiting: "等待首字",
  responding: "已收到数据，等待首字",
  streaming: "接收答复中",
  succeeded: "已返回",
  tool_requested: "已请求工具",
  discarded: "预览已结束",
  timeout: "超时",
  failed: "请求失败",
  interrupted: "已中断",
};
const ACTIVE_MODEL_STATUSES = new Set(["waiting", "responding", "streaming"]);

function milliseconds(value) {
  return Number.isFinite(value) && value >= 0 ? value : null;
}

function modelFailedStatus(event) {
  const code = eventErrorCode(event);
  if (["model_deadline_exceeded", "model_timeout"].includes(code)) return "timeout";
  if (code === "model_interrupted") return "interrupted";
  return "failed";
}

function actualModelCalls(events, task, responsePreview) {
  const calls = new Map();
  let latest;
  for (const event of events) {
    const streamId = event.stream_id || event.request_id;
    if (event.event === "model_request_started") {
      if (!streamId || calls.has(streamId)) continue;
      if (latest && ACTIVE_MODEL_STATUSES.has(latest.status)) latest.status = "interrupted";
      latest = { id: streamId, model: firstText(event.model), status: "waiting",
        turn: Number(event.turn) || null, attempt: Number(event.attempt) || 1,
        startedAt: event.created_at || event.timestamp, timeoutMs: milliseconds(event.timeout_ms),
        maxOutputTokens: Number.isSafeInteger(event.max_output_tokens) && event.max_output_tokens > 0
          ? event.max_output_tokens : null };
      calls.set(streamId, latest);
      continue;
    }
    if (event.event === "attempt_failed" && latest?.status === "interrupted" && eventErrorCode(event).startsWith("model_")) {
      latest.status = modelFailedStatus(event);
    }
    const call = calls.get(streamId);
    if (!call) continue;
    if (event.event === "model_response_streaming" && call.status === "waiting") call.status = "responding";
    if (event.event === "model_response_received") {
      call.model = firstText(event.model, call.model);
      call.status = event.action === "call_tool" ? "tool_requested" : "succeeded";
    }
    if (event.event === "model_response_error") call.status = modelFailedStatus(event);
    if (event.event === "model_response_discarded" && call.status !== "tool_requested") {
      if (ACTIVE_MODEL_STATUSES.has(call.status)) call.status = "interrupted";
      else if (call.status === "succeeded") call.status = "discarded";
    }
    if (event.event !== "model_response_streaming") call.elapsedMs = milliseconds(event.elapsed_ms) ?? call.elapsedMs;
    call.firstTokenMs = milliseconds(event.first_token_ms) ?? call.firstTokenMs;
  }
  const stopped = ["completed", "failed", "cancelled", "waiting_confirmation", "queued"].includes(task?.status);
  return [...calls.values()].map((call) => {
    let status = call.status;
    let firstTokenMs = call.firstTokenMs;
    if (ACTIVE_MODEL_STATUSES.has(status)) {
      if (stopped) status = "interrupted";
      else if (responsePreview?.stream_id === call.id && responsePreview.state === "generating" && responsePreview.text) {
        status = "streaming";
        firstTokenMs = milliseconds(responsePreview.first_token_ms) ?? firstTokenMs;
      }
    }
    return { ...call, status, statusLabel: MODEL_STATUS_LABELS[status], firstTokenLabel: formatFirstToken(firstTokenMs) };
  });
}

// 只聚合实际工具事件，模型提出的候选操作不会被当作已调用的工具。
function actualToolCalls(events, task) {
  const calls = new Map();
  const toolEvents = new Set([
    "tool_call_started", "mcp_tool_call_started", "tool_policy_decided",
    "tool_execution_claimed", "tool_call_completed", "mcp_tool_call_completed",
    "human_confirm_required", "waiting_confirmation",
  ]);
  for (const event of events) {
    if (!toolEvents.has(event.event)) continue;
    const observation = event.observation || { status: event.status, result: event.result_summary };
    const toolName = firstText(event.tool, event.tool_name, observation.tool_name);
    const id = firstText(event.tool_call_id, observation.tool_call_id, observation.model_tool_call_id);
    const key = id || `${event.turn || event.sequence}-${toolName}`;
    if (!id && !toolName) continue;
    let call = calls.get(key);
    if (!call) {
      // A policy decision alone is not an actual execution attempt.
      if (!["tool_call_started", "mcp_tool_call_started", "tool_call_completed", "mcp_tool_call_completed"].includes(event.event)) continue;
      if (!/^[a-zA-Z][a-zA-Z0-9_-]{0,64}$/.test(toolName)) continue;
      call = { id: key, toolName, turn: Number(event.turn) || null, sequence: event.sequence, status: "running" };
      calls.set(key, call);
    }
    call.turn ||= Number(event.turn) || null;
    const timestamp = event.created_at || event.timestamp;
    if (event.event.endsWith("call_started") || event.event === "tool_execution_claimed") {
      if (timestamp && (!call.startedAt || call.status === "waiting_confirmation" || event.event === "tool_execution_claimed")) {
        call.startedAt = timestamp;
        delete call.elapsedMs;
      }
      call.status = "running";
    }
    if (event.permission_action === "ask" || ["human_confirm_required", "waiting_confirmation"].includes(event.event)) {
      call.status = "waiting_confirmation";
    }
    if (event.permission_action === "deny") call.status = "permission_denied";
    if (event.event.endsWith("call_completed")) {
      const status = observation.status || event.status;
      call.status = ["success", "succeeded"].includes(status) ? "succeeded"
        : ["in_progress", "running"].includes(status) ? "running"
        : ["waiting_confirmation", "manual_review"].includes(status) ? "waiting_confirmation"
          : ["permission_denied", "invalid_arguments"].includes(status) ? status : "failed";
      call.summary = toolResultSummary(observation);
      const started = Date.parse(call.startedAt);
      const finished = Date.parse(timestamp);
      if (call.status !== "waiting_confirmation" && call.status !== "running" && finished >= started) {
        call.elapsedMs = finished - started;
      }
      if (!call.summary && call.status === "failed") {
        const detail = friendlyFailure(observation);
        if (detail !== UNKNOWN_FAILURE_MESSAGE) call.summary = detail;
      }
    }
  }
  const terminal = ["completed", "failed", "cancelled"].includes(task?.status);
  return [...calls.values()].map((call) => {
    const status = terminal && ["running", "waiting_confirmation"].includes(call.status) ? "interrupted" : call.status;
    return { ...call, status, statusLabel: TOOL_STATUS_LABELS[status] };
  });
}

function activityMessage(state, calls, modelCalls, events, task) {
  if (state.key === "completed") return "任务已完成";
  if (state.key === "failed") return "本轮已停止";
  if (state.key === "cancelled") return "任务已取消";
  if (state.key === "waiting_confirmation") return "等待你确认工具调用";
  if (task?.status === "queued") return "任务已排队，等待执行";
  const latest = calls[calls.length - 1];
  if (latest?.status === "running") return `正在调用 ${latest.toolName}`;
  if (latest?.status === "waiting_confirmation") return `等待确认 ${latest.toolName}`;
  const modelCall = modelCalls.at(-1);
  if (ACTIVE_MODEL_STATUSES.has(modelCall?.status)) return `模型调用 · ${modelCall.statusLabel}`;
  const lastEvent = events[events.length - 1];
  if (lastEvent?.event === "model_response_received" && lastEvent.action === "finish") return "正在验证答复";
  if (["verification_failed", "model_output_rejected"].includes(lastEvent?.event)) return "正在修正答复";
  if (["verification_passed", "answer_generated"].includes(lastEvent?.event)) return "正在生成最终答案";
  if (latest?.status === "succeeded") return `${latest.toolName} 已返回，正在整理结果`;
  if (latest) return `${latest.toolName} ${latest.statusLabel}，正在调整下一步`;
  return "正在生成答复";
}

// 将事件历史和任务快照转换为时间线、状态与确认卡片。
export function createTaskPresentation({ events = [], task = null, responsePreview = null } = {}) {
  const eventList = Array.isArray(events) ? events : [];
  const timeline = eventList.map((event, index) => ({
    event: String(event?.event || "status"),
    sequence: Number(event?.sequence || index + 1),
    stage: String(event?.stage || "runtime"),
    state: stateFromEvent(event).key,
    message: publicEventMessage(event),
    toolName: firstText(event?.tool, event?.tool_name, event?.observation?.tool_name),
    toolCallId: firstText(event?.tool_call_id, event?.observation?.tool_call_id),
    turn: Number(event?.turn) || null,
  }));
  let state = eventList.length
    ? stateFromEvent(eventList[eventList.length - 1])
    : task?.status === "completed"
      ? TASK_STATES.completed
      : task?.status === "failed"
        ? TASK_STATES.failed
        : task?.status === "waiting_confirmation"
          ? TASK_STATES.waiting_confirmation
          : TASK_STATES.analyzing;
  if (TASK_STATES[task?.status]) state = TASK_STATES[task.status];
  else if (["queued", "running"].includes(task?.status) &&
           ["failed", "completed", "cancelled", "waiting_confirmation"].includes(state.key)) {
    state = TASK_STATES.analyzing;
  }
  const toolCalls = actualToolCalls(eventList, { status: task?.status || (["completed", "failed", "cancelled"].includes(state.key) ? state.key : "running") });
  const modelCalls = actualModelCalls(eventList, task, responsePreview);
  const failureEvents = eventList.filter((event) => ["failed", "task_failed", "attempt_failed"].includes(event.event)).reverse();
  const failure = failureEvents.find((event) => event.event !== "attempt_failed");
  const lastAttempt = failureEvents.find((event) => event.event === "attempt_failed");
  const blocked = eventList.findLast((event) => event.event === "verification_failed" && event.correction_scheduled === false);
  const terminalAttempt = lastAttempt && blocked && !lastAttempt.result?.verification
    ? { ...lastAttempt, verification: blocked.verification } : lastAttempt;
  const failureMessage = [failure, { stop_reason: task?.last_error }, terminalAttempt]
    .map(friendlyFailure).find((message) => message !== UNKNOWN_FAILURE_MESSAGE) || UNKNOWN_FAILURE_MESSAGE;
  return {
    state,
    timeline,
    toolCalls,
    modelCalls,
    hasActiveCall: modelCalls.some((call) => ACTIVE_MODEL_STATUSES.has(call.status))
      || toolCalls.some((call) => call.status === "running"),
    round: Math.max(0, ...eventList.map((event) => Number(event.turn) || 0)),
    activityMessage: activityMessage(state, toolCalls, modelCalls, eventList, task),
    failureMessage,
    pendingConfirmation: pendingConfirmation(eventList, task),
    contextTrust: contextTrust(eventList),
  };
}

export function createCustomerReport({ task, result } = {}) {
  if (task?.status !== "completed") return null;
  const text = firstText(task.final_answer, result?.final_report, result?.final_answer);
  return text ? { text } : null;
}

export function formatCustomerReportDownload(report) {
  return `# 客户可读报告\n\n## 最终结果\n\n${report.text}\n`;
}
