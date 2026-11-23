import assert from "node:assert/strict";
import test from "node:test";

import { createWebSocketTaskStream } from "./websocketTaskStream.js";
import { createTaskPresentation } from "./reportAdapter.js";

class FakeWebSocket {
  // 保存连接地址，并初始化监听器与收发记录。
  constructor(url) {
    this.url = url;
    this.listeners = new Map();
    this.sent = [];
    this.closed = [];
  }

  // 按事件类型保存监听器，模拟浏览器连接的订阅接口。
  addEventListener(type, listener) {
    const listeners = this.listeners.get(type) || [];
    listeners.push(listener);
    this.listeners.set(type, listeners);
  }

  // 同步触发指定类型的所有模拟监听器。
  emit(type, payload = {}) {
    for (const listener of this.listeners.get(type) || []) {
      listener(payload);
    }
  }

  // 记录客户端发送的数据，供断言认证等协议行为。
  send(payload) {
    this.sent.push(payload);
  }

  // 记录关闭码和原因，避免测试建立真实连接。
  close(code, reason) {
    this.closed.push({ code, reason });
  }
}

// 注入可控连接、定时器和事件收集器，构造事件流测试环境。
function makeHarness(overrides = {}) {
  const sockets = [];
  const scheduled = [];
  const events = [];
  const reconnects = [];
  const errors = [];
  const ends = [];
  const stream = createWebSocketTaskStream({
    taskId: "task-1",
    token: "jwt-token",
    afterSequence: 3,
    buildUrl: (path) => `ws://example.test${path}`,
    websocketFactory: (url) => {
      const socket = new FakeWebSocket(url);
      sockets.push(socket);
      return socket;
    },
    schedule: (callback, delay) => {
      const job = { callback, delay, cancelled: false };
      scheduled.push(job);
      return job;
    },
    cancelSchedule: (job) => {
      job.cancelled = true;
    },
    onTaskEvent: (event) => events.push(event),
    onReconnect: (details) => reconnects.push(details),
    onError: (error) => errors.push(error),
    onEnd: (message) => ends.push(message),
    ...overrides,
  });
  return { stream, sockets, scheduled, events, reconnects, errors, ends };
}

// 向模拟连接发送按实际协议序列化的消息。
function message(socket, payload) {
  socket.emit("message", { data: JSON.stringify(payload) });
}

test("response previews use a separate callback without advancing the durable cursor", () => {
  const previews = [];
  const harness = makeHarness({ onResponsePreview: (frame) => previews.push(frame) });
  const frame = { type: "response_preview", task_id: "task-1", sequence: 900,
    preview: { stream_id: "attempt-1", revision: 3, state: "generating", text: "真实内容" } };
  const finishedFrame = { ...frame, type: "finished_response_preview",
    preview: { ...frame.preview, revision: 4, state: "correcting" } };
  message(harness.sockets[0], frame);
  message(harness.sockets[0], { ...frame, task_id: "other-task" });
  message(harness.sockets[0], finishedFrame);
  assert.deepEqual(previews, [frame, finishedFrame]);
  assert.equal(harness.stream.getLastSequence(), 3);
  assert.deepEqual(harness.events, []);
  harness.sockets[0].emit("close", { code: 1006 });
  harness.scheduled[0].callback();
  assert.match(harness.sockets[1].url, /after_sequence=3$/);
  message(harness.sockets[0], frame);
  assert.equal(previews.length, 2);
  harness.stream.cancel();
  message(harness.sockets[1], frame);
  assert.equal(previews.length, 2);
});

