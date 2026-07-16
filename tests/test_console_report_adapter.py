import json
import subprocess
import textwrap
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CONSOLE_DIR = ROOT / "frontend" / "console"
CONSOLE_SRC = CONSOLE_DIR / "src"


def run_node_module(script: str) -> dict:
    result = subprocess.run(
        ["node", "--input-type=module", "-e", textwrap.dedent(script)],
        cwd=CONSOLE_DIR,
        text=True,
        encoding="utf-8",
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    return json.loads(result.stdout)


def test_customer_report_is_formal_text_without_internal_agent_terms() -> None:
    payload = run_node_module(
        """
        import { createCustomerReport } from "./src/reportAdapter.js";

        const sampleEvents = [
          { event: "thought", stage: "planner", message: "Thought: inspect JSON payload and tool_call result through ReAct." },
          { event: "context_retrieved", stage: "retrieval", message: "已找到相关接口和校验链路。", evidence_count: 2 },
          { event: "tool_call_completed", stage: "executor_react", message: "Redis payload 已写入 trace_id，并进入 Plan-to-Executor 复核。" },
        ];

        const report = createCustomerReport({
          events: sampleEvents,
          finalResult: { final_report: "### 最终结果\\n问题来自请求体缺少 query 字段。```json\\n{\\\"debug\\\":true}\\n```" },
          output: { task: { task_id: "task-1" }, token: "secret" },
        });

        console.log(JSON.stringify({
          report,
        }));
        """
    )

    report = payload["report"]
    assert report["customerView"]["process"]["kind"] == "formal-text"
    assert report["customerView"]["result"]["kind"] == "formal-text"
    assert [section["id"] for section in report["customerView"]["sections"]] == ["process", "result"]
    assert report["internalArtifactsVisible"] is False
    assert "mode" not in report

    rendered = " ".join(
        [
            report["customerView"]["process"]["title"],
            report["customerView"]["process"]["text"],
            report["customerView"]["result"]["title"],
            report["customerView"]["result"]["text"],
        ]
    )
    for blocked in [
        "JSON",
        "json",
        "Thought",
        "tool_call",
        "Redis",
        "payload",
        "trace_id",
        "token",
        "ReAct",
        "Plan-to-Executor",
        "{",
        "}",
        "```",
    ]:
        assert blocked not in rendered


def test_console_keeps_customer_report_adapter_internal_only() -> None:
    app_source = (CONSOLE_SRC / "App.jsx").read_text(encoding="utf-8")
    style_source = (CONSOLE_SRC / "styles.css").read_text(encoding="utf-8")

    assert 'import { createCustomerReport, createTaskPresentation } from "./reportAdapter.js";' in app_source
    assert "createCustomerReport({" in app_source
    assert "<CustomerResultPanel" in app_source
    assert 'id="customer-report"' in app_source

    for internal_term in [
        "REPORT_MODES",
        "getAvailableReportModes",
        "reportMode",
        "AgentReportAdapterPanel",
        "Customer Report Adapter",
        "客户报告适配器",
        "报告模式",
        "Plan-to-Executor",
        "ReAct",
        "report-adapter",
        "mode-toggle",
    ]:
        assert internal_term not in app_source

    customer_panel = app_source.split("function CustomerResultPanel", 1)[1].split("function CustomerEmptyResult", 1)[0]
    assert "TechnicalDetails" not in customer_panel
    assert "safeJson" not in customer_panel

    assert ".report-adapter" not in style_source
    assert ".mode-toggle" not in style_source
    assert ".customer-formal-report" in style_source


def test_task_presentation_restores_safe_waiting_confirmation_without_cot_or_token() -> None:
    payload = run_node_module(
        """
        import { createTaskPresentation } from "./src/reportAdapter.js";

        const presentation = createTaskPresentation({
          task: { status: "waiting_confirmation" },
          events: [
            {
              event: "model_decision",
              decision_summary: "I guessed the password=secret and hidden chain of thought",
              chain_of_thought: "never render me",
            },
            {
              event: "tool_policy_decided",
              tool_call_id: "call-1",
              tool: "apply_patch",
              permission_action: "ask",
              risk_tier: "T3",
              reason: "Workspace writes require explicit approval.",
              arguments_summary: { file_path: "app/main.py", api_key: "[REDACTED]" },
            },
            {
              event: "tool_call_completed",
              observation: { tool_call_id: "call-1", tool_name: "apply_patch", status: "waiting_confirmation" },
            },
            { event: "checkpoint_saved", tool_call_id: "call-1" },
            {
              event: "human_confirm_required",
              stop_reason: "waiting_confirmation",
              tool_call_id: "call-1",
              confirmation_token: "signed-secret-token",
              confirmation_expires_at: "2026-07-16T10:00:00+00:00",
            },
          ],
        });

        console.log(JSON.stringify(presentation));
        """
    )

    assert payload["state"]["key"] == "waiting_confirmation"
    assert payload["state"]["label"] == "等待确认"
    assert payload["pendingConfirmation"]["card"]["toolName"] == "apply_patch"
    assert payload["pendingConfirmation"]["card"]["riskTier"] == "T3"
    assert payload["pendingConfirmation"]["confirmationToken"] == "signed-secret-token"
    rendered_card = json.dumps(payload["pendingConfirmation"]["card"], ensure_ascii=False)
    rendered_timeline = json.dumps(payload["timeline"], ensure_ascii=False)
    assert "signed-secret-token" not in rendered_card
    assert "signed-secret-token" not in rendered_timeline
    assert "chain of thought" not in rendered_timeline
    assert "never render me" not in rendered_timeline
    assert "password=secret" not in rendered_timeline


def test_task_presentation_uses_plain_language_for_governed_failures() -> None:
    payload = run_node_module(
        """
        import { createTaskPresentation } from "./src/reportAdapter.js";

        const cases = [
          { event: "failed", stop_reason: "permission_denied", error_code: "POLICY_DENY" },
          { event: "failed", stop_reason: "invalid_arguments", error_code: "INVALID_TOOL_ARGUMENTS" },
          { event: "failed", stop_reason: "failed", error_code: "sandbox_path_blocked" },
        ];
        console.log(JSON.stringify(cases.map((item) => createTaskPresentation({ events: [item] }).timeline[0].message)));
        """
    )

    assert payload == [
        "该操作未获授权，任务已安全停止。",
        "工具参数未通过安全校验，未执行任何操作。",
        "操作触及工作区安全边界，已阻止且未修改工作区外文件。",
    ]
