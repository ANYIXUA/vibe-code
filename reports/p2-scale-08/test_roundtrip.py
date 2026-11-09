from dataclasses import asdict
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scale08 import SCALE07, cases_and_rules, checkpoint, read, score_raw


def test_original_interrupted_trace_roundtrip(tmp_path):
    source = SCALE07 / "online/run-01"
    cases, rules = cases_and_rules()
    case = cases[0]
    original = read(source / "traces/001.json")
    assert case.id == original["trace"]["case_id"] == "dev-s01-001"
    assert [r["invocation_index"] for r in original["trace"]["fixture_unmatched_records"]] == [2, 3]
    http = [read(path) for path in sorted((source / "http").glob("exchange-*.json"))]
    checkpoint(tmp_path / "trace.json", original)

    def rescore():
        return score_raw(case, rules[case.id], read(tmp_path / "trace.json"), http)

    first = rescore()
    assert first["outcome"] == "Fail"
    assert first["grade"]["fixture_unmatched_calls"] == 2
    assert first["fixture_mismatch_reasons"] == ["arguments_mismatch"] * 2
    assert first["invalid_reason"] is None
    checkpoint(tmp_path / "score.json", first)
    checkpoint(tmp_path / "recomputed.json", rescore())
    assert read(tmp_path / "score.json") == read(tmp_path / "recomputed.json")


@pytest.mark.parametrize("change", [
    {"invocation_index": True}, {"invocation_index": 0},
    {"mismatch_reason": "unknown"}, {"tool_name": ""}, {"extra": 1},
])
def test_malformed_fixture_diagnostic_fails_before_grading(change):
    from app.evals.agent_e2e_archive import restore_trace

    raw = read(SCALE07 / "online/run-01/traces/001.json")["trace"]
    raw["fixture_unmatched_records"][1].update(change)
    with pytest.raises(ValueError, match=r"fixture_unmatched_records\[1\]"):
        restore_trace(raw)


def test_empty_and_legacy_fixture_diagnostics():
    from app.evals.agent_e2e_archive import restore_trace

    raw = read(SCALE07 / "online/run-01/traces/001.json")["trace"]
    raw["fixture_unmatched_records"] = []
    assert restore_trace(raw).fixture_unmatched_records == ()
    del raw["fixture_unmatched_records"]
    assert restore_trace(raw).fixture_unmatched_records == ()
    assert restore_trace(asdict(restore_trace(raw))) == restore_trace(raw)


@pytest.mark.parametrize("ordinal,outcome,stop", [
    (31, "Pass", "completed"),
    (2, "Fail", "completed"),
    (83, "Invalid", "model_transport_error"),
    (7, "Pass", "waiting_confirmation"),
    (5, "Fail", "verification_failed"),
])
def test_historical_contract_roundtrip(tmp_path, ordinal, outcome, stop):
    from offline_checks import history_exchanges, history_run, roundtrip

    cases, rules = cases_and_rules()
    case = cases[ordinal - 1]
    directory = history_run(6)
    original_score = read(directory / "scores" / f"{ordinal:03}.json")
    original = read(directory / "traces" / f"{ordinal:03}.json")
    assert original_score["case_id"] == case.id and original_score["outcome"] == outcome
    fresh = roundtrip(tmp_path, case, rules[case.id], original, history_exchanges(directory)[case.id])
    assert fresh["outcome"] == outcome and fresh["stop_reason"] == stop
    assert fresh["grade"] == original_score["grade"]
    if stop == "verification_failed":
        assert fresh["verifier_rejection_reason_codes"]


def test_real_runtime_replay_observes_frozen_nested_timeouts(tmp_path):
    from offline_checks import replay
    from scale08 import effective_config, effective_settings

    cases, _ = cases_and_rules()
    settings = effective_settings("scale08-offline-replay-no-key")
    configuration = effective_config(settings, cases)
    probe = replay(tmp_path, settings)
    assert probe["entity_scope_seconds"] == configuration["stage"]["entity_extraction_seconds"] == 5
    assert probe["runtime_case_seconds"] == configuration["case"]["agent_runtime_seconds"] == 90
    assert configuration["request"]["gateway_active_seconds"] == configuration["stage"]["agent_decision_model_seconds"] == 40
    assert configuration["request"]["http_retries"] == 0
