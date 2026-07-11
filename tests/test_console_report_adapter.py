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

    assert 'import { createCustomerReport } from "./reportAdapter.js";' in app_source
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
