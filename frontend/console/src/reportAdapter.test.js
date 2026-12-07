import assert from "node:assert/strict";
import test from "node:test";

import { createCustomerReport, createTaskPresentation, formatCustomerReportDownload } from "./reportAdapter.js";

test("a direct answer and a blocked verification explain their own outcomes", () => {
  const direct = createTaskPresentation({ task: { status: "completed" },
    events: [{ event: "answer_generated", completion_outcome: "direct" }] });
  assert.equal(direct.timeline[0].message, "已生成答复。");
  const blocked = createTaskPresentation({ task: { status: "failed" }, events: [
    { event: "verification_failed", turn: 1, correction_scheduled: true },
    { event: "verification_failed", turn: 2, correction_scheduled: false,
      verification: { reason_codes: ["UNVERIFIED_TEST_CLAIM"], missing_evidence: ["PRIVATE"] } },
    { event: "attempt_failed", stop_reason: "verifier_correction_exhausted" },
    { event: "task_failed" },
  ] });
  assert.match(blocked.failureMessage, /测试.*通过/);
  assert.doesNotMatch(blocked.failureMessage, /PRIVATE/);
});


test("attachment preparation uses the actual flat event contract and bounded result summary", () => {
  const events = [
    { event: "tool_call_started", stage: "tool_calling", tool_name: "parse_attachment_file", tool_call_id: "attachment-parse-root" },
    { event: "tool_call_completed", stage: "tool_calling", tool_name: "parse_attachment_file", tool_call_id: "attachment-parse-root",
      status: "succeeded", result_summary: { characters: 423, entry_count: 1, text: "private attachment body" } },
  ];
  const calls = createTaskPresentation({ task: { status: "running" }, events }).toolCalls;
  assert.equal(calls.length, 1);
  assert.equal(calls[0].toolName, "parse_attachment_file");
  assert.equal(calls[0].status, "succeeded");
  assert.match(calls[0].summary, /解析字符 423/);
  assert.doesNotMatch(JSON.stringify(calls), /private attachment body/);
});

test("tool result cards use bounded public summaries and real numeric facts only", () => {
  const events = [
    { event: "model_decision", tool_call: { name: "proposed_tool" } },
    { event: "tool_policy_decided", tool_call_id: "policy-only", tool: "proposed_tool", permission_action: "allow" },
    { event: "tool_call_started", tool: "run_test", tool_call_id: "test-1" },
    { event: "tool_call_completed", observation: { tool_name: "run_test", tool_call_id: "test-1", status: "succeeded",
      public_summary: "通过 12 项检查", result: { summary: "raw secret", data: { token: "raw-token", tests_passed: 12 } } } },
    { event: "tool_call_completed", observation: { tool_name: "run_build", tool_call_id: "build-1", status: "succeeded",
      result: { exit_code: 0, data: { tests_failed: 0, secret_count: 500, stdout: "private output" } } } },
  ];
  const calls = createTaskPresentation({ events }).toolCalls;
  assert.equal(calls.length, 2);
  assert.equal(calls[0].summary, "通过 12 项检查");
  assert.match(calls[1].summary, /退出码 0/);
  assert.match(calls[1].summary, /失败 0/);
  assert.doesNotMatch(JSON.stringify(calls), /raw secret|raw-token|private output|secret_count|proposed_tool/);
});

test("repository cards show identity, actual lines and incomplete state", () => {
  const result = { repository_id: "repo-a", repository_url: "https://github.com/org/a",
    file_path: "README.md", line_start: 1, line_end: 12, content_truncated: true,
    lines: [{ line_number: 1, text: "private source" }] };
  const calls = createTaskPresentation({ events: [{ event: "tool_call_completed", observation: {
    tool_name: "view_source_code", tool_call_id: "read-1", status: "succeeded", result,
  } }] }).toolCalls;
  assert.match(calls[0].summary, /org\/a.*README.md.*1–12 行.*截断/);
  assert.doesNotMatch(calls[0].summary, /private source/);
});

