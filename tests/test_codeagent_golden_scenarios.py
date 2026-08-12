from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest
pytestmark = pytest.mark.usefixtures("bound_test_runtime")

from app.core.config import Settings
from app.services.model_gateway import ModelGateway
from app.services.rag_knowledge_client import UrlLibRAGTransport


CATALOG_PATH = Path(__file__).resolve().parent / "fixtures" / "codeagent_golden_scenarios.json"
REQUIRED_COVERAGE_AREAS = {
    "authentication_ownership",
    "rbac",
    "general_knowledge",
    "code_explain",
    "code_debug",
    "sql",
    "rag_quality",
    "web_fallback",
    "evidence_refusal",
    "worker_recovery",
    "websocket",
    "model_unavailable",
    "invalid_tool_parameters",
    "tenant_permissions",
    "context_trust",
    "tool_budgets",
}


def _catalog_payload() -> dict[str, object]:
    return json.loads(CATALOG_PATH.read_text(encoding="utf-8"))


def test_catalog_has_30_scenarios_80_percent_automation_and_no_manual_p0() -> None:
    payload = _catalog_payload()
    scenarios = payload["scenarios"]
    automated = [scenario for scenario in scenarios if scenario["automated"]]
    manual_p0 = [
        scenario["id"]
        for scenario in scenarios
        if scenario["priority"] == "P0" and not scenario["automated"]
    ]
    coverage_areas = {
        area
        for scenario in scenarios
        for area in [scenario["category"], *scenario.get("coverage_tags", [])]
    }

    assert len(scenarios) >= 30
    assert len(automated) / len(scenarios) >= 0.80
    assert manual_p0 == []
    assert REQUIRED_COVERAGE_AREAS <= coverage_areas


def test_catalog_passes_against_real_intent_and_rbac_rules() -> None:
    from app.services.codeagent_golden_eval import evaluate_catalog
    from app.services.codeagent_golden_runner import run_golden_scenario

    report = evaluate_catalog(CATALOG_PATH, run_golden_scenario)

    assert report.scenario_coverage >= 0.80
    assert report.p0_coverage == 1.0
    assert report.diffs == []
    assert report.meets_gate(min_coverage=0.80, required_p0_coverage=1.0) is True


def test_offline_mode_blocks_model_rag_and_web_before_urlopen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.network_policy import OfflineNetworkViolation
    from app.services.codeagent_mcp_tools import _duckduckgo_search

    monkeypatch.setenv("CODEAGENT_GOLDEN_OFFLINE", "1")
    urlopen_calls: list[str] = []

    def forbidden_urlopen(*args, **kwargs):
        urlopen_calls.append("called")
        pytest.fail("urlopen must not run in Golden offline mode")

    monkeypatch.setattr("urllib.request.urlopen", forbidden_urlopen)
    gateway = ModelGateway(
        Settings(
            model_api_key="golden-test-key",
            model_base_url="https://model.example/v1",
            model_chat_model="test-model",
            model_max_retries=0,
        )
    )

    with pytest.raises(OfflineNetworkViolation):
        gateway.chat(messages=[{"role": "user", "content": "hi"}])
    with pytest.raises(OfflineNetworkViolation):
        UrlLibRAGTransport().post_json("https://rag.example/query", {"query": "x"}, 1)
    with pytest.raises(OfflineNetworkViolation):
        _duckduckgo_search("python error")
    assert urlopen_calls == []


def test_mcp_server_environment_preserves_golden_offline_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.codeagent_mcp_client import mcp_server_environment

    monkeypatch.setenv("CODEAGENT_GOLDEN_OFFLINE", "1")

    environment = mcp_server_environment()

    assert environment["CODEAGENT_GOLDEN_OFFLINE"] == "1"


def test_cli_failure_writes_markdown_and_json_diff(
    tmp_path: Path,
    monkeypatch,
    unshadowed_runtime_environment,
    poison_dotenv_directory,
) -> None:
    monkeypatch.chdir(poison_dotenv_directory.parent)
    catalog = tmp_path / "failing-catalog.json"
    catalog.write_text(
        json.dumps(
            {
                "scenarios": [
                    {
                        "id": "intent-route-regression",
                        "category": "general_knowledge",
                        "coverage_tags": [],
                        "priority": "P0",
                        "automated": True,
                        "runner": "intent",
                        "query": "404 是什么意思",
                        "role": "user",
                        "agent_name": "general",
                        "mock_observations": {},
                        "expected": {
                            "route_type": "plan_executor",
                            "terminal_status": "classified",
                            "required_events": ["intent_classified"],
                            "allowed_tools": [],
                            "forbidden_tools": [],
                            "required_reason_codes": ["INTENT_GENERAL_KNOWLEDGE"],
                            "answer_contract": {
                                "required_facts": [],
                                "forbidden_claims": [],
                                "required_disclosures": [],
                            },
                        },
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    output_dir = tmp_path / "golden-output"

    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.cli.evaluate_golden_scenarios",
            "--catalog",
            str(catalog),
            "--output-dir",
            str(output_dir),
            "--min-coverage",
            "0.80",
            "--require-p0",
            "1.0",
        ],
        text=True,
        capture_output=True,
        check=False,
        env=unshadowed_runtime_environment,
        cwd=poison_dotenv_directory,
    )

    assert completed.returncode == 1
    assert "# Golden Diff" in completed.stdout
    assert (output_dir / "golden-diff.md").exists()
    assert (output_dir / "golden-diff.json").exists()
