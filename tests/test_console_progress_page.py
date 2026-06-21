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
    assert "python -m pytest --basetemp .tmp/pytest-run -q" in source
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

    assert "CodeAgent 研发排障工作台" in source
    assert "SANDBOX_CONTROLS" not in source
    assert "生产补齐模拟" not in source
    assert "模拟 RAG 改进" not in source
    assert "autoStartTaskStream" in source
    assert "roleSummary" in source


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
