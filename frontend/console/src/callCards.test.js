import assert from "node:assert/strict";
import test from "node:test";
import { createServer } from "vite";

// Static markup checks do not hydrate or run the card's layout effects.
process.env.NODE_ENV = "production";
const { createElement } = await import("react");
const { renderToStaticMarkup } = await import("react-dom/server");

// Node's test runner needs the same JSX transform as the console.
const server = await createServer({
  configFile: false, esbuild: { jsx: "automatic" },
  server: { middlewareMode: true, hmr: false, watch: null },
});
const cards = await server.ssrLoadModule("/src/CallCards.jsx").finally(() => server.close());

test("call details keep retries, first token and output limit together", () => {
  assert.equal(cards.buildCallDetails({
    attempt: 2, firstTokenLabel: "首 Token 1s", maxOutputTokens: 8192,
  }, false), "第 2 次尝试 · 首 Token 1s · 输出上限 8192 Token");
});

test("first attempt alone needs no details line", () => {
  assert.equal(cards.buildCallDetails({ attempt: 1 }, true), "");
});

test("only a running call shows its rounded-up time limit", () => {
  const call = { timeoutMs: 1501 };
  assert.equal(cards.buildCallDetails(call, true), "时限 2s");
  assert.equal(cards.buildCallDetails(call, false), "");
});

test("metadata and blank preview frames cannot open a call", () => {
  assert.equal(cards.isCallExpandable({ maxOutputTokens: 8192 }, null), false);
  assert.equal(cards.isCallExpandable({ summary: " " }, { text: "\n" }), false);
});

test("either a summary or preview text can open a call", () => {
  assert.equal(cards.isCallExpandable({ summary: "找到三处引用" }, null), true);
  assert.equal(cards.isCallExpandable({}, { text: "开始答复" }), true);
});

function renderCard(status, summary, livePreview) {
  return renderToStaticMarkup(createElement(cards.ConversationCallCards, {
    modelCalls: [{ id: "a", model: "model", status, maxOutputTokens: 8192, summary }],
    toolCalls: [], livePreview,
  }));
}

test("a metadata-only call has a visible limit without an interactive header or body", () => {
  const html = renderCard("running");
  assert.match(html, /输出上限 8192 Token/);
  assert.doesNotMatch(html, /<button|aria-expanded|aria-controls|disclosure-chevron|call-card-expansion/);
});

test("preview-only calls show metadata just once above the open preview", () => {
  const html = renderCard("streaming", "", { stream_id: "a", state: "generating", text: "预览内容" });
  assert.match(html, /aria-expanded="true"[^]*输出上限 8192 Token[^]*<\/button>[^]*预览内容/);
  assert.equal(html.match(/输出上限/g)?.length, 1);
});

test("a finished call with a summary starts collapsed and keeps details above it", () => {
  const html = renderCard("succeeded", "完成分析");
  assert.match(html, /aria-expanded="false"[^]*输出上限 8192 Token[^]*<\/button>[^]*完成分析/);
});
