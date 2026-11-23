import assert from "node:assert/strict";
import test from "node:test";
import { createResponsePreviewState, reduceResponsePreview, isNearConversationBottom } from "./responsePreview.js";

const snapshot = (stream = "s1", revision = 1, overrides = {}) => ({
  type: "response_preview", task_id: "task-1",
  preview: { stream_id: stream, revision, state: "generating", text: "真实\n```js\nconst a = 1;\n```",
    first_token_ms: 0, model: "actual-model", turn: 1, ...overrides },
});
const event = (name, extras = {}) => ({ type: "event", task_id: "task-1", event: { event: name, ...extras } });

test("cumulative snapshots replace immediately and ignore duplicate or older revisions", () => {
  let state = createResponsePreviewState("task-1");
  state = reduceResponsePreview(state, snapshot());
  assert.equal(state.preview.text, snapshot().preview.text);
  assert.equal(state.preview.first_token_ms, 0);
  assert.equal(reduceResponsePreview(state, snapshot("s1", 1, { text: "duplicate" })), state);
  state = reduceResponsePreview(state, snapshot("s1", 2, { text: "更多内容", state: "received" }));
  assert.equal(state.preview.text, "更多内容");
  assert.equal(reduceResponsePreview(state, snapshot("s1", 1)), state);
});

test("discard replay blocks unseen snapshots and rejected drafts never reappear", () => {
  let state = reduceResponsePreview(createResponsePreviewState("task-1"), event("model_response_discarded", { stream_id: "s1" }));
  state = reduceResponsePreview(state, snapshot());
  assert.equal(state.preview, null);
  state = reduceResponsePreview(state, event("model_request_started", { stream_id: "s2" }));
  state = reduceResponsePreview(state, snapshot("s2"));
  state = reduceResponsePreview(state, event("verification_failed"));
  assert.equal(state.preview, null);
  assert.equal(reduceResponsePreview(state, snapshot("s2", 80)).preview, null);
  state = reduceResponsePreview(state, event("model_request_started", { stream_id: "s3" }));
  state = reduceResponsePreview(state, snapshot("s3"));
  assert.equal(state.preview.stream_id, "s3");
  state = reduceResponsePreview(state, event("model_output_rejected"));
  assert.equal(reduceResponsePreview(state, snapshot("s3", 90)).preview, null);
});

test("new provider attempt retires old draft even if its snapshot arrives late", () => {
  let state = reduceResponsePreview(createResponsePreviewState("task-1"), event("model_request_started", { stream_id: "s1" }));
  state = reduceResponsePreview(state, event("model_request_started", { stream_id: "s2" }));
  assert.equal(reduceResponsePreview(state, snapshot()).preview, null);
  state = reduceResponsePreview(state, snapshot("s2"));
  assert.equal(state.preview.stream_id, "s2");
});

test("a finished preview stays attached to its call through another round and task completion", () => {
  const first = { ...snapshot("s1", 4, { state: "correcting", text: "第一轮草稿" }), type: "finished_response_preview" };
  let state = reduceResponsePreview(createResponsePreviewState("task-1"), snapshot());
  state = reduceResponsePreview(state, event("model_response_discarded", { stream_id: "s1" }));
  state = reduceResponsePreview(state, event("model_request_started", { stream_id: "s2" }));
  state = reduceResponsePreview(state, snapshot("s2"));
  state = reduceResponsePreview(state, first);
  assert.equal(state.preview.stream_id, "s2");
  assert.equal(state.finishedPreviews.get("s1").text, "第一轮草稿");
  assert.equal(reduceResponsePreview(state, first), state);

  state = reduceResponsePreview(state, { type: "status", task_id: "task-1", status: "completed" });
  assert.equal(state.preview, null);
  const second = { ...snapshot("s2", 5, { state: "verified", text: "第二轮答复" }), type: "finished_response_preview" };
  state = reduceResponsePreview(state, second);
  assert.equal(state.finishedPreviews.get("s1").text, "第一轮草稿");
  assert.equal(state.finishedPreviews.get("s2").text, "第二轮答复");
  const otherTask = createResponsePreviewState("task-2");
  assert.equal(reduceResponsePreview(otherTask, first), otherTask);
});

