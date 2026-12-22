import assert from "node:assert/strict";
import test from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";

const server = await createServer({
  configFile: false, esbuild: { jsx: "automatic" },
  server: { middlewareMode: true, hmr: false, watch: null },
});
const app = await server.ssrLoadModule("/src/App.jsx").finally(() => server.close());

test("only an in-flight summary disables the button", () => {
  assert.equal(app.summaryButtonState("idle").disabled, false);
  assert.equal(app.summaryButtonState("loading").disabled, true);
  assert.equal(app.summaryButtonState("success").disabled, false);
});

test("failure allows retry and offers the original report until retry starts", () => {
  const failed = app.summaryButtonState("error");
  assert.equal(failed.disabled, false);
  assert.equal(failed.showFallback, true);
  for (const state of ["idle", "loading", "success"]) {
    assert.equal(app.summaryButtonState(state).showFallback, false);
  }
});

test("the initial report action is a summary button without a raw download link", () => {
  const html = renderToStaticMarkup(createElement(app.ReportDownloadButton, {
    taskId: "task-1", report: { text: "原始报告" },
  }));
  assert.match(html, /<button[^>]*>[^]*AI 总结并下载[^]*<\/button>/);
  assert.doesNotMatch(html, /<a |原始报告/);
});

test("summary submits only the task ID and produces a named Markdown file", async () => {
  const file = await app.requestSummaryFile(async (path, options) => {
    assert.equal(path, "/api/v1/code-agent/tasks/task-1/summary");
    assert.equal(options.method, "POST");
    assert.equal(options.body, undefined);
    return { task_id: "task-1", markdown: "# 排查\n\n## 任务概述\n\n定位超时" };
  }, "task-1");
  assert.equal(file.name, "CodeAgent-总结-task-1.md");
  assert.match(file.type, /^text\/markdown/);
  assert.equal(await file.text(), "# 排查\n\n## 任务概述\n\n定位超时");
});

test("a missing, blank or unrelated summary never produces a file", async () => {
  for (const body of [{}, { task_id: "a", markdown: " " }, { task_id: "b", markdown: "# 错误任务" }]) {
    await assert.rejects(app.requestSummaryFile(async () => body, "a"));
  }
});
