import assert from "node:assert/strict";
import test from "node:test";
import {
  collapseAllCallCards, describeCall, isCallExpanded, toggleCallCard,
} from "./callCardExpansion.js";

const make = (kind, id, status) => describeCall(kind, { id, status });

test("运行中的卡片默认展开，已完成和等待确认的卡片默认收起", () => {
  assert.equal(isCallExpanded({}, make("model", "1", "running")), true);
  assert.equal(isCallExpanded({}, make("tool", "1", "streaming")), true);
  assert.equal(isCallExpanded({}, make("model", "2", "succeeded")), false);
  assert.equal(isCallExpanded({}, make("tool", "2", "waiting_confirmation")), false);
});

test("手动展开和收起都能立即反映在按钮状态判断中", () => {
  const card = make("tool", "2", "succeeded");
  const opened = toggleCallCard({}, card);
  assert.equal(isCallExpanded(opened, card), true);
  const closed = toggleCallCard(opened, card);
  assert.equal(isCallExpanded(closed, card), false);
});

test("折叠全部包括正在运行的卡片和手动展开的已完成卡片", () => {
  const running = make("model", "1", "running");
  const finished = make("tool", "1", "succeeded");
  const before = toggleCallCard({}, finished);
  const after = collapseAllCallCards(before, [running, finished]);
  assert.equal(isCallExpanded(after, running), false);
  assert.equal(isCallExpanded(after, finished), false);
  assert.equal([running, finished].some((item) => isCallExpanded(after, item)), false);
});

test("折叠后新出现的运行中调用仍默认展开", () => {
  const running = make("model", "1", "running");
  const after = collapseAllCallCards({}, [running]);
  const newlyRunning = make("model", "2", "running");
  assert.equal(isCallExpanded(after, running), false);
  assert.equal(isCallExpanded(after, newlyRunning), true);
});

test("运行结束后不复用旧阶段的展开设置，模型与工具 ID 不冲突", () => {
  const running = make("model", "1", "running");
  const current = toggleCallCard({}, running);
  assert.equal(isCallExpanded(current, running), false);
  const finished = make("model", "1", "succeeded");
  assert.equal(isCallExpanded(current, finished), false);
  const reopened = toggleCallCard(current, finished);
  assert.equal(isCallExpanded(reopened, finished), true);
  assert.equal(isCallExpanded(reopened, make("tool", "1", "succeeded")), false);
});
