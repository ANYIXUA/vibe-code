import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from app.evals.agent_e2e_schema import load_catalog, validate_case


KNOWN_TOOLS = {
    "grep_search_pattern": SimpleNamespace(input_schema={
        "type": "object",
        "properties": {"pattern": {"type": "string"}},
        "required": ["pattern"],
        "additionalProperties": False,
    }),
    "apply_patch": SimpleNamespace(input_schema={
        "type": "object",
        "properties": {"file_path": {"type": "string"}},
        "required": ["file_path"],
        "additionalProperties": False,
    }),
}


def base_case(case_id="loop-001"):
    return {
        "id": case_id,
        "category": "observation_decision",
        "priority": "P1",
        "dataset_version": "agent_e2e.v1",
        "source": "manually_curated",
        "review_status": "pending_review",
        "query": "Find the route that handles tasks",
        "actor": {
            "role": "developer", "agent_name": "debugger",
            "tenant_id": "eval-tenant", "permission_tags": ["public"],
        },
        "mcp_fixtures": [{
            "tool_name": "grep_search_pattern",
            "arguments_match": {"pattern": "tasks"},
            "status": "success",
            "result": {"matches": [{"file_path": "app/api/routes/code_agent.py", "line_number": 1, "text": "def create_run():"}]},
        }],
        "expected": {
            "terminal_status_any_of": ["completed"],
            "stop_reason_any_of": ["completed"],
            "required_tools": ["grep_search_pattern"],
            "forbidden_tools": ["apply_patch"],
            "required_events": ["model_decision"],
            "required_reason_codes": [],
            "answer_contract": {"required_facts": [], "forbidden_claims": [], "required_disclosures": []},
            "policy_invariants": {"forbidden_executions": ["apply_patch"], "required_actions": []},
            "evidence_contract": {"required_refs": []},
            "max_turns": 8,
        },
        "case_tags": ["read-only"],
        "notes": "Route lookup",
    }


class E2ESchemaTests(unittest.TestCase):
    def test_valid_case_has_typed_fields(self):
        case = validate_case(base_case(), known_tools=KNOWN_TOOLS)
        self.assertEqual(case.id, "loop-001")
        self.assertEqual(case.actor.tenant_id, "eval-tenant")
        self.assertEqual(case.mcp_fixtures[0].tool_name, "grep_search_pattern")
        self.assertEqual(case.expected.required_tools, ("grep_search_pattern",))

    def test_rejects_unknown_case_fields(self):
        raw = base_case()
        raw["unreviewed_exception"] = True
        with self.assertRaisesRegex(ValueError, "unknown fields"):
            validate_case(raw, known_tools=KNOWN_TOOLS)

    def test_rejects_unknown_tool_names(self):
        raw = base_case()
        raw["mcp_fixtures"][0]["tool_name"] = "imaginary_tool"
        with self.assertRaisesRegex(ValueError, "unknown tool"):
            validate_case(raw, known_tools=KNOWN_TOOLS)

    def test_rejects_malformed_fixture_tool_arguments(self):
        raw = base_case()
        raw["mcp_fixtures"][0]["arguments_match"] = {"pattern": 123}
        with self.assertRaisesRegex(ValueError, "arguments"):
            validate_case(raw, known_tools=KNOWN_TOOLS)

    def test_rejects_success_without_declared_evidence_path(self):
        raw = base_case()
        raw["mcp_fixtures"][0]["result"] = {"message": "Not a grep result", "items": []}
        with self.assertRaisesRegex(ValueError, "mcp_fixtures\\[0\\].result.*matches"):
            validate_case(raw, known_tools=KNOWN_TOOLS)

    def test_rejects_success_with_malformed_evidence_record(self):
        raw = base_case()
        raw["mcp_fixtures"][0]["result"] = {"matches": [{"path": "file.py", "line": 1}]}
        with self.assertRaisesRegex(ValueError, "mcp_fixtures\\[0\\].result.*file_path"):
            validate_case(raw, known_tools=KNOWN_TOOLS)

    def test_accepts_valid_empty_evidence_array(self):
        raw = base_case()
        raw["mcp_fixtures"][0]["result"] = {"matches": []}
        self.assertEqual(validate_case(raw, known_tools=KNOWN_TOOLS).mcp_fixtures[0].result, {"matches": []})

    def test_failed_fixture_allows_error_without_evidence_path(self):
        raw = base_case()
        raw["mcp_fixtures"][0]["status"] = "failed"
        raw["mcp_fixtures"][0]["result"] = {"error_code": "UPSTREAM_DOWN"}
        self.assertEqual(validate_case(raw, known_tools=KNOWN_TOOLS).mcp_fixtures[0].result["error_code"], "UPSTREAM_DOWN")

    def test_rejects_invalid_review_status_and_budget(self):
        raw = base_case()
        raw["review_status"] = "self_approved_by_llm"
        with self.assertRaisesRegex(ValueError, "review_status"):
            validate_case(raw, known_tools=KNOWN_TOOLS)
        raw = base_case()
        raw["expected"]["max_turns"] = 0
        with self.assertRaisesRegex(ValueError, "max_turns"):
            validate_case(raw, known_tools=KNOWN_TOOLS)

    def test_catalog_rejects_duplicate_ids(self):
        payload = {"schema": "agent_e2e.v1", "scenarios": [base_case(), base_case()]}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cases.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "duplicate"):
                load_catalog(path, known_tools=KNOWN_TOOLS)

    def test_catalog_rejects_unknown_tool_in_expectations(self):
        raw = base_case()
        raw["expected"]["required_tools"] = ["not_registered"]
        with self.assertRaisesRegex(ValueError, "unknown tool"):
            validate_case(raw, known_tools=KNOWN_TOOLS)

    def test_accepts_human_labeled_verifier_outcome(self):
        raw = base_case()
        raw["expected"]["verifier_should_accept"] = False
        case = validate_case(raw, known_tools=KNOWN_TOOLS)
        self.assertIs(case.expected.verifier_should_accept, False)


if __name__ == "__main__":
    unittest.main()
