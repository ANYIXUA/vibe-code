import { responseError } from "./apiErrors.js";

const DEFAULT_RECONNECT_DELAYS = [250, 500, 1000, 2000, 4000];

// 保留已有异常对象，或将其他错误值转换为异常。
function asError(value, fallback) {
  if (value instanceof Error) {
    return value;
  }
  return new Error(String(value || fallback));
}

// 创建支持认证、事件续传、去重和有限重连的任务流。
export function createWebSocketTaskStream({
  taskId,
  token,
  afterSequence = 0,
  buildUrl,
  websocketFactory = (url) => new WebSocket(url),
  reconnectDelays = DEFAULT_RECONNECT_DELAYS,
  schedule = (callback, delay) => setTimeout(callback, delay),
  cancelSchedule = (timer) => clearTimeout(timer),
  onReady = () => {},
  onTaskEvent = () => "continue",
  onResponsePreview = () => {},
  onTaskState = () => {},
  onReconnect = () => {},
  onError = () => {},
  onEnd = () => {},
}) {
  let socket = null;
  let reconnectTimer = null;
  let reconnectAttempt = 0;
  let lastSequence = Math.max(0, Number(afterSequence) || 0);
  let stopped = false;
  let streamEnded = false;
  let terminalError = null;
  const deliveredSequences = new Set();

  // 将服务端任务状态映射为界面状态，兼顾历史同步与取消过程。
  function projectTaskState(status, eventName) {
    const states = {
      queued: { text: "Queued", state: "running" },
      running: { text: "Running", state: "running" },
      waiting_confirmation: eventName === "stream_paused"
        ? { text: "等待确认", state: "waiting" }
        : { text: "Syncing history", state: "running" },
      completed: { text: "Completed", state: "ok" },
      failed: { text: "Failed", state: "error" },
      cancelled: { text: "Cancelled", state: "ok" },
    };
    if (!states[status]) return;
    onTaskState({ status, streamState: eventName === "cancel_requested" && status === "running"
      ? { text: "Cancelling", state: "running" } : states[status] });
  }

  // 关闭当前连接，并保留关闭原因。
  function closeSocket(code, reason) {
    if (socket) {
      socket.close(code, reason);
    }
  }

  // 终止事件流和待执行重连，再向调用方报告最终错误。
  function stopWithError(error) {
    if (stopped) {
      return;
    }
    stopped = true;
    terminalError = asError(error, "WebSocket connection failed.");
    if (reconnectTimer) {
      cancelSchedule(reconnectTimer);
      reconnectTimer = null;
    }
    onError(terminalError);
  }

  // 按预设延迟安排重连，超过重试次数后终止事件流。
  function scheduleReconnect(closeCode) {
    if (stopped || streamEnded || reconnectTimer) {
      return;
    }
    if (reconnectAttempt >= reconnectDelays.length) {
      stopWithError(
        terminalError || new Error(`WebSocket connection closed (${closeCode}).`),
      );
      return;
    }
    const delay = reconnectDelays[reconnectAttempt];
    reconnectAttempt += 1;
    onReconnect({ attempt: reconnectAttempt, delay, afterSequence: lastSequence });
    reconnectTimer = schedule(() => {
      reconnectTimer = null;
      connect();
    }, delay);
  }

  // 从最后已接收序号建立连接，并注册认证和消息处理回调。
  function connect() {
    if (stopped || streamEnded) {
      return;
    }
    const suffix = lastSequence ? `?after_sequence=${lastSequence}` : "";
    const nextSocket = websocketFactory(
      buildUrl(`/api/v1/code-agent/tasks/${taskId}/events/ws${suffix}`),
    );
    socket = nextSocket;
    terminalError = null;

    nextSocket.addEventListener("open", () => {
      if (socket !== nextSocket || stopped) {
        nextSocket.close(1000, "superseded");
        return;
      }
      // 连接建立后先通过协议消息认证，避免令牌进入地址。
      nextSocket.send(JSON.stringify({ type: "authenticate", token }));
    });
    nextSocket.addEventListener("message", (messageEvent) => {
      if (socket !== nextSocket || stopped) {
        return;
      }
      let message;
      try {
        message = JSON.parse(messageEvent.data);
      } catch {
        stopWithError(new Error("WebSocket server returned an invalid message."));
        nextSocket.close(1002, "invalid_json");
        return;
      }
      if (message.type === "ready") {
        onReady(message);
        return;
      }
      if (message.type === "response_preview" || message.type === "finished_response_preview") {
        // Preview revisions are transient and must never move the durable replay cursor.
        if (message.task_id === taskId && message.preview) onResponsePreview(message);
        return;
      }
      if (message.type === "error") {
        const error = responseError(
          { error: message.error },
          0,
          "WebSocket server rejected the event stream.",
        );
        if (error.code === "INTERNAL_ERROR") {
          terminalError = error;
          return;
        }
        stopWithError(error);
        nextSocket.close(1008, "server_error");
        return;
      }
      if (message.type === "task_event") {
        const payload = message.event || {};
        if (message.task_status) payload.task_status = message.task_status;
        const sequence = Number(message.sequence ?? payload.sequence) || 0;
        if (sequence > 0) {
          lastSequence = Math.max(lastSequence, sequence);
          // 历史回放和重连可能重复发送事件，已投递序号只处理一次。
          if (deliveredSequences.has(sequence)) {
            return;
          }
          deliveredSequences.add(sequence);
          payload.sequence ??= sequence;
          reconnectAttempt = 0;
          terminalError = null;
        }
        projectTaskState(message.task_status, payload.event);
        if (onTaskEvent(payload) === "pause" && !message.task_status) {
          stopped = true;
          nextSocket.close(1000, "waiting_confirmation");
        }
        return;
      }
      if (message.type === "stream_end" || message.type === "stream_paused") {
        projectTaskState(message.task_status, message.type);
        streamEnded = true;
        stopped = true;
        if (reconnectTimer) {
          cancelSchedule(reconnectTimer);
          reconnectTimer = null;
        }
        onEnd(message);
      }
    });
    nextSocket.addEventListener("error", () => {
      terminalError ||= new Error("WebSocket connection failed.");
    });
    nextSocket.addEventListener("close", (closeEvent) => {
      if (socket !== nextSocket || stopped || streamEnded) {
        return;
      }
      scheduleReconnect(closeEvent.code);
    });
  }

  const controller = {
    // 主动停止事件流，同时清理重连定时器和连接。
    cancel(reason = "client_cancelled") {
      if (stopped) {
        return;
      }
      stopped = true;
      if (reconnectTimer) {
        cancelSchedule(reconnectTimer);
        reconnectTimer = null;
      }
      closeSocket(1000, reason);
    },
    // 返回最后接收的事件序号，供调用方继续回放。
    getLastSequence() {
      return lastSequence;
    },
  };

  // 创建控制器时立即连接，后续连接由重连调度器驱动。
  connect();
  return controller;
}
