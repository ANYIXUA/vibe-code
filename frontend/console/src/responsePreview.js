const TERMINAL_STATUSES = new Set(["completed", "failed", "cancelled"]);
const ACCEPTED_EVENTS = new Set(["verification_passed", "answer_generated"]);
const CLEAR_EVENTS = new Set([
  "model_response_discarded", "verification_failed", "model_output_rejected", "model_response_error",
  "model_decision", "tool_call_started", "mcp_tool_call_started", "human_confirm_required", "waiting_confirmation",
]);
const FINISHED_PREVIEW_STATES = new Set(["correcting", "interrupted", "verified"]);
const MAX_FINISHED_PREVIEWS = 16;

// Transient prose belongs to one selected task and is never part of its delivered report.
export function createResponsePreviewState(taskId = null) {
  return { taskId, preview: null, activeStreamId: null, receivedStreamId: null,
    retiredStreams: new Set(), finishedPreviews: new Map(), awaitingStart: false, sealed: false, cancelled: false };
}

function retire(state, streamId = state.activeStreamId) {
  const retiredStreams = new Set(state.retiredStreams);
  if (streamId) retiredStreams.add(streamId);
  const clearsActive = !streamId || streamId === state.activeStreamId;
  return { ...state, retiredStreams, ...(clearsActive ? { preview: null, activeStreamId: null, receivedStreamId: null } : {}) };
}

export function formatFirstToken(milliseconds) {
  return typeof milliseconds === "number" && Number.isFinite(milliseconds) && milliseconds >= 0
    ? `首字 ${(milliseconds / 1000).toFixed(1)}s` : "";
}

export function reduceResponsePreview(state, update) {
  if (update.task_id !== state.taskId || state.cancelled) return state;
  const item = update.type === "event" ? update.event || {} : {};
  const cancelledEvent = (item.event === "cancelled" || item.event === "task_cancelled") &&
    item.stage !== "attachment" && (!item.task_status || item.task_status === "cancelled");
  if ((update.type === "status" && update.status === "cancelled") || item.event === "cancel_requested" || cancelledEvent) {
    return { ...retire(state), finishedPreviews: new Map(), sealed: true, cancelled: true };
  }
  if (update.type === "finished_response_preview") {
    const preview = update.preview;
    if (!validPreviewIdentity(preview) || !FINISHED_PREVIEW_STATES.has(preview.state) ||
        typeof preview.text !== "string" || !preview.text.trim()) return state;
    const previous = state.finishedPreviews.get(preview.stream_id);
    if (previous && previous.revision >= preview.revision) return state;
    const finishedPreviews = new Map(state.finishedPreviews);
    finishedPreviews.set(preview.stream_id, boundedPreview(preview));
    if (finishedPreviews.size > MAX_FINISHED_PREVIEWS) finishedPreviews.delete(finishedPreviews.keys().next().value);
    return { ...state, finishedPreviews };
  }
  if (state.sealed) return state;
  if (update.type === "status") {
    if (TERMINAL_STATUSES.has(update.status)) return { ...retire(state), sealed: true };
    if (update.status === "waiting_confirmation") return { ...retire(state), awaitingStart: true };
    return state;
  }
  if (update.type === "event") {
    const streamId = item.stream_id || item.request_id;
    if (item.stage === "attachment" && TERMINAL_STATUSES.has(item.event)) return state;
    const terminalEvent = TERMINAL_STATUSES.has(item.event) || ["task_completed", "task_failed", "task_cancelled"].includes(item.event);
    if (terminalEvent && item.task_status && !TERMINAL_STATUSES.has(item.task_status)) return state;
    if (ACCEPTED_EVENTS.has(item.event) || terminalEvent) {
      return { ...retire(state), sealed: true };
    }
    if (item.event === "model_request_started") {
      if (!streamId || state.retiredStreams.has(streamId) || streamId === state.activeStreamId) return state;
      return { ...retire(state), activeStreamId: streamId, awaitingStart: false };
    }
    if (item.event === "model_response_received" && item.action !== "call_tool") {
      if (streamId && state.activeStreamId !== streamId) return state;
      return { ...state, receivedStreamId: streamId || state.activeStreamId,
        preview: state.preview ? { ...state.preview, state: "received" } : null };
    }
    if (CLEAR_EVENTS.has(item.event) || (item.event === "model_response_received" && item.action === "call_tool")) {
      if (item.event === "model_decision" && item.action !== "call_tool") return state;
      const next = retire(state, streamId);
      return { ...next, awaitingStart: next.preview ? state.awaitingStart : true };
    }
    return state;
  }
  if (update.type !== "response_preview") return state;
  const preview = update.preview;
  if (!validPreviewIdentity(preview) ||
      !(preview.state === "generating" || preview.state === "received" || FINISHED_PREVIEW_STATES.has(preview.state))) return state;
  if (state.awaitingStart || state.retiredStreams.has(preview.stream_id) ||
      (state.activeStreamId && state.activeStreamId !== preview.stream_id)) return state;
  if (state.preview && preview.revision <= state.preview.revision) return state;
  if (FINISHED_PREVIEW_STATES.has(preview.state)) {
    return { ...retire(state, preview.stream_id), preview: null, activeStreamId: null,
      awaitingStart: true, sealed: preview.state === "verified" };
  }
  if (typeof preview.text !== "string") return state;
  const received = preview.state === "received" || state.receivedStreamId === preview.stream_id;
  return { ...state, activeStreamId: preview.stream_id, receivedStreamId: received ? preview.stream_id : null,
    preview: boundedPreview({ ...preview, state: received ? "received" : "generating" }) };
}

function validPreviewIdentity(preview) {
  return preview && typeof preview.stream_id === "string" && preview.stream_id &&
    Number.isSafeInteger(preview.revision) && preview.revision >= 1;
}

function boundedPreview(preview) {
  return { ...preview, text: preview.text.slice(0, 65536),
    truncated: Boolean(preview.truncated || preview.text.length > 65536) };
}

export function isNearConversationBottom(element, margin = 80) {
  return element.scrollHeight - element.clientHeight - element.scrollTop <= margin;
}
