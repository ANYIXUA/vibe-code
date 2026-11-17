const FALLBACK_PROCESS_TEXT = "当前任务尚未形成可展示的处理过程。提交任务并等待事件流更新后，系统会整理为正式文本。";
const FALLBACK_RESULT_TEXT = "当前任务尚未生成最终结果。请在任务完成后查看结论、影响范围和建议动作。";

const TASK_STATES = {
  analyzing: { key: "analyzing", label: "正在分析", tone: "running" },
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

// 根据错误码和公开摘要生成用户可理解的失败说明。
function friendlyFailure(event) {
  const code = eventErrorCode(event).toLowerCase();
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
  return "任务未能完成，请查看安全提示后重试。";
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
    return `正在调用 ${event?.tool || "受控工具"}。`;
  }
  if (name === "tool_call_completed" || name === "mcp_tool_call_completed") {
    const observation = event?.observation || {};
    if (["permission_denied", "invalid_arguments", "failed"].includes(observation.status)) {
      return friendlyFailure(observation);
    }
    return `${observation.tool_name || event?.tool || "工具"} 已返回受控结果。`;
  }
  if (name === "verification_failed") return "完成条件尚未满足，正在补充必要证据。";
  if (name === "verification_passed") {
    return event.partial_result ? "已核验现有证据，仍有检查项待确认。" : "修改与证据校验已通过。";
  }
  if (name === "answer_generated") {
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

// 将事件历史和任务快照转换为时间线、状态与确认卡片。
export function createTaskPresentation({ events = [], task = null } = {}) {
  const eventList = Array.isArray(events) ? events : [];
  const timeline = eventList.map((event, index) => ({
    event: String(event?.event || "status"),
    sequence: Number(event?.sequence || index + 1),
    stage: String(event?.stage || "runtime"),
    state: stateFromEvent(event).key,
    message: publicEventMessage(event),
    toolName: firstText(event?.tool, event?.observation?.tool_name),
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
  return {
    state,
    timeline,
    pendingConfirmation: pendingConfirmation(eventList, task),
    contextTrust: contextTrust(eventList),
  };
}

// 从最近事件中提取最多四条有效说明句。
function collectEventSentences(events) {
  return (Array.isArray(events) ? events : [])
    .slice(-4)
    .map(publicEventMessage);
}

export function getDeliveredAnswer({ answerEvent, result, task } = {}) {
  return firstText(answerEvent?.final_answer, result?.final_report, result?.final_answer, task?.final_answer);
}

// 优先使用事件摘要，缺失时根据证据质量生成处理过程文本。
function buildProcessText({ events, contextEvent, finalResult }) {
  const sentences = collectEventSentences(events);
  if (sentences.length) {
    return [
      "系统先围绕用户问题确认排查目标，再结合检索证据和运行状态逐步校验判断。",
      ...sentences,
      "以上过程已整理为客户可读摘要，未展示内部工具参数、原始事件或调试结构。",
    ].join("\n");
  }

  const quality = contextEvent?.retrieval_quality?.status || finalResult?.retrieval_quality?.status;
  if (quality) {
    return toSentence(`系统已完成证据质量检查，当前证据状态为 ${quality}`) || FALLBACK_PROCESS_TEXT;
  }
  return FALLBACK_PROCESS_TEXT;
}

// 按优先级提取最终回答，存在错误时生成失败说明。
function buildResultText({ finalAnswer, finalResult, output }) {
  const result = firstText(
    finalAnswer,
    finalResult?.final_report,
    finalResult?.final_answer,
    finalResult?.message,
    output?.final_answer,
    output?.message,
  );
  const error = firstText(output?.error, finalResult?.error);
  if (error) {
    return toSentence(`处理失败：${error}`) || "处理失败，但未返回可展示的错误说明。";
  }
  return result || FALLBACK_RESULT_TEXT;
}

export function formatCustomerReportDownload(report) {
  const sections = report.customerView.sections.map(({ title, text }) => `## ${title}\n\n${text}`);
  return ["# 客户可读报告", ...sections].join("\n\n") + "\n";
}

// 将处理过程与最终结果组装为客户报告章节。
export function createCustomerReport({
  events = [],
  output = {},
  finalResult = {},
  finalAnswer = "",
  contextEvent = null,
} = {}) {
  const processText = buildProcessText({ events, contextEvent, finalResult });
  const resultText = buildResultText({ finalAnswer, finalResult, output });
  const process = {
    id: "process",
    title: "处理过程",
    kind: "formal-text",
    text: processText,
  };
  const result = {
    id: "result",
    title: "最终结果",
    kind: "formal-text",
    text: resultText,
  };

  return {
    internalArtifactsVisible: false,
    customerView: {
      process,
      result,
      sections: [process, result],
    },
  };
}
