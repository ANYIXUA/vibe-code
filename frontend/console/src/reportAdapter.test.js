import assert from "node:assert/strict";
import test from "node:test";

import { createTaskPresentation } from "./reportAdapter.js";

function toolFailure(summary) {
  return createTaskPresentation({
    events: [
      {
        event: "tool_call_completed",
        sequence: 22,
        stage: "tool_calling",
        observation: {
          status: "failed",
          tool_name: "view_source_code",
          error_code: "MCP_EXECUTION_FAILED",
          result: { summary },
        },
      },
    ],
  }).timeline[0].message;
}

test("explains a missing source path without calling it a policy failure", () => {
  assert.equal(
    toolFailure("file_path does not exist: app/routers/codeagent.py"),
    "请求的源码路径不存在，该次读取未修改任何文件。",
  );
});

test("uses a safe generic message for other MCP execution failures", () => {
  assert.equal(
    toolFailure("upstream process returned no result"),
    "工具未能返回结果，请查看该步骤的公开错误摘要。",
  );
});
