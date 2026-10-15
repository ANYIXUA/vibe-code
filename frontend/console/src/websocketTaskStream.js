import { responseError } from "./apiErrors.js";

const DEFAULT_RECONNECT_DELAYS = [250, 500, 1000, 2000, 4000];

function asError(value, fallback) {
  if (value instanceof Error) {
    return value;
  }
  return new Error(String(value || fallback));
}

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

  function closeSocket(code, reason) {
    if (socket) {
      socket.close(code, reason);
    }
  }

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
    getLastSequence() {
      return lastSequence;
    },
  };

  connect();
  return controller;
}
