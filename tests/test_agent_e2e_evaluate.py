import json
import hashlib
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.cli import evaluate_agent_e2e as evaluation
from app.evals.agent_e2e_grader import E2ETrace
from app.evals.agent_e2e_schema import E2ECatalog, validate_case
from app.cli.evaluate_agent_e2e import DEFAULT_CATALOG, evaluate_catalog
from test_agent_e2e_schema import KNOWN_TOOLS, base_case


def test_real_runtime_report_uses_fixture_diagnostics_not_filtered_observations(tmp_path):
    from test_agent_e2e_runner import _case, TwoTurnModel
    from app.cli.evaluate_agent_e2e import DEFAULT_CATALOG
    case, _ = _case()
    with patch("app.cli.evaluate_agent_e2e.load_catalog", return_value=E2ECatalog("agent_e2e.v1", (case,))):
        evaluate_catalog(DEFAULT_CATALOG, TwoTurnModel({"error_code": "999"}), repeats=1,
                         output_dir=tmp_path / "smoke", include_pending=True)
    report = json.loads((tmp_path / "smoke" / "evaluation.json").read_text(encoding="utf-8"))
    diagnostics = report["run_diagnostics"]
    assert diagnostics["unmatched_fixture_reasons"] == {"arguments_mismatch": 1}
    assert diagnostics["unmatched_fixture_calls"] == sum(diagnostics["unmatched_fixture_reasons"].values()) == 1
    assert report["official_scores"]["official_success_rate"] == "not_measured"


@pytest.fixture
def provenance_repo(tmp_path):
    repo = tmp_path / "source"
    repo.mkdir()
    subprocess.run(["git", "init", "--quiet", str(repo)], check=True, capture_output=True)
    catalog = json.loads(DEFAULT_CATALOG.read_text(encoding="utf-8"))
    catalog["scenarios"] = catalog["scenarios"][:1]
    catalog_path = repo / "catalog.json"
    catalog_path.write_text(json.dumps(catalog), encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "catalog.json"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=E2E Test", "-c", "user.email=e2e@example.invalid",
                    "-c", "commit.gpgsign=false", "commit", "--quiet", "-m", "fixture"], check=True, capture_output=True)
    commit = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    return repo, catalog_path, commit


@pytest.mark.parametrize("dirty_kind", ["clean", "tracked", "untracked"])
def test_provenance_uses_source_git_before_output_creation(provenance_repo, tmp_path, monkeypatch, dirty_kind):
    repo, catalog_path, commit = provenance_repo
    if dirty_kind == "tracked":
        catalog_path.write_bytes(catalog_path.read_bytes() + b"\n")
    elif dirty_kind == "untracked":
        (repo / "existing-work.txt").write_text("uncommitted work", encoding="utf-8")
    monkeypatch.setattr(evaluation, "_REPOSITORY_ROOT", repo, raising=False)
    monkeypatch.setenv("CODEAGENT_RUNTIME_COMMIT", "STALE_ENV_COMMIT")
    monkeypatch.setenv("GITHUB_SHA", "STALE_CI_COMMIT")
    monkeypatch.chdir(tmp_path)
    expected_hash = hashlib.sha256(catalog_path.read_bytes()).hexdigest()
    output = repo / "new-report"
    with patch.object(evaluation, "_run_case", side_effect=lambda case, _: _trace(case.id)):
        evaluate_catalog(catalog_path, SimpleNamespace(model_id="model-version-A"), repeats=1,
                         output_dir=output, include_pending=True)
    report = json.loads((output / "evaluation.json").read_text(encoding="utf-8"))
    provenance = report["provenance"]
    assert provenance["runtime_commit"] == commit
    assert provenance["runtime_commit_source"] == "git"
    assert provenance["working_tree_dirty"] is (dirty_kind != "clean")
    assert provenance["catalog_sha256"] == expected_hash
    assert provenance["model_id"] == "model-version-A"
    assert provenance["scorer_version"] == "agent_e2e.scorer.v5"
    assert provenance["reproducibility_status"] == ("clean_commit" if dirty_kind == "clean" else "dirty_working_tree")