test("cancellation removes finished drafts and blocks in-flight previews", () => {
  const finished = { ...snapshot("s1", 4, { state: "correcting" }), type: "finished_response_preview" };
  for (const cancelled of [
    event("cancel_requested"),
    event("task_cancelled", { task_status: "cancelled" }),
    { type: "status", task_id: "task-1", status: "cancelled" },
  ]) {
    let state = reduceResponsePreview(createResponsePreviewState("task-1"), finished);
    state = reduceResponsePreview(state, event("verification_passed"));
    state = reduceResponsePreview(state, cancelled);
    assert.equal(state.finishedPreviews.size, 0);
    const late = { ...snapshot("s2", 8, { state: "verified" }), type: "finished_response_preview" };
    assert.equal(reduceResponsePreview(state, late), state);
    assert.equal(reduceResponsePreview(state, snapshot("s2", 9)), state);
  }
});

test("received lifecycle metadata prevents a delayed generating snapshot from downgrading verification", () => {
  let state = reduceResponsePreview(createResponsePreviewState("task-1"), event("model_request_started", { stream_id: "s1" }));
  state = reduceResponsePreview(state, event("model_response_received", { stream_id: "s1", action: "finish" }));
  state = reduceResponsePreview(state, snapshot("s1", 4));
  assert.equal(state.preview.state, "received");
  state = reduceResponsePreview(state, event("model_request_started", { stream_id: "s2" }));
  state = reduceResponsePreview(state, snapshot("s2"));
  assert.equal(state.preview.state, "generating");
});

test("terminal status and verified acceptance dominate any subsequent frames", () => {
  for (const update of [
    { type: "status", task_id: "task-1", status: "completed" },
    { type: "status", task_id: "task-1", status: "failed" },
    { type: "status", task_id: "task-1", status: "cancelled" },
    event("verification_passed"), event("answer_generated"), event("cancel_requested"),
  ]) {
    let state = reduceResponsePreview(createResponsePreviewState("task-1"), snapshot());
    state = reduceResponsePreview(state, update);
    assert.equal(state.preview, null);
    assert.equal(reduceResponsePreview(state, snapshot("late-stream", 20)).preview, null);
    assert.equal(reduceResponsePreview(state, event("model_request_started", { stream_id: "late-stream" })).preview, null);
  }
});

test("task switching rejects late frames and does not transfer draft state", () => {
  const state = createResponsePreviewState("task-2");
  assert.equal(reduceResponsePreview(state, snapshot()), state);
  assert.equal(reduceResponsePreview(state, event("verification_passed")), state);
  assert.equal(state.preview, null);
});

test("attachment preparation completion and historical failure do not seal a running task", () => {
  for (const item of [
    event("completed", { stage: "attachment" }),
    event("failed", { task_status: "running" }),
  ]) {
    let state = reduceResponsePreview(createResponsePreviewState("task-1"), item);
    state = reduceResponsePreview(state, event("model_request_started", { stream_id: "s1" }));
    state = reduceResponsePreview(state, snapshot());
    assert.equal(state.preview?.stream_id, "s1");
  }
});

test("correcting and interrupted snapshots clear text and retire their stream", () => {
  for (const kind of ["correcting", "interrupted", "verified"]) {
    let state = reduceResponsePreview(createResponsePreviewState("task-1"), snapshot());
    state = reduceResponsePreview(state, snapshot("s1", 2, { state: kind }));
    assert.equal(state.preview, null);
    assert.equal(reduceResponsePreview(state, snapshot("s1", 3)).preview, null);
  }
});

test("bottom-follow threshold pauses only beyond the visible bottom margin", () => {
  assert.equal(isNearConversationBottom({ scrollTop: 500, scrollHeight: 1000, clientHeight: 450 }), true);
  assert.equal(isNearConversationBottom({ scrollTop: 100, scrollHeight: 1000, clientHeight: 450 }), false);
  assert.equal(isNearConversationBottom({ scrollTop: 0, scrollHeight: 200, clientHeight: 450 }), true);
});