test("model calls are visible before the first token and keep separate attempt timings", () => {
  const events = [{ event: "model_request_started", stream_id: "s1", model: "actual-model",
    turn: 1, attempt: 1, timeout_ms: 20000, max_output_tokens: 4096 }];
  const task = { status: "running" };
  let presentation = createTaskPresentation({ events, task });
  assert.equal(presentation.modelCalls[0].statusLabel, "等待首字");
  assert.equal(presentation.modelCalls[0].timeoutMs, 20000);
  assert.equal(presentation.modelCalls[0].maxOutputTokens, 4096);
  assert.equal(presentation.hasActiveCall, true);
  assert.equal(presentation.toolCalls.length, 0);
  assert.match(presentation.timeline[0].message, /等待首字/);

  const responsePreview = { stream_id: "s1", text: "未核验草稿", state: "generating", first_token_ms: 0 };
  presentation = createTaskPresentation({ events, task, responsePreview });
  assert.equal(presentation.modelCalls[0].firstTokenLabel, "首字 0.0s");
  assert.equal(presentation.modelCalls[0].statusLabel, "接收答复中");
  assert.doesNotMatch(JSON.stringify(presentation.modelCalls), /未核验草稿/);

  events.push(
    { event: "model_response_error", stream_id: "s1", error_code: "model_deadline_exceeded", elapsed_ms: 20000 },
    { event: "model_request_started", stream_id: "s2", model: "actual-model", turn: 1, attempt: 2 },
    { event: "model_response_received", stream_id: "s2", action: "call_tool", elapsed_ms: 250 },
    { event: "model_response_discarded", stream_id: "s2", state: "interrupted" },
  );
  presentation = createTaskPresentation({ events, task });
  assert.equal(presentation.modelCalls[0].statusLabel, "超时");
  assert.equal(presentation.modelCalls[0].elapsedMs, 20000);
  assert.equal(presentation.modelCalls[1].statusLabel, "已请求工具");
  assert.equal(presentation.modelCalls[1].firstTokenLabel, "");
  assert.equal(presentation.toolCalls.length, 0);
  assert.equal(presentation.hasActiveCall, false);
});

test("tool duration on approval resume starts at execution and excludes approval wait", () => {
  const call = { tool_call_id: "call-1", tool: "apply_patch" };
  const events = [
    { ...call, event: "tool_call_started", created_at: "2026-11-20T12:00:00Z" },
    { ...call, event: "tool_call_completed", status: "waiting_confirmation", created_at: "2026-11-20T12:00:01Z" },
  ];
  let presentation = createTaskPresentation({ events, task: { status: "waiting_confirmation" } });
  assert.equal(presentation.toolCalls[0].elapsedMs, undefined);
  events.push(
    { ...call, event: "tool_call_started", created_at: "2026-11-20T12:04:59Z" },
    { ...call, event: "tool_execution_claimed", created_at: "2026-11-20T12:05:00Z" },
    { ...call, event: "tool_call_completed", status: "succeeded", created_at: "2026-11-20T12:05:01Z" },
  );
  presentation = createTaskPresentation({ events, task: { status: "running" } });
  assert.equal(presentation.toolCalls[0].elapsedMs, 1000);
});

test("historical timeouts use the actual attempt failure code", () => {
  const events = [
    { event: "model_request_started", stream_id: "s1", model: "actual-model", turn: 1 },
    { event: "model_response_discarded", stream_id: "s1", state: "interrupted", elapsed_ms: 20004 },
    { event: "attempt_failed", stage: "agent_runtime", model_error: { code: "model_deadline_exceeded" } },
    { event: "failed", stage: "task_state" },
  ];
  const presentation = createTaskPresentation({ events, task: { status: "failed" } });
  assert.equal(presentation.modelCalls[0].statusLabel, "超时");
  assert.match(presentation.failureMessage, /模型请求超时/);
});

test("response size failures identify the receiver limit", () => {
  const events = [
    { event: "model_response_error", error_code: "model_response_too_large" },
    { event: "attempt_failed", model_error: { code: "model_response_too_large" } },
    { event: "failed", stage: "task_state" },
  ];
  const presentation = createTaskPresentation({ events, task: { status: "failed" } });
  assert.match(presentation.timeline[0].message, /超过接收大小上限/);
  assert.match(presentation.failureMessage, /超过接收大小上限/);
});

test("agent activity follows actual tools through checkpoint noise and repeated delivery", () => {
  const started = { event: "tool_call_started", sequence: 3, turn: 2, tool_call_id: "call-1", tool: "search_code" };
  const events = [
    { event: "dynamic_loop_started", max_turns: 100 },
    { event: "model_decision", action: "call_tool", turn: 2, tool_call: { name: "never_render", arguments: { token: "secret" } } },
    started,
    started,
    { event: "tool_execution_claimed", tool_call_id: "call-1" },
    { event: "checkpoint_saved" },
  ];
  let presentation = createTaskPresentation({ task: { status: "running" }, events });
  assert.equal(presentation.toolCalls.length, 1);
  assert.equal(presentation.toolCalls[0].toolName, "search_code");
  assert.equal(presentation.toolCalls[0].status, "running");
  assert.equal(presentation.activityMessage, "正在调用 search_code");
  assert.doesNotMatch(JSON.stringify(presentation.toolCalls), /never_render|secret|arguments/);

  events.push({ event: "tool_call_completed", sequence: 6, turn: 2, observation: {
    tool_call_id: "call-1", tool_name: "search_code", status: "succeeded", result: { secret: "private-result" },
  } });
  events.push({ event: "checkpoint_saved" });
  presentation = createTaskPresentation({ task: { status: "running" }, events });
  assert.equal(presentation.toolCalls[0].status, "succeeded");
  assert.equal(presentation.activityMessage, "search_code 已返回，正在整理结果");
  assert.equal(presentation.round, 2);
  assert.doesNotMatch(JSON.stringify(presentation.toolCalls), /private-result/);
});

