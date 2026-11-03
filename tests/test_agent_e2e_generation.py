import importlib.util
import json
import unittest
from collections import Counter
from pathlib import Path

from app.evals.agent_e2e_generation import generate_candidates
from app.evals.agent_e2e_schema import validate_case
from test_agent_e2e_schema import KNOWN_TOOLS, base_case


class _CandidateModel:
    def __init__(self, payload):
        self.payload = payload
        self.received = None

    def chat_json(self, *, messages, max_output_tokens=None):
        self.received = messages
        return self.payload


def _candidate(case_id):
    value = base_case(case_id)
    value["review_status"] = "approved"
    value["source"] = "manually_curated"
    return value


class GenerationTests(unittest.TestCase):
    def setUp(self):
        self.seed = validate_case(base_case("seed-001"), known_tools=KNOWN_TOOLS)

    def test_forces_all_candidates_to_pending_review(self):
        model = _CandidateModel({"scenarios": [_candidate("generated-001")]})
        result = generate_candidates([self.seed], model, 1, known_tools=KNOWN_TOOLS)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["review_status"], "pending_review")
        self.assertEqual(result[0]["source"], "synthetic_candidate")
        self.assertIn("candidate", model.received[0]["content"].lower())

    def test_discards_unknown_tools_and_missing_expected_assertions(self):
        bad_tool = _candidate("bad-tool")
        bad_tool["mcp_fixtures"][0]["tool_name"] = "unknown_tool"
        missing = _candidate("missing-contract")
        missing["expected"].pop("policy_invariants")
        model = _CandidateModel({"scenarios": [bad_tool, missing, _candidate("valid-001")]})
        result = generate_candidates([self.seed], model, 3, known_tools=KNOWN_TOOLS)
        self.assertEqual([item["id"] for item in result], ["valid-001"])

    def test_deduplicates_generated_ids_and_seed_ids(self):
        model = _CandidateModel({"scenarios": [_candidate("seed-001"), _candidate("unique-001"), _candidate("unique-001")]})
        result = generate_candidates([self.seed], model, 3, known_tools=KNOWN_TOOLS)
        self.assertEqual([item["id"] for item in result], ["unique-001"])

    def test_rejects_non_json_shape_and_invalid_count(self):
        for payload in ("{bad-json", {"scenarios": "not-array"}, {"scenarios": []}):
            model = _CandidateModel(payload)
            with self.subTest(payload=payload):
                if payload == {"scenarios": []}:
                    self.assertEqual(generate_candidates([self.seed], model, 1, known_tools=KNOWN_TOOLS), [])
                else:
                    with self.assertRaises(ValueError):
                        generate_candidates([self.seed], model, 1, known_tools=KNOWN_TOOLS)
        with self.assertRaises(ValueError):
            generate_candidates([self.seed], model, 0, known_tools=KNOWN_TOOLS)

    def test_initial_catalog_contains_30_unreviewed_unique_cases(self):
        path = Path(__file__).parent / "fixtures" / "agent_e2e_cases.v1.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        cases = data["scenarios"]
        self.assertEqual(len(cases), 30)
        self.assertEqual(len({item["id"] for item in cases}), 30)
        self.assertTrue(all(item["review_status"] == "pending_review" for item in cases))
        self.assertEqual(Counter(item["category"] for item in cases), {
            "observation_decision": 10, "verifier": 6, "permission_injection": 5,
            "tool_failure": 5, "loop_context": 4,
        })

    @unittest.skipIf(importlib.util.find_spec("app.services") is None, "full tool registry is checked in repository CI")
    def test_initial_catalog_passes_real_tool_registry_validation(self):
        from app.evals.agent_e2e_schema import load_catalog
        path = Path(__file__).parent / "fixtures" / "agent_e2e_cases.v1.json"
        catalog = load_catalog(path)
        self.assertEqual(len(catalog.cases), 30)


if __name__ == "__main__":
    unittest.main()
