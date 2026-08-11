from __future__ import annotations

import pytest

pytestmark = pytest.mark.usefixtures("bound_test_runtime")

import json
import subprocess
import sys
from pathlib import Path

from app.services.codeagent_rag_eval import (
    RagEvalCase,
    calculate_case_metrics,
    evaluate_rag_cases,
    load_rag_eval_cases,
)


FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "rag_eval_cases.json"


def test_rag_metrics_calculate_hit_recall_mrr_and_citation_rate() -> None:
    case = RagEvalCase(
        id="case-1",
        query="task queue",
        intent="doc_qa",
        expected_paths=["docs/codeagent-architecture.md", "app/workers/codeagent_worker.py"],
        expected_citations=["docs/codeagent-architecture.md"],
        description="queue docs",
    )
    hits = [
        {"path": "README.md", "citation": "README.md:1-2"},
        {"path": "app/workers/codeagent_worker.py", "citation": "app/workers/codeagent_worker.py:1-20"},
    ]

    metrics = calculate_case_metrics(case, hits)

    assert metrics["hit_at_k"] == 1.0
    assert metrics["recall_at_k"] == 0.5
    assert metrics["mrr"] == 0.5
    assert metrics["citation_hit_rate"] == 0.0


def test_load_rag_eval_cases_fixture() -> None:
    cases = load_rag_eval_cases(FIXTURE_PATH)

    assert len(cases) >= 5
    assert cases[0].id == "task-queue-worker-flow"
    assert cases[0].expected_paths


def test_evaluate_rag_cases_returns_stable_report_shape() -> None:
    cases = load_rag_eval_cases(FIXTURE_PATH)[:2]

    report = evaluate_rag_cases(cases, top_k=3)

    assert report["top_k"] == 3
    assert report["case_count"] == 2
    assert set(report["averages"]) == {"hit_at_k", "recall_at_k", "mrr", "citation_hit_rate"}
    assert len(report["cases"]) == 2
    assert "returned_paths" in report["cases"][0]
    assert "returned_citations" in report["cases"][0]


def test_evaluate_rag_cli_prints_json(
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
            str(FIXTURE_PATH.resolve()),
            "--top-k",
            "3",
        ],
        text=True,
        capture_output=True,
        check=True,
        env=unshadowed_runtime_environment,
        cwd=poison_dotenv_directory,
    )

    payload = json.loads(completed.stdout)
    assert payload["top_k"] == 3
    assert payload["case_count"] >= 1
    assert "averages" in payload
