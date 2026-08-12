from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CONSOLE_DIR = ROOT / "frontend" / "console"


def test_console_progress_page_source_exists() -> None:
    progress_html = CONSOLE_DIR / "progress.html"
    progress_entry = CONSOLE_DIR / "src" / "progress.jsx"
    progress_data = CONSOLE_DIR / "src" / "projectProgress.js"

    assert progress_html.exists()
    assert progress_entry.exists()
    assert progress_data.exists()


def test_progress_data_defines_status_groups_and_evidence() -> None:
    source = (CONSOLE_DIR / "src" / "projectProgress.js").read_text(encoding="utf-8")

    assert "PROJECT_PROGRESS" in source
    assert "title" in source
    assert "status" in source
    assert "summary" in source
    assert "evidence" in source
    assert "updatedAt" in source
    assert "completed" in source
    assert "in_progress" in source
    assert "todo" in source
    assert "python -m pytest -q" in source
    assert "npm run build" in source


def test_vite_config_builds_progress_as_second_page() -> None:
    source = (CONSOLE_DIR / "vite.config.js").read_text(encoding="utf-8")

    assert "progress.html" in source
    assert "rollupOptions" in source


def test_main_console_links_to_progress_page() -> None:
    source = (CONSOLE_DIR / "src" / "App.jsx").read_text(encoding="utf-8")

    assert "/console/progress.html" in source


def test_main_console_is_real_workbench_not_sandbox() -> None:
    source = (CONSOLE_DIR / "src" / "App.jsx").read_text(encoding="utf-8")
    stream_source = (CONSOLE_DIR / "src" / "websocketTaskStream.js").read_text(encoding="utf-8")

    assert "CodeAgent 研发排障工作台" in source
    assert "SANDBOX_CONTROLS" not in source
    assert "生产补齐模拟" not in source
    assert "模拟 RAG 改进" not in source
    assert "autoStartTaskStream" in source
    assert "new WebSocket" in stream_source
    assert "roleSummary" in source


def test_main_console_uses_industry_style_product_shell() -> None:
    app_source = (CONSOLE_DIR / "src" / "App.jsx").read_text(encoding="utf-8")
    style_source = (CONSOLE_DIR / "src" / "styles.css").read_text(encoding="utf-8")

    assert "product-shell" in app_source
    assert "product-sidebar" in app_source
    assert "session-sidebar" in app_source
    assert "agent-console-shell" in app_source
    assert "agent-console-grid" in app_source
    assert "console-mainstream" in app_source
    assert "PRODUCT_NAV_ITEMS" not in app_source
    assert "报告适配" not in app_source
    assert ".product-shell" in style_source
    assert ".product-sidebar" in style_source
    assert ".agent-console-shell" in style_source
    assert ".agent-console-grid" in style_source
    assert "width: 94px" in style_source
    assert "repeat(auto-fit, minmax(min(100%, 260px), 1fr))" in style_source
    assert "repeat(auto-fit, minmax(min(100%, 150px), 1fr))" in style_source


def test_main_console_matches_agent_rag_step_inspector_layout() -> None:
    app_source = (CONSOLE_DIR / "src" / "App.jsx").read_text(encoding="utf-8")
    style_source = (CONSOLE_DIR / "src" / "styles.css").read_text(encoding="utf-8")

    assert "workMode" in app_source
    assert "work-mode-tabs" in app_source
    assert 'role="tablist"' in app_source
    assert "Agent 模式" in app_source
    assert "RAG 模式" in app_source
    assert "function StepInspectorPanel" in app_source
    assert "buildStepCards" in app_source
    assert "查看完整信息" in app_source
    assert "步骤执行信息" in app_source

    assert "可访问能力域" not in app_source
    assert "数据隔离状态" not in app_source
    assert "权限矩阵" not in app_source
    assert "接口快捷诊断" not in app_source

    assert ".agent-console-shell" in style_source
    assert ".step-inspector" in style_source
    assert ".step-card" in style_source
    assert ".work-mode-tabs" in style_source
    assert "#0b0f19" in style_source


def test_main_console_exposes_runtime_and_server_task_recovery() -> None:
    source = (CONSOLE_DIR / "src" / "App.jsx").read_text(encoding="utf-8")
    stream_source = (CONSOLE_DIR / "src" / "websocketTaskStream.js").read_text(encoding="utf-8")

    assert "/api/v1/code-agent/runtime/status" in source
    assert "/api/v1/code-agent/tasks?limit=8" in source
    assert "loadServerTasks" in source
    assert "restoreTaskFromServer" in source
    assert "after_sequence" in stream_source
    assert "runtime-panel" in source


