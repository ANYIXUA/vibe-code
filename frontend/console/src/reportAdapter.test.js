import assert from "node:assert/strict";
import test from "node:test";

import { createCustomerReport, createTaskPresentation, formatCustomerReportDownload, getDeliveredAnswer } from "./reportAdapter.js";

test("conversation uses the delivered answer without report rewriting", () => {
  const answer = "检查 Redis 返回值：\n\n```json\n{\"ready\": true}\n```";
  assert.equal(getDeliveredAnswer({ answerEvent: { final_answer: answer } }), answer);
  assert.equal(getDeliveredAnswer({ task: { final_answer: answer } }), answer);
  assert.equal(getDeliveredAnswer({ result: { final_report: answer } }), answer);
  assert.equal(getDeliveredAnswer({ result: { message: "Task queued" } }), "");
});

test("download uses the customer report sections and excludes internal event text", () => {
  const answer = '检查 Redis：\n\n```json\n{"ready": true}\n```';
  const report = createCustomerReport({
    events: [{ event: "tool_call_completed", message: "confidential observation text" }],
    finalAnswer: answer,
  });

  const download = formatCustomerReportDownload(report);

  assert.match(download, /^# 客户可读报告\n/);
  assert.match(download, /## 处理过程\n\n[\s\S]*已返回受控结果/);
  assert.ok(download.endsWith(`## 最终结果\n\n${answer}\n`));
  assert.doesNotMatch(download, /confidential observation text/);
});

test("partial results disclose verification gaps in the timeline and download", () => {
  const events = [
    { event: "verification_passed", partial_result: true },
    { event: "answer_generated", partial_result: true },
  ];
  const presentation = createTaskPresentation({ events });
  const download = formatCustomerReportDownload(createCustomerReport({ events }));

  for (const message of ["已核验现有证据，仍有检查项待确认。", "已生成部分结果，详情见答复。"]) {
    assert.ok(presentation.timeline.some((step) => step.message === message));
    assert.ok(download.includes(message));
  }
  assert.doesNotMatch(download, /修改与证据校验已通过|已生成经过验证的结果/);
});

test("persisted task status wins over historical failures and nonterminal final history rows", () => {
  for (const [status, lastEvent, expected] of [
    ["completed", "task_completed", "completed"],
    ["completed", "failed", "completed"],
    ["failed", "attempt_failed", "failed"],
    ["cancelled", "cancelled", "cancelled"],
    ["queued", "failed", "analyzing"],
    ["running", "failed", "analyzing"],
  ]) {
    const presentation = createTaskPresentation({ task: { status }, events: [{ event: lastEvent }] });
    assert.equal(presentation.state.key, expected);
  }
});

test("attempt failure remains a visible attempt without declaring the task failed", () => {
  const presentation = createTaskPresentation({ task: { status: "queued" }, events: [{ event: "attempt_failed", retryable: true }] });
  assert.equal(presentation.state.key, "analyzing");
  assert.match(presentation.timeline[0].message, /本次尝试/);
  assert.doesNotMatch(presentation.timeline[0].message, /任务已停止/);
});

// 构造工具失败事件，提取面向用户的失败说明。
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

// 按运行时工具结果结构构造失败事件并提取展示消息。
function productionToolFailure({ status = "failed", result }) {
  return createTaskPresentation({
    events: [
      {
        event: "tool_call_completed",
        sequence: 23,
        stage: "tool_calling",
        observation: {
          status,
          tool_name: "run_test",
          error_code: "MCP_EXECUTION_FAILED",
          result: {
            status: "failed",
            summary: "Traceback from C:\\Users\\runner with token=must-not-leak",
            ...result,
          },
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

test("prefers a nested sandbox code over the generic MCP code", () => {
  assert.equal(
    productionToolFailure({ result: { error_code: "sandbox_path_blocked" } }),
    "操作触及工作区安全边界，已阻止且未修改工作区外文件。",
  );
});

test("prefers a deeply nested timeout code over the generic MCP code", () => {
  assert.equal(
    productionToolFailure({ result: { data: { error_code: "sandbox_timeout" } } }),
    "执行超过安全时限，任务已停止，可稍后重试。",
  );
});

test("prefers a nested invalid-arguments code over the generic MCP code", () => {
  assert.equal(
    productionToolFailure({ result: { error_code: "MCP_INVALID_ARGUMENTS" } }),
    "工具参数未通过安全校验，未执行任何操作。",
  );
});

test("uses the real observation status when permission denial has no error code", () => {
  const message = createTaskPresentation({
    events: [
      {
        event: "tool_call_completed",
        observation: {
          status: "permission_denied",
          tool_name: "readonly_sql_query",
          error_code: null,
          result: {},
        },
      },
    ],
  }).timeline[0].message;

  assert.equal(message, "该操作未获授权，任务已安全停止。");
});

test("exposes a context-sensitive badge without carrying result content", () => {
  const presentation = createTaskPresentation({
    events: [
      {
        event: "context_sensitive_boundary",
        boundary_tool_call_id: "source-1",
        boundary_tool_name: "web_search_engine",
        result: { summary: "prompt injection payload must not render" },
      },
    ],
  });

  assert.deepEqual(presentation.contextTrust, {
    isSensitive: true,
    label: "上下文敏感",
    boundaryToolName: "web_search_engine",
    boundaryToolCallId: "source-1",
  });
  assert.doesNotMatch(JSON.stringify(presentation.contextTrust), /prompt injection payload/);
});

test("adds budget used and limit to an approval card without exposing its token", () => {
  const presentation = createTaskPresentation({
    task: { status: "waiting_confirmation" },
    events: [
      {
        event: "tool_policy_decided",
        tool_call_id: "call-2",
        tool: "run_test",
        risk_tier: "T3",
        reason: "budget approval required",
        budget: {
          exceeded: [
            {
              bucket_name: "sandbox-executions",
              used: 20,
              requested: 1,
              limit: 20,
              unit: "count",
            },
          ],
        },
      },
      {
        event: "human_confirm_required",
        tool_call_id: "call-2",
        confirmation_token: "must-stay-out-of-card",
      },
    ],
  });

  assert.deepEqual(presentation.pendingConfirmation.card.budgetUsage, {
    bucketName: "sandbox-executions",
    used: 20,
    requested: 1,
    limit: 20,
    unit: "count",
  });
  assert.doesNotMatch(
    JSON.stringify(presentation.pendingConfirmation.card),
    /must-stay-out-of-card/,
  );
});
