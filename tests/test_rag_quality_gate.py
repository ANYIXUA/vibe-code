from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from app.services.codeagent_rag_eval import (
    RagQualityThresholds,
    evaluate_rag_quality_gate,
    load_rag_quality_thresholds,
)


ROOT = Path(__file__).resolve().parents[1]
THRESHOLDS = ROOT / "config" / "rag_quality_gate.json"
CASES = ROOT / "tests" / "fixtures" / "rag_eval_cases.json"
DOC = ROOT / "docs" / "rag-quality-gate.md"
README = ROOT / "README.md"
PROGRESS = ROOT / "frontend" / "console" / "src" / "projectProgress.js"
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"


def test_rag_quality_threshold_config_exists() -> None:
    assert THRESHOLDS.exists()

    payload = json.loads(THRESHOLDS.read_text(encoding="utf-8"))
    assert payload["top_k"] == 5
    assert payload["min_case_count"] >= 5
    for key in ("hit_at_k", "recall_at_k", "mrr", "citation_hit_rate"):
        assert key in payload["minimum_averages"]


def test_quality_gate_marks_report_passed_or_failed() -> None:
    passing_report = {
        "top_k": 5,
        "case_count": 5,
        "averages": {
            "hit_at_k": 0.6,
            "recall_at_k": 0.2,
            "mrr": 0.13,
            "citation_hit_rate": 0.4,
        },
    }
    thresholds = RagQualityThresholds(
        top_k=5,
        min_case_count=5,
        minimum_averages={
            "hit_at_k": 0.5,
            "recall_at_k": 0.1,
            "mrr": 0.05,
            "citation_hit_rate": 0.2,
        },
    )

    passed = evaluate_rag_quality_gate(passing_report, thresholds)
    failed = evaluate_rag_quality_gate(
        {
            **passing_report,
            "averages": {**passing_report["averages"], "hit_at_k": 0.2},
        },
        thresholds,
    )

    assert passed["passed"] is True
    assert passed["failed_metrics"] == []
    assert failed["passed"] is False
    assert failed["failed_metrics"][0]["metric"] == "hit_at_k"


def test_rag_eval_cli_gate_passes_with_default_thresholds(
    monkeypatch,
    unshadowed_runtime_environment,
    poison_dotenv_directory,
) -> None:
    monkeypatch.chdir(poison_dotenv_directory.parent)
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.cli.evaluate_rag",
            "--cases",
            str(CASES),
            "--top-k",
            "5",
            "--gate",
            "--thresholds",
            str(THRESHOLDS),
        ],
        text=True,
        capture_output=True,
        check=True,
        env=unshadowed_runtime_environment,
        cwd=poison_dotenv_directory,
    )

    payload = json.loads(completed.stdout)
    assert payload["quality_gate"]["passed"] is True


def test_rag_eval_cli_gate_fails_when_thresholds_are_too_high(
    tmp_path: Path,
    monkeypatch,
    unshadowed_runtime_environment,
    poison_dotenv_directory,
) -> None:
    monkeypatch.chdir(poison_dotenv_directory.parent)
    impossible_thresholds = tmp_path / "rag_quality_gate.json"
    impossible_thresholds.write_text(
        json.dumps(
            {
                "top_k": 5,
                "min_case_count": 5,
                "minimum_averages": {
                    "hit_at_k": 1.0,
                    "recall_at_k": 1.0,
                    "mrr": 1.0,
                    "citation_hit_rate": 1.0,
                },
            }
        ),
        encoding="utf-8",
    )

    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.cli.evaluate_rag",
            "--cases",
            str(CASES),
            "--top-k",
            "5",
            "--gate",
            "--thresholds",
            str(impossible_thresholds),
        ],
        text=True,
        capture_output=True,
        check=False,
        env=unshadowed_runtime_environment,
        cwd=poison_dotenv_directory,
    )

    payload = json.loads(completed.stdout)
    assert completed.returncode == 1
    assert payload["quality_gate"]["passed"] is False
    assert payload["quality_gate"]["failed_metrics"]


def test_rag_quality_gate_is_documented_and_wired_to_delivery() -> None:
    assert DOC.exists()

    doc = DOC.read_text(encoding="utf-8")
    readme = README.read_text(encoding="utf-8")
    progress = PROGRESS.read_text(encoding="utf-8")
    workflow = WORKFLOW.read_text(encoding="utf-8")

    assert "RAG 质量门禁" in doc
    assert "python -m app.cli.evaluate_rag --top-k 5 --gate" in doc
    assert "config/rag_quality_gate.json" in doc
    assert "docs/rag-quality-gate.md" in readme
    assert "docs/rag-quality-gate.md" in progress
    assert "RAG 质量门禁" in progress
    assert "python -m app.cli.evaluate_rag --top-k 5 --gate --thresholds config/rag_quality_gate.json" in workflow
    assert "CODEAGENT_CONFIRMATION_SECRET:" in workflow