def test_console_uses_dedicated_login_screen() -> None:
    app_source = (CONSOLE_DIR / "src" / "App.jsx").read_text(encoding="utf-8")
    style_source = (CONSOLE_DIR / "src" / "styles.css").read_text(encoding="utf-8")

    assert "function LoginScreen" in app_source
    assert "auth.state !== \"signed_in\"" in app_source
    assert "login-shell" in app_source
    assert "login-card" in app_source
    assert "onLogout" in app_source
    assert ".login-shell" in style_source
    assert ".login-card" in style_source
    assert app_source.count('id="username"') == 1
    assert app_source.count('id="password"') == 1


def test_console_hides_raw_json_behind_customer_friendly_panels() -> None:
    app_source = (CONSOLE_DIR / "src" / "App.jsx").read_text(encoding="utf-8")
    style_source = (CONSOLE_DIR / "src" / "styles.css").read_text(encoding="utf-8")

    assert "function CustomerResultPanel" in app_source
    assert "function DiagnosticSummaryPanel" in app_source
    assert "function TechnicalDetails" in app_source
    assert "<CustomerResultPanel" in app_source
    assert "<StepInspectorPanel" in app_source
    assert "客户可读报告" in app_source
    assert "查看技术详情" in app_source
    assert "查看完整信息" in app_source
    assert "<pre className=\"answer-box\">" not in app_source
    assert "<pre className=\"diagnostic-output\">" not in app_source
    assert ".customer-result" in style_source
    assert ".step-inspector" in style_source
    assert ".technical-details" in style_source


def test_console_review_feedback_visual_hierarchy_and_linkage() -> None:
    app_source = (CONSOLE_DIR / "src" / "App.jsx").read_text(encoding="utf-8")
    style_source = (CONSOLE_DIR / "src" / "styles.css").read_text(encoding="utf-8")

    assert "final-answer-card" in app_source
    assert "result-section" in app_source
    assert "highlightedStep" in app_source
    assert "revealStepEvents" in app_source
    assert "data-step-id" in app_source
    assert "data-highlighted" in app_source
    assert "onRevealStep" in app_source

    assert "step-status-muted" in app_source
    assert "事件:" not in app_source
    assert "证据:" not in app_source

    assert "composer-control" in app_source
    assert "composer-submit-button" in app_source
    assert 'aria-label="提交并追踪"' in app_source

    assert ".final-answer-card" in style_source
    assert "border: 1px solid rgba(99, 102, 241, 0.4)" in style_source
    assert ".formal-report-section.result-section" in style_source
    assert ".formatted-report p + p" in style_source
    assert "line-height: 1.75" in style_source
    assert ".timeline-item.highlighted" in style_source
    assert ".step-status-muted" in style_source
    assert ".work-mode-tabs" in style_source
    assert "padding: 3px" in style_source
    assert ".composer-control" in style_source
    assert ".composer-submit-button" in style_source
    assert ".step-card.has-event .step-card-header strong" not in style_source


def test_main_console_shows_deepresearch_evidence_fields() -> None:
    source = (CONSOLE_DIR / "src" / "App.jsx").read_text(encoding="utf-8")

    assert "research_rounds" in source
    assert "evidence_score" in source
    assert "gaps" in source
    assert "conflicts" in source


def test_progress_data_documents_update_workflow() -> None:
    source = (CONSOLE_DIR / "src" / "projectProgress.js").read_text(encoding="utf-8")

    assert "updateGuide" in source
    assert "每完成一步" in source
    assert "PROJECT_PROGRESS.steps" in source


def test_progress_page_matches_current_deepresearch_structure() -> None:
    page_source = (CONSOLE_DIR / "src" / "progress.jsx").read_text(encoding="utf-8")
    data_source = (CONSOLE_DIR / "src" / "projectProgress.js").read_text(encoding="utf-8")
    combined = page_source + "\n" + data_source

    assert "DeepResearch 检索子图" in combined
    assert "证据质量门控" in combined
    assert "旧交付材料清理" in combined
    assert "research_rounds" in combined
    assert "evidence_score" in combined
    assert "retrieval_quality" in combined


def test_progress_page_describes_dynamic_runtime_cutover_and_sandbox_gate() -> None:
    source = (CONSOLE_DIR / "src" / "projectProgress.js").read_text(encoding="utf-8")

    assert "dynamic-agent-v1" in source
    assert "ToolPolicyGateway" in source
    assert "ToolCallLedger" in source
    assert "Verifier" in source
    assert "Sandbox" in source
    assert "Golden 27/27" in source
    assert "2026-07-16" in source
