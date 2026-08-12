import assert from "node:assert/strict";
import test from "node:test";

import { createWebSocketTaskStream } from "./websocketTaskStream.js";

class FakeWebSocket {
  constructor(url) {
    this.url = url;
    this.listeners = new Map();
    this.sent = [];
    this.closed = [];
  }

  addEventListener(type, listener) {
    const listeners = this.listeners.get(type) || [];
    listeners.push(listener);
    this.listeners.set(type, listeners);
  }

  emit(type, payload = {}) {
    for (const listener of this.listeners.get(type) || []) {
      listener(payload);
    }
  }

  send(payload) {
    this.sent.push(payload);
  }

  close(code, reason) {
    this.closed.push({ code, reason });
  }
}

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

function message(socket, payload) {
  socket.emit("message", { data: JSON.stringify(payload) });
}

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