test("retry history and reconnect project the current task outcome instead of an old failure", () => {
  let task = { status: "queued" };
  let streamState;
  const events = [];
  const harness = makeHarness({
    afterSequence: 0,
    onTaskEvent: (event) => events.push(event),
    onTaskState: (update) => {
      task = { ...task, status: update.status };
      streamState = update.streamState;
    },
  });
  const first = harness.sockets[0];
  message(first, { type: "task_event", sequence: 3, task_status: "queued", event: { event: "failed" } });
  assert.notEqual(createTaskPresentation({ task, events }).state.key, "failed");
  first.emit("close", { code: 1006 });
  harness.scheduled[0].callback();
  const second = harness.sockets[1];
  assert.match(second.url, /after_sequence=3$/);
  message(second, { type: "task_event", sequence: 4, task_status: "completed", event: { event: "task_queued" } });
  message(second, { type: "task_event", sequence: 5, task_status: "completed", event: { event: "completed", result: { final_report: "recovered" } } });
  message(second, { type: "task_event", sequence: 6, task_status: "completed", event: { event: "task_completed" } });
  message(second, { type: "stream_end", last_sequence: 6, task_status: "completed" });
  assert.equal(task.status, "completed");
  assert.deepEqual(streamState, { text: "Completed", state: "ok" });
  assert.equal(createTaskPresentation({ task, events }).state.key, "completed");
  assert.equal(events.length, 4);
});

test("historical confirmation does not pause a task that has already continued", () => {
  const harness = makeHarness({ onTaskEvent: () => "pause" });
  const socket = harness.sockets[0];
  message(socket, { type: "task_event", sequence: 4, task_status: "completed", event: { event: "human_confirm_required" } });
  message(socket, { type: "stream_end", last_sequence: 5, task_status: "completed" });
  assert.equal(socket.closed.length, 0);
  assert.equal(harness.ends.length, 1);
});

test("second approval drains the first approval history before pausing", () => {
  const received = [];
  const states = [];
  const harness = makeHarness({
    afterSequence: 0,
    onTaskEvent: (event) => {
      received.push(event);
      return event.event === "human_confirm_required" ? "pause" : "continue";
    },
    onTaskState: (update) => states.push(update),
  });
  const socket = harness.sockets[0];
  for (const [sequence, event, token] of [
    [1, "human_confirm_required", "old-token"],
    [2, "confirmation_approved", "old-token"],
    [3, "human_confirm_required", "current-token"],
  ]) {
    message(socket, { type: "task_event", sequence, task_status: "waiting_confirmation",
      event: { event, confirmation_token: token } });
  }
  assert.equal(received.length, 3);
  assert.equal(received.at(-1).confirmation_token, "current-token");
  assert.equal(socket.closed.length, 0);
  assert.notEqual(states.at(-1).streamState.state, "waiting");
  message(socket, { type: "stream_paused", task_status: "waiting_confirmation", last_sequence: 3 });
  assert.equal(states.at(-1).streamState.state, "waiting");
  socket.emit("close", { code: 1000 });
  assert.equal(harness.ends.length, 1);
  assert.equal(harness.scheduled.length, 0);
});

test("stream end sets the terminal UI status when all events were consumed before reconnect", () => {
  for (const [status, state] of [["completed", "ok"], ["failed", "error"], ["cancelled", "ok"]]) {
    const updates = [];
    const harness = makeHarness({ onTaskState: (update) => updates.push(update) });
    message(harness.sockets[0], { type: "stream_end", last_sequence: 3, task_status: status });
    assert.equal(updates.at(-1)?.status, status);
    assert.equal(updates.at(-1)?.streamState.state, state);
  }
});

test("cancellation intent stays running until cancelled is committed", () => {
  const updates = [];
  const harness = makeHarness({ onTaskState: (update) => updates.push(update) });
  message(harness.sockets[0], { type: "task_event", sequence: 4, task_status: "running", event: { event: "cancel_requested" } });
  assert.equal(updates.at(-1)?.status, "running");
  assert.deepEqual(updates.at(-1)?.streamState, { text: "Cancelling", state: "running" });
  assert.equal(harness.ends.length, 0);
  message(harness.sockets[0], { type: "stream_end", last_sequence: 5, task_status: "cancelled" });
  assert.equal(updates.at(-1)?.status, "cancelled");
});

