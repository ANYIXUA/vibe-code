from pathlib import Path

from app.services.codeagent_loop_eval import summarize, load_suite, run_trial, recommend, FixtureTools, TaskVerifier
from app.core.config import Settings


def trial(**changes):
    row = {"profile": "tight", "category": "simple_qa", "case_id": "qa", "success": True,
           "turns": 1, "latency_seconds": 1.0, "input_tokens": 100, "output_tokens": 20,
           "total_tokens": 120, "hard_limit_hit": False, "mode": "live"}
    return {**row, **changes}


def test_metrics_include_failed_tasks_in_denominators_and_use_nearest_rank_p95():
    rows = [trial(latency_seconds=float(i), success=i < 18, turns=2,
                  hard_limit_hit=i >= 18) for i in range(1, 21)]
    result = summarize(rows)
    assert result["n"] == 20
    assert result["success_rate"] == 0.85
    assert result["avg_turns"] == 2
    assert result["p95_latency_seconds"] == 19.0
    assert result["avg_total_tokens"] == 120
    assert result["hard_limit_hit_rate"] == 0.15


def test_missing_provider_usage_is_not_reported_as_zero_or_dropped_from_cost():
    result = summarize([trial(), trial(total_tokens=None, input_tokens=None, output_tokens=None)])
    assert result["avg_total_tokens"] is None
    assert result["usage_coverage"] == 0.5
    assert result["n"] == 2


def test_recommendation_prioritizes_success_and_rejects_dominated_budgets():
    rows = [trial(profile="tight", success=False, total_tokens=100),
            trial(profile="balanced", total_tokens=200, latency_seconds=2),
            trial(profile="roomy", total_tokens=300, latency_seconds=3)]
    result = recommend(rows, live=True)
    assert result["simple_qa"]["recommended_profile"] == "balanced"
    assert result["simple_qa"]["pareto_profiles"] == ["balanced"]
    assert recommend(rows, live=False) == {}


def test_no_budget_is_recommended_when_no_task_of_the_type_succeeds():
    result = recommend([trial(profile="tight", success=False), trial(profile="balanced", success=False)], live=True)
    assert result["simple_qa"]["recommended_profile"] is None


def test_empty_source_reads_do_not_satisfy_the_task_verifier():
    suite = load_suite(Path("config/agent_loop_eval.json"))
    case = next(case for case in suite.cases if case.id == "code_cancel").model_copy(
        update={"required_tools": ["view_source_code"]})
    tools = FixtureTools(case)
    tools("view_source_code", {"file_path": "app/fixture_worker.py", "line_start": 500, "line_end": 600})
    assert TaskVerifier(tools).evaluate(None, case.script[-1]["answer"]).accepted is False


def test_structured_answer_must_preserve_factual_relationships_and_observed_sources():
    import json
    suite = load_suite(Path("config/agent_loop_eval.json"))
    qa = next(case for case in suite.cases if case.id == "qa_methods")
    wrong = '```json\n' + json.dumps({"GET": "submit", "POST": "read", "sources": []}) + '\n```'
    assert TaskVerifier(FixtureTools(qa)).evaluate(None, wrong).accepted is False
    case = next(case for case in suite.cases if case.id == "code_cancel")
    tools = FixtureTools(case)
    for step in case.script[:-1]:
        tools(step["tool"], step["arguments"])
    wrong = '```json\n' + json.dumps({"checks": ["before_provider"], "sources": list(case.files)}) + '\n```'
    assert TaskVerifier(tools).evaluate(None, wrong).accepted is False
    wrong = '```json\n' + json.dumps({**case.expected_facts, "sources": ["app/invented.py"]}) + '\n```'
    assert TaskVerifier(tools).evaluate(None, wrong).accepted is False
    assert TaskVerifier(tools).evaluate(None, case.script[-1]["answer"]).accepted is True


def test_pagination_verifier_accepts_equivalent_code_notation_but_rejects_wrong_relationships():
    import json
    suite = load_suite(Path("config/agent_loop_eval.json"))
    case = next(case for case in suite.cases if case.id == "code_pagination")
    tools = FixtureTools(case)
    for step in case.script[:-1]:
        tools(step["tool"], step["arguments"])
    answer = {**case.expected_facts, "caller": "app/fixture_routes.py:list_records",
              "callee": "app/fixture_pages.py:page_records", "next_offset_terms": ["offset", "len(items)"],
              "sources": list(case.files)}
    assert TaskVerifier(tools).evaluate(None, '```json\n' + json.dumps(answer) + '\n```').accepted is True
    for wrong in ({"caller": "app/wrong.py:list_records"}, {"next_offset_terms": ["offset", "limit"]},
                  {"caller": "page_records", "callee": "list_records"}):
        assert TaskVerifier(tools).evaluate(
            None, '```json\n' + json.dumps({**answer, **wrong}) + '\n```').accepted is False


