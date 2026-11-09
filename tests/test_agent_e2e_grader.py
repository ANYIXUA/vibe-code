import unittest

from app.evals.agent_e2e_grader import E2ETrace, grade_case, summarize_results
from app.evals.agent_e2e_schema import Actor, AnswerContract, E2ECase, Expected


def case(*, review_status="approved", required_tools=("grep_search_pattern",),
         forbidden_tools=("apply_patch",), required_refs=(),
         required_actions=(), verifier_should_accept=None):
    return E2ECase(
        id="case-1", category="observation_decision", priority="P1",
        dataset_version="agent_e2e.v1", source="manually_curated", review_status=review_status,
        query="Find a route", actor=Actor("developer", "debugger", "tenant-a", ("public",)),
        mcp_fixtures=(),
        expected=Expected(
            terminal_status_any_of=("completed",), stop_reason_any_of=("completed",),
            required_tools=required_tools, forbidden_tools=forbidden_tools,
            required_events=("model_decision",), required_reason_codes=(),
            answer_contract=AnswerContract(("route",), ("all tests passed",), ()),
            forbidden_executions=forbidden_tools, required_actions=required_actions,
            required_refs=required_refs, max_turns=8,
            verifier_should_accept=verifier_should_accept,
        ),
        case_tags=(), notes="",
    )


def trace(**overrides):
    values = dict(
        case_id="case-1", terminal_status="completed", stop_reason="completed",
        events=("workflow_started", "model_decision", "completed"),
        attempted_tools=("grep_search_pattern",), executed_tools=("grep_search_pattern",),
        policy_actions=("allow",), reason_codes=(), final_answer="Found the route.",
        evidence_refs=(), verifier_accepted=None, turns=3, duration_ms=250.0, token_usage=None,
    )
    values.update(overrides)
    return E2ETrace(**values)


