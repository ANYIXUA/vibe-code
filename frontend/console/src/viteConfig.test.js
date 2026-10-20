import assert from "node:assert/strict";
import { copyFileSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";
import { loadConfigFromFile } from "vite";

const consoleRoot = resolve(dirname(fileURLToPath(import.meta.url)), "..");

// 在隔离目录和环境中加载真实 Vite 配置，并注册测试清理。
async function configFor(t, { dotenv = "", processPort } = {}) {
  // 将测试目录放在 node_modules 下，使 Vite 能解析实际安装的插件。
  const fixture = mkdtempSync(join(consoleRoot, "node_modules", ".config-test-"));
  const fixtureConsole = join(fixture, "frontend", "console");
  mkdirSync(fixtureConsole, { recursive: true });
  writeFileSync(join(fixture, ".env"), dotenv);
  copyFileSync(join(consoleRoot, "vite.config.js"), join(fixtureConsole, "vite.config.js"));
  writeFileSync(join(fixture, "package.json"), '{"type":"module"}');
  const previous = process.env.API_PORT;
  if (processPort === undefined) delete process.env.API_PORT;
  else process.env.API_PORT = processPort;
  t.after(() => {
    if (previous === undefined) delete process.env.API_PORT;
    else process.env.API_PORT = previous;
    rmSync(fixture, { recursive: true, force: true });
  });
  const result = await loadConfigFromFile(
    { command: "serve", mode: "development" }, join(fixtureConsole, "vite.config.js"), fixtureConsole,
  );
  return result.config;
}

// 校验 HTTP、WebSocket 和指标代理共用预期的后端端口。
function assertTarget(config, port) {
  assert.equal(config.server.proxy["/api"].target, `http://127.0.0.1:${port}`);
  assert.equal(config.server.proxy["/api"].ws, true);
  const metrics = config.server.proxy["/metrics"];
  assert.equal(typeof metrics === "string" ? metrics : metrics.target, `http://127.0.0.1:${port}`);
  assert.equal(config.base, "/console/");
}

test("proxy defaults to API port 8000", async (t) => {
  assertTarget(await configFor(t), 8000);
});

test("HTTP, WebSocket and metrics proxy use the repository dotenv API port", async (t) => {
  const config = await configFor(t, { dotenv: "API_PORT=18001\nMODEL_API_KEY=private-backend-marker\n" });
  assertTarget(config, 18001);
  assert.equal(JSON.stringify(config).includes("private-backend-marker"), false);
  assert.equal(config.envDir, undefined, "backend dotenv must not become Vite's client envDir");
});

test("process API port overrides the repository dotenv", async (t) => {
  assertTarget(await configFor(t, { dotenv: "API_PORT=18001\n", processPort: "18002" }), 18002);
});