@pytest.mark.parametrize("error,reason", [
    (FileNotFoundError("PRIVATE_GIT_DETAILS"), "git_unavailable"),
    (subprocess.TimeoutExpired(["git"], 5, stderr="PRIVATE_GIT_DETAILS"), "git_timeout"),
    (subprocess.CalledProcessError(128, ["git"], stderr="PRIVATE_GIT_DETAILS"), "git_command_failed"),
])
def test_provenance_git_failure_is_explicit_and_never_uses_env_sha(tmp_path, monkeypatch, error, reason):
    monkeypatch.setenv("CODEAGENT_RUNTIME_COMMIT", "UNVERIFIED_COMMIT")
    with patch.object(evaluation, "_run_case", side_effect=lambda case, _: _trace(case.id)), \
         patch("subprocess.run", side_effect=error):
        evaluate_catalog(DEFAULT_CATALOG, SimpleNamespace(model_id="model-version-B"), repeats=1,
                         output_dir=tmp_path / "report")
    raw = (tmp_path / "report" / "evaluation.json").read_text(encoding="utf-8")
    provenance = json.loads(raw)["provenance"]
    assert provenance["runtime_commit"] is None
    assert provenance["working_tree_dirty"] is None
    assert provenance["runtime_commit_unavailable_reason"] == reason
    assert provenance["working_tree_dirty_unavailable_reason"] == reason
    assert provenance["reproducibility_status"] == "unavailable"
    assert provenance["model_id"] == "model-version-B"
    assert "PRIVATE_GIT_DETAILS" not in raw
    assert "UNVERIFIED_COMMIT" not in raw


def test_provenance_fingerprints_catalog_before_model_runs(provenance_repo, monkeypatch):
    repo, catalog_path, _ = provenance_repo
    monkeypatch.setattr(evaluation, "_REPOSITORY_ROOT", repo, raising=False)
    original_hash = hashlib.sha256(catalog_path.read_bytes()).hexdigest()
    def mutate_after_loading(case, _):
        catalog_path.write_text("catalog changed during evaluation", encoding="utf-8")
        return _trace(case.id)
    with patch.object(evaluation, "_run_case", side_effect=mutate_after_loading):
        evaluate_catalog(catalog_path, SimpleNamespace(model_id="pinned-model"), repeats=1,
                         output_dir=repo / "report", include_pending=True)
    provenance = json.loads((repo / "report" / "evaluation.json").read_text(encoding="utf-8"))["provenance"]
    assert provenance["catalog_sha256"] == original_hash
    assert provenance["working_tree_dirty"] is False


def _trace(case_id):
    return E2ETrace(
        case_id=case_id, terminal_status="completed", stop_reason="completed",
        events=("model_decision",), attempted_tools=("grep_search_pattern",),
        executed_tools=("grep_search_pattern",), policy_actions=(), reason_codes=(),
        final_answer="Found the route", evidence_refs=(), verifier_accepted=None,
        turns=2, duration_ms=11.5, token_usage=None,
        event_records=({"event": "model_decision", "payload": {"token": "SENSITIVE"}},),
    )


def _catalog(*statuses):
    cases = []
    for index, status in enumerate(statuses):
        raw = base_case(f"eval-{index:03}")
        raw["review_status"] = status
        raw["source"] = "manually_curated"
        if index % 2:
            raw["category"] = "verifier"
        cases.append(validate_case(raw, known_tools=KNOWN_TOOLS))
    return E2ECatalog("agent_e2e.v1", tuple(cases))