test("reconnects an incomplete normal close from the highest received sequence and suppresses duplicates", () => {
  const harness = makeHarness();
  const first = harness.sockets[0];

  first.emit("open");
  assert.deepEqual(JSON.parse(first.sent[0]), { type: "authenticate", token: "jwt-token" });
  message(first, { type: "task_event", sequence: 4, event: { sequence: 4, event: "progress" } });
  message(first, { type: "task_event", sequence: 4, event: { sequence: 4, event: "progress" } });
  first.emit("close", { code: 1000 });

  assert.equal(harness.events.length, 1);
  assert.deepEqual(harness.reconnects, [{ attempt: 1, delay: 250, afterSequence: 4 }]);
  assert.equal(harness.scheduled[0].delay, 250);

  harness.scheduled[0].callback();
  const second = harness.sockets[1];
  assert.match(second.url, /events\/ws\?after_sequence=4$/);
  second.emit("open");
  message(second, { type: "stream_end", task_id: "task-1", last_sequence: 4 });
  second.emit("close", { code: 1000 });

  assert.equal(harness.ends.length, 1);
  assert.equal(harness.scheduled.length, 1);
  assert.equal(harness.errors.length, 0);
});

test("stops after the bounded reconnect budget is exhausted", () => {
  const harness = makeHarness({ reconnectDelays: [10, 20] });

  harness.sockets[0].emit("close", { code: 1006 });
  harness.scheduled[0].callback();
  harness.sockets[1].emit("close", { code: 1006 });
  harness.scheduled[1].callback();
  harness.sockets[2].emit("close", { code: 1006 });

  assert.deepEqual(
    harness.reconnects.map(({ attempt, delay }) => ({ attempt, delay })),
    [
      { attempt: 1, delay: 10 },
      { attempt: 2, delay: 20 },
    ],
  );
  assert.equal(harness.errors.length, 1);
  assert.match(harness.errors[0].message, /closed \(1006\)/);
});

test("uses only canonical server error frames and falls back safely for malformed errors", () => {
  const canonical = makeHarness();
  message(canonical.sockets[0], {
    type: "error",
    error: { code: "TASK_NOT_FOUND", message: "Task not found." },
  });
  assert.equal(canonical.errors[0].code, "TASK_NOT_FOUND");
  assert.equal(canonical.errors[0].message, "Task not found.");

  const malformed = makeHarness();
  message(malformed.sockets[0], {
    type: "error",
    error: { code: "bad-code", message: "database secret" },
  });
  assert.equal(malformed.errors[0].code, "WEBSOCKET_ERROR");
  assert.equal(malformed.errors[0].message, "WebSocket server rejected the event stream.");
});

test("retries a safe internal server error after its 1011 close", () => {
  const harness = makeHarness({ reconnectDelays: [25] });
  const first = harness.sockets[0];

  message(first, {
    type: "error",
    error: { code: "INTERNAL_ERROR", message: "The task event stream failed." },
  });
  first.emit("close", { code: 1011 });

  assert.equal(harness.errors.length, 0);
  assert.deepEqual(harness.reconnects, [{ attempt: 1, delay: 25, afterSequence: 3 }]);
});

test("ready frames do not reset the bounded retry budget without event progress", () => {
  const harness = makeHarness({ reconnectDelays: [10] });

  message(harness.sockets[0], { type: "ready" });
  harness.sockets[0].emit("close", { code: 1006 });
  harness.scheduled[0].callback();
  message(harness.sockets[1], { type: "ready" });
  harness.sockets[1].emit("close", { code: 1006 });

  assert.equal(harness.sockets.length, 2);
  assert.equal(harness.scheduled.length, 1);
  assert.equal(harness.errors.length, 1);
  assert.match(harness.errors[0].message, /closed \(1006\)/);
});
