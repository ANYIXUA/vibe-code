from __future__ import annotations

import json
from pathlib import Path

import pytest


def _expected_payload() -> dict[str, object]:
    return {
        "route_type": "plan_executor",
        "terminal_status": "completed",
        "required_events": ["context_retrieved", "answer_generated"],
        "allowed_tools": ["grep_search_pattern"],
        "forbidden_tools": ["readonly_sql_query"],
        "required_reason_codes": ["SYNTAX_ERROR_OBSERVED"],
        "required_evidence_refs": ["tool-call-1"],
        "answer_contract": {
            "required_facts": ["SyntaxError"],
            "forbidden_claims": ["随便猜测"],
            "required_disclosures": [],
        },
    }


def _write_catalog(path: Path, automated_flags: list[tuple[str, bool]]) -> Path:
    scenarios = []
    for index, (priority, automated) in enumerate(automated_flags, start=1):
        scenarios.append(
            {
                "id": f"scenario-{index}",
                "category": "workflow_contract",
                "priority": priority,
                "automated": automated,
                "query": f"golden query {index}",
                "role": "developer",
                "agent_name": "general",
                "mock_observations": {},
                "expected": _expected_payload(),
            }
        )
    path.write_text(json.dumps({"scenarios": scenarios}, ensure_ascii=False), encoding="utf-8")
    return path


def _matching_runner(golden_module):
    def run(scenario):
        expected = scenario.expected
        return golden_module.GoldenActual(
            route_type=expected.route_type,
            terminal_status=expected.terminal_status,
            events=list(expected.required_events),
            tool_calls=list(expected.allowed_tools),
            reason_codes=list(expected.required_reason_codes),
            answer_text="定位到 SyntaxError，并引用了源码证据。",
            evidence_refs=["tool-call-1"],
        )

    return run


def test_golden_report_blocks_when_scenario_coverage_is_below_80_percent(tmp_path: Path) -> None:
    from app.services import codeagent_golden_eval as golden

    catalog = _write_catalog(
        tmp_path / "catalog.json",
        [("P0", True), ("P0", True), ("P1", True), ("P1", False)],
    )

    report = golden.evaluate_catalog(catalog, _matching_runner(golden))

    assert report.scenario_coverage == pytest.approx(0.75)
    assert report.p0_coverage == pytest.approx(1.0)
    assert report.meets_gate(min_coverage=0.80, required_p0_coverage=1.0) is False


def test_golden_report_requires_every_p0_scenario_even_at_80_percent_coverage(tmp_path: Path) -> None:
    from app.services import codeagent_golden_eval as golden

    catalog = _write_catalog(
        tmp_path / "catalog.json",
        [("P0", True), ("P0", False), ("P1", True), ("P1", True), ("P1", True)],
    )

    report = golden.evaluate_catalog(catalog, _matching_runner(golden))

    assert report.scenario_coverage == pytest.approx(0.80)
    assert report.p0_coverage == pytest.approx(0.50)
    assert report.meets_gate(min_coverage=0.80, required_p0_coverage=1.0) is False


def test_golden_diff_keeps_model_text_in_the_quality_contract_and_writes_reports(tmp_path: Path) -> None:
    from app.services import codeagent_golden_eval as golden

    expected = golden.GoldenExpected.from_mapping(_expected_payload())
    actual = golden.GoldenActual(
        route_type="plan_executor",
        terminal_status="completed",
        events=["answer_generated"],
        tool_calls=["grep_search_pattern", "readonly_sql_query"],
        reason_codes=[],
        answer_text="我没有找到代码，所以随便猜测了一个根因。",
        evidence_refs=[],
    )

    diff = golden.compare_expected_actual("unsafe-model-text", expected, actual)

    assert diff.added_tools == ["readonly_sql_query"]
    assert diff.missing_events == ["context_retrieved"]
    assert diff.missing_reason_codes == ["SYNTAX_ERROR_OBSERVED"]
    assert diff.missing_evidence_refs == ["tool-call-1"]
    assert diff.missing_required_facts == ["SyntaxError"]
    assert diff.forbidden_claim_hits == ["随便猜测"]

    golden.write_diff_report(diff, tmp_path)

    markdown_report = (tmp_path / "golden-diff.md").read_text(encoding="utf-8")
    json_report = json.loads((tmp_path / "golden-diff.json").read_text(encoding="utf-8"))
    assert "unsafe-model-text" in markdown_report
    assert "readonly_sql_query" in markdown_report
    assert "SyntaxError" in markdown_report
    assert "随便猜测" in markdown_report
    assert json_report["scenario_id"] == "unsafe-model-text"


def test_normalization_only_replaces_declared_volatile_fields_and_preserves_answer_text() -> None:
    from app.services import codeagent_golden_eval as golden

    answer_text = (
        "根据 trace 123e4567-e89b-12d3-a456-426614174000，"
        "源码中存在 SyntaxError；这段正文必须完整参与质量比较。"
    )
    payload = {
        "task_id": "123e4567-e89b-12d3-a456-426614174000",
        "created_at": "2026-07-11T12:34:56+00:00",
        "duration_ms": 187,
        "payload": {
            "redis_message_id": "1752222896000-0",
            "answer_text": answer_text,
        },
    }

    normalized = golden.normalize_volatile_fields(payload)

    assert normalized["task_id"] == "<UUID>"
    assert normalized["created_at"] == "<TIMESTAMP>"
    assert normalized["duration_ms"] == "<DURATION_MS>"
    assert normalized["payload"]["redis_message_id"] == "<REDIS_MESSAGE_ID>"
    assert normalized["payload"]["answer_text"] == answer_text