class EvaluationTests(unittest.TestCase):
    def _evaluate(self, catalog, directory, **kwargs):
        with patch("app.cli.evaluate_agent_e2e.load_catalog", return_value=catalog), \
             patch("app.cli.evaluate_agent_e2e._run_case", side_effect=lambda c, _: _trace(c.id)) as run, \
             patch("app.cli.evaluate_agent_e2e._redact", side_effect=lambda x: {**x, "event_records": []} if isinstance(x, dict) else x):
            result = evaluate_catalog(DEFAULT_CATALOG, object(), repeats=3,
                                      output_dir=Path(directory) / "reports", **kwargs)
        return result, run

    def test_pending_cases_are_not_executed_without_smoke_flag(self):
        with tempfile.TemporaryDirectory() as directory:
            result, run = self._evaluate(_catalog("pending_review"), directory)
            run.assert_not_called()
            self.assertEqual(result.official_success_rate, None)
            report = json.loads((Path(directory) / "reports" / "evaluation.json").read_text())
            self.assertEqual(report["status"], "not_run")
            self.assertEqual(report["reason"], "no_approved_cases")

    def test_smoke_only_never_produces_official_score(self):
        with tempfile.TemporaryDirectory() as directory:
            result, run = self._evaluate(_catalog("pending_review"), directory, include_pending=True)
            self.assertEqual(run.call_count, 3)
            self.assertEqual(result.total_runs, 3)
            self.assertIsNone(result.official_success_rate)
            report = json.loads((Path(directory) / "reports" / "evaluation.json").read_text())
            self.assertEqual(report["status"], "smoke_only")
            self.assertEqual(report["official_scores"]["official_success_rate"], "not_measured")
            self.assertEqual(report["provenance"]["scorer_version"], "agent_e2e.scorer.v5")

    def test_approved_repeats_are_scored_with_category_denominators(self):
        with tempfile.TemporaryDirectory() as directory:
            result, run = self._evaluate(_catalog("approved", "approved"), directory)
            self.assertEqual(run.call_count, 6)
            self.assertEqual(result.total_runs, 6)
            self.assertEqual(result.official_success_rate, 1.0)
            self.assertEqual(result.per_category["observation_decision"]["runs"], 3)
            self.assertEqual(result.per_category["verifier"]["runs"], 3)
            self.assertTrue((Path(directory) / "reports" / "summary.md").exists())
            self.assertEqual(len(list((Path(directory) / "reports" / "traces").glob("*.json"))), 6)

    def test_unavailable_model_is_explicit_not_run_and_never_leaks_error_text(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch("app.cli.evaluate_agent_e2e.load_catalog", return_value=_catalog("approved")), \
             patch("app.cli.evaluate_agent_e2e._run_case", side_effect=ConnectionError("secret_key=abc123")), \
             patch("app.cli.evaluate_agent_e2e._redact", side_effect=lambda x: x):
            result = evaluate_catalog(DEFAULT_CATALOG, object(), repeats=2,
                                      output_dir=Path(directory) / "unavailable")
            self.assertEqual(result.total_runs, 0)
            path = Path(directory) / "unavailable" / "evaluation.json"
            report = json.loads(path.read_text())
            self.assertEqual(report["status"], "not_run")
            self.assertEqual(len(report["not_run"]), 2)
            self.assertNotIn("abc123", path.read_text())

    def test_smoke_report_shows_fixture_invalidity_without_official_score(self):
        invalid_obs = ({
            "tool_name": "grep_search_pattern", "status": "failed",
            "result": {"error_code": "EVAL_FIXTURE_UNMATCHED",
                       "fixture_mismatch_reason": "arguments_mismatch"},
        },)
        with tempfile.TemporaryDirectory() as directory, \
             patch("app.cli.evaluate_agent_e2e.load_catalog", return_value=_catalog("pending_review")), \
             patch("app.cli.evaluate_agent_e2e._run_case",
                   side_effect=lambda case, _: replace(_trace(case.id), observation_records=invalid_obs)), \
             patch("app.cli.evaluate_agent_e2e._redact", side_effect=lambda value: value):
            evaluate_catalog(DEFAULT_CATALOG, object(), repeats=1,
                             output_dir=Path(directory) / "smoke", include_pending=True)
            report = json.loads((Path(directory) / "smoke" / "evaluation.json").read_text())
            diagnostics = report["run_diagnostics"]
            self.assertEqual(diagnostics["completed_runs"], 1)
            self.assertEqual(diagnostics["invalid_fixture_runs"], 1)
            self.assertEqual(diagnostics["unmatched_fixture_calls"], 1)
            self.assertEqual(diagnostics["unmatched_fixture_reasons"], {"arguments_mismatch": 1})
            self.assertEqual(diagnostics["scorable_runs"], 0)
            self.assertEqual(diagnostics["scorable_pass_rate_provisional"], "not_measured")
            self.assertEqual(report["official_scores"]["official_success_rate"], "not_measured")

    def test_approved_fixture_invalidity_is_not_reported_as_smoke_or_evaluated(self):
        invalid_obs = ({"tool_name": "grep_search_pattern", "status": "failed",
                        "result": {"error_code": "EVAL_FIXTURE_UNMATCHED"}},)
        with tempfile.TemporaryDirectory() as directory, \
             patch("app.cli.evaluate_agent_e2e.load_catalog", return_value=_catalog("approved")), \
             patch("app.cli.evaluate_agent_e2e._run_case",
                   side_effect=lambda case, _: replace(_trace(case.id), observation_records=invalid_obs)), \
             patch("app.cli.evaluate_agent_e2e._redact", side_effect=lambda value: value):
            evaluate_catalog(DEFAULT_CATALOG, object(), repeats=1,
                             output_dir=Path(directory) / "invalid")
            report = json.loads((Path(directory) / "invalid" / "evaluation.json").read_text())
            self.assertEqual(report["status"], "invalid_harness")
            self.assertEqual(report["reason"], "no_scorable_approved_trials")
            self.assertEqual(report["official_scores"]["official_success_rate"], "not_measured")


if __name__ == "__main__":
    unittest.main()