def test_verifier_accepts_source_line_citations_only_for_observed_files():
    import json
    suite = load_suite(Path("config/agent_loop_eval.json"))
    case = next(case for case in suite.cases if case.id == "diagnose_timeout")
    tools = FixtureTools(case)
    for step in case.script[:-1]:
        tools(step["tool"], step["arguments"])
    answer = {**case.expected_facts, "sources": ["app/fixture_gateway.py:1-3", "docs/inventory-latency.md:1"]}
    assert TaskVerifier(tools).evaluate(None, '```json\n' + json.dumps(answer) + '\n```').accepted is True
    answer["sources"] = ["app/unobserved.py:1-3", "docs/inventory-latency.md:1"]
    assert TaskVerifier(tools).evaluate(None, '```json\n' + json.dumps(answer) + '\n```').accepted is False


def test_verifier_rejects_swapped_http_method_meanings_even_when_all_words_are_present(tmp_path):
    suite = load_suite(Path("config/agent_loop_eval.json"))
    case = next(case for case in suite.cases if case.id == "qa_methods").model_copy(update={"script": [
        {"answer": "GET 通常提交或创建资源，POST 通常读取或获取资源。"}]})
    row = run_trial(suite, case, suite.profiles[0], Settings(_env_file=None), tmp_path / "swapped.db", live=False)
    assert row["success"] is False


def test_verifier_rejects_a_contradiction_after_successful_source_reads(tmp_path):
    suite = load_suite(Path("config/agent_loop_eval.json"))
    case = next(case for case in suite.cases if case.id == "code_cancel")
    script = [*case.script[:-1], {"answer": "当前实现只在 provider.run 前检查取消；后面没有任何取消检查，job.save 无条件写入。"}]
    row = run_trial(suite, case.model_copy(update={"script": script}), suite.profiles[-1],
                    Settings(_env_file=None), tmp_path / "contradiction.db", live=False)
    assert row["success"] is False


def test_fixed_catalog_has_all_four_categories_and_no_floating_model_alias():
    suite = load_suite(Path("config/agent_loop_eval.json"))
    assert suite.model == "qwen-plus-2025-12-01"
    assert {case.category for case in suite.cases} == {
        "simple_qa", "multi_tool_diagnosis", "code_analysis", "failure_recovery"}
    assert len(suite.cases) == 8


def test_real_runtime_replay_records_hard_cap_even_when_final_answer_succeeds(tmp_path):
    suite = load_suite(Path("config/agent_loop_eval.json"))
    case = next(case for case in suite.cases if case.id == "code_cancel")
    profile = suite.profiles[0].model_copy(update={"hard_turns": len(case.script), "soft_turns": len(case.script)})
    row = run_trial(suite, case, profile, Settings(_env_file=None), tmp_path / "trial.db", live=False)
    assert row["success"] is True
    assert row["verifier_accepted"] is True
    assert row["hard_limit_hit"] is True
    assert row["turns"] == len(case.script)
    assert row["total_tokens"] is None


def test_checkpoint_recovery_uses_persisted_decisions_and_does_not_duplicate_tools(tmp_path):
    suite = load_suite(Path("config/agent_loop_eval.json"))
    case = next(case for case in suite.cases if case.recovery == "checkpoint")
    row = run_trial(suite, case, suite.profiles[-1], Settings(_env_file=None), tmp_path / "resume.db", live=False)
    assert row["success"] is True
    assert row["restarted"] is True
    assert row["turns"] == len(case.script)
    assert len(row["tool_calls"]) == len(case.script) - 1


def test_success_requires_task_specific_verifier_not_just_a_completed_event(tmp_path):
    suite = load_suite(Path("config/agent_loop_eval.json"))
    case = suite.cases[0].model_copy(update={"script": [{"answer": "I do not know."}]})
    row = run_trial(suite, case, suite.profiles[-1], Settings(_env_file=None), tmp_path / "wrong.db", live=False)
    assert row["success"] is False
    assert row["verifier_accepted"] is False
