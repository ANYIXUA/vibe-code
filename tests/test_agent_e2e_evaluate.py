import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.evals.agent_e2e_grader import E2ETrace
from app.evals.agent_e2e_schema import E2ECatalog, validate_case
from app.cli.evaluate_agent_e2e import evaluate_catalog
from test_agent_e2e_schema import KNOWN_TOOLS, base_case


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
            result = evaluate_catalog(Path("fake.json"), object(), repeats=3,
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
            result = evaluate_catalog(Path("fake.json"), object(), repeats=2,
                                      output_dir=Path(directory) / "unavailable")
            self.assertEqual(result.total_runs, 0)
            path = Path(directory) / "unavailable" / "evaluation.json"
            report = json.loads(path.read_text())
            self.assertEqual(report["status"], "not_run")
            self.assertEqual(len(report["not_run"]), 2)
            self.assertNotIn("abc123", path.read_text())


if __name__ == "__main__":
    unittest.main()