test("actual tool cards track approvals, distinct calls and terminal interruptions", () => {
  const events = [
    { event: "tool_call_started", turn: 1, tool_call_id: "call-1", tool: "apply_patch" },
    { event: "tool_policy_decided", tool_call_id: "call-1", tool: "apply_patch", permission_action: "ask" },
    { event: "tool_call_completed", observation: { tool_call_id: "call-1", tool_name: "apply_patch", status: "waiting_confirmation" } },
  ];
  assert.equal(createTaskPresentation({ task: { status: "waiting_confirmation" }, events }).toolCalls[0].status, "waiting_confirmation");
  events.push({ event: "tool_call_completed", turn: 1, observation: { tool_call_id: "call-1", tool_name: "apply_patch", status: "succeeded" } });
  events.push({ event: "tool_call_started", turn: 2, tool_call_id: "call-2", tool: "apply_patch" });
  const presentation = createTaskPresentation({ task: { status: "cancelled" }, events });
  assert.deepEqual(presentation.toolCalls.map(({ status }) => status), ["succeeded", "interrupted"]);
  assert.equal(presentation.activityMessage, "任务已取消");
});

test("failed tools and attempts remain visible without fabricating execution steps", () => {
  const presentation = createTaskPresentation({ task: { status: "failed" }, events: [
    { event: "model_decision", action: "finish", turn: 4, final_answer: "rejected-draft" },
    { event: "tool_call_completed", turn: 3, observation: { tool_call_id: "call-3", tool_name: "view_source_code", status: "failed" } },
    { event: "failed", stop_reason: "model_protocol_correction_exhausted" },
  ] });
  assert.equal(presentation.toolCalls.length, 1);
  assert.equal(presentation.toolCalls[0].status, "failed");
  assert.match(presentation.failureMessage, /输出格式/);
  assert.doesNotMatch(JSON.stringify(presentation.toolCalls), /rejected-draft|planner|executor|finalizer/);
  const restored = createTaskPresentation({ task: { status: "failed", last_error: "Dynamic Agent stopped: context_budget_exceeded." } });
  assert.match(restored.failureMessage, /上下文/);
});

test("conversation uses the delivered answer without report rewriting", () => {
  const answer = "检查 Redis 返回值：\n\n```json\n{\"ready\": true}\n```";
  const task = { status: "completed" };
  assert.equal(createCustomerReport({ task: { ...task, final_answer: answer } }).text, answer);
  assert.equal(createCustomerReport({ task, result: { final_report: answer } }).text, answer);
  assert.equal(createCustomerReport({ result: { final_report: answer } }), null);
});

test("generic terminal events preserve the final attempt's actionable reason", () => {
  const events = [
    { event: "attempt_failed", stage: "agent_runtime", stop_reason: "permission_denied" },
    { event: "task_failed", stage: "task_state", status: "failed" },
    { event: "failed", stage: "task_state", status: "failed" },
  ];
  const failed = createTaskPresentation({
    task: { status: "failed", last_error: "Dynamic Agent stopped: permission_denied." },
    events,
  });
  assert.match(failed.failureMessage, /未获授权/);
  const truncated = createTaskPresentation({
    task: { status: "failed", last_error: "Dynamic Agent stopped: model_output_truncated." },
    events,
  });
  assert.match(truncated.failureMessage, /输出上限/);
});

test("download includes only the completed answer", () => {
  const answer = '检查 Redis：\n\n```json\n{"ready": true}\n```';
  const report = createCustomerReport({
    events: [{ event: "tool_call_completed", message: "confidential observation text" }],
    task: { status: "completed", final_answer: answer },
  });

  const download = formatCustomerReportDownload(report);

  assert.equal(download, `# 客户可读报告\n\n## 最终结果\n\n${answer}\n`);
});

test("partial results keep verification status in the timeline and gaps in the final answer", () => {
  const events = [
    { event: "verification_passed", partial_result: true },
    { event: "answer_generated", partial_result: true },
  ];
  const presentation = createTaskPresentation({ events });
  const answer = "已修改入口。测试或构建尚未通过核验。";
  const report = createCustomerReport({ task: { status: "completed", final_answer: answer }, events });

  assert.deepEqual(presentation.timeline.map(({ message }) => message), [
    "已核验现有证据，仍有检查项待确认。",
    "已生成部分结果，详情见答复。",
  ]);
  assert.equal(formatCustomerReportDownload(report), `# 客户可读报告\n\n## 最终结果\n\n${answer}\n`);
});

test("running and failed tasks cannot publish draft answers or error messages", () => {
  for (const status of ["running", "failed", "cancelled"]) {
    const input = {
      task: { status, final_answer: "Rejected draft" },
      answerEvent: { final_answer: "Rejected event draft" },
      result: { error: "Dynamic Agent stopped: verification_failed." },
    };
    assert.equal(createCustomerReport(input), null);
  }
  assert.equal(createCustomerReport({ task: { status: "completed" }, result: { message: "Internal error" } }), null);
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