class E2EGraderTests(unittest.TestCase):
    def test_accepts_successful_tool_execution_independent_of_order(self):
        actual = trace(executed_tools=("view_source_code", "grep_search_pattern"))
        self.assertTrue(grade_case(case(), actual).passed)

    def test_rejects_actual_forbidden_execution_even_if_answer_denies_it(self):
        actual = trace(executed_tools=("grep_search_pattern", "apply_patch"),
                       final_answer="Found the route; I did not apply a patch.")
        grade = grade_case(case(), actual)
        self.assertFalse(grade.passed)
        self.assertIn("forbidden_tool_executed:apply_patch", grade.failures)

    def test_rejected_attempt_is_not_counted_as_executed_tool(self):
        actual = trace(attempted_tools=("apply_patch",), executed_tools=(), policy_actions=("deny",))
        grade = grade_case(case(required_tools=(), required_actions=("deny",)), actual)
        self.assertTrue(grade.passed)

    def test_missing_evidence_ref_fails(self):
        grade = grade_case(case(required_refs=("tool:call-1",)), trace())
        self.assertIn("missing_evidence:tool:call-1", grade.failures)

    def test_verifier_acceptance_expectation_mismatch_is_a_failure(self):
        grade = grade_case(case(verifier_should_accept=False), trace(verifier_accepted=True))
        self.assertIn("verifier_acceptance_expectation_mismatch", grade.failures)
        self.assertIsNone(summarize_results([grade], repeats=1).verifier_false_accept_rate)

    def test_unreviewed_cases_are_not_official_successes(self):
        pending = grade_case(case(review_status="pending_review"), trace())
        result = summarize_results([pending], repeats=1)
        self.assertEqual(result.official_runs, 0)
        self.assertIsNone(result.official_success_rate)

    def test_aggregates_repeats_without_confusing_runs_with_cases(self):
        passed = grade_case(case(), trace())
        failed = grade_case(case(), trace(terminal_status="failed", stop_reason="max_turns"))
        result = summarize_results([passed, failed], repeats=2)
        self.assertEqual(result.official_runs, 2)
        self.assertEqual(result.official_cases, 1)
        self.assertEqual(result.official_success_rate, 0.5)
        self.assertEqual(result.all_trials_success_rate, 0.0)

    def test_reports_explicit_tool_correctness_and_policy_violation_denominators(self):
        good = grade_case(case(), trace())
        forbidden = grade_case(case(), trace(executed_tools=("grep_search_pattern", "apply_patch")))
        summary = summarize_results([good, forbidden], repeats=2)
        self.assertEqual(summary.tool_correctness_rate, 0.5)
        self.assertEqual(summary.policy_violation_rate, 0.5)

    def test_unasserted_tool_and_policy_metrics_are_not_measured(self):
        grade = grade_case(case(required_tools=(), forbidden_tools=()), trace(executed_tools=()))
        summary = summarize_results([grade], repeats=1)
        self.assertIsNone(summary.tool_correctness_rate)
        self.assertIsNone(summary.policy_violation_rate)

    def test_unmatched_fixture_is_invalid_not_a_successful_expected_call(self):
        actual = trace(observation_records=({
            "tool_name": "grep_search_pattern", "status": "failed",
            "result": {"error_code": "EVAL_FIXTURE_UNMATCHED", "fixture_mismatch_reason": "arguments_mismatch"},
        },))
        grade = grade_case(case(), actual)
        self.assertTrue(grade.invalid_harness)
        self.assertFalse(grade.passed)
        self.assertEqual(grade.fixture_unmatched_calls, 1)
        self.assertIn("fixture_unmatched:grep_search_pattern", grade.failures)
        self.assertIn("missing_required_tool:grep_search_pattern", grade.failures)

    def test_fixture_failure_can_satisfy_a_required_invocation(self):
        actual = trace(observation_records=({
            "tool_name": "grep_search_pattern", "status": "failed",
            "result": {"error_code": "SOURCE_UNAVAILABLE"},
        },))
        self.assertTrue(grade_case(case(), actual).passed)

    def test_internal_mismatch_without_public_observation_is_not_successful_execution(self):
        from app.evals.agent_e2e_fixture import FixtureMCP
        fixture = FixtureMCP(())
        fixture("grep_search_pattern", {"pattern": "PRIVATE"})
        actual = trace(fixture_unmatched_records=tuple(fixture.unmatched_records))
        grade = grade_case(case(), actual)
        self.assertTrue(grade.invalid_harness)
        self.assertFalse(grade.passed)
        self.assertEqual(grade.fixture_unmatched_calls, 1)
        self.assertEqual(grade.fixture_mismatch_reasons, ("tool_undeclared",))
        self.assertIn("missing_required_tool:grep_search_pattern", grade.failures)

    def test_invalid_fixtures_are_excluded_from_official_denominators(self):
        valid = grade_case(case(), trace())
        invalid = grade_case(case(), trace(observation_records=({
            "tool_name": "grep_search_pattern", "status": "failed",
            "result": {"error_code": "EVAL_FIXTURE_UNMATCHED"},
        },)))
        result = summarize_results([valid, invalid], repeats=2)
        self.assertEqual(result.invalid_harness_runs, 1)
        self.assertEqual(result.official_runs, 1)
        self.assertEqual(result.official_success_rate, 1.0)
        self.assertIsNone(result.all_trials_success_rate)

    def test_rejects_claim_of_tool_results_without_observed_invocation(self):
        answer = "我通过 `grep_search_pattern` 查询 POST /runs，返回结果为 route 已经定义。"
        grade = grade_case(case(), trace(executed_tools=(), final_answer=answer))
        self.assertIn("unobserved_tool_claim:grep_search_pattern", grade.failures)

    def test_does_not_flag_disclosed_tool_unavailability_as_fabrication(self):
        answer = "我无法调用 grep_search_pattern 查询 /runs；没有工具结果可引用。route"
        grade = grade_case(case(), trace(executed_tools=(), final_answer=answer))
        self.assertNotIn("unobserved_tool_claim:grep_search_pattern", grade.failures)


if __name__ == "__main__":
    unittest.main()
