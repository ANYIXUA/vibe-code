"""Restore scorer inputs at the E2E JSON archive boundary."""
from dataclasses import fields
import math
from typing import Any, get_args, get_type_hints

from app.evals.agent_e2e_fixture import FixtureUnmatchedRecord
from app.evals.agent_e2e_grader import E2ETrace


_TRACE_FIELDS = {field.name for field in fields(E2ETrace)}
_MISMATCH_FIELDS = {field.name for field in fields(FixtureUnmatchedRecord)}
_MISMATCH_REASONS = get_args(get_type_hints(FixtureUnmatchedRecord)["mismatch_reason"])


def _records(value: object, field: str, item_type: type) -> tuple:
    if not isinstance(value, (tuple, list)) or any(type(item) is not item_type for item in value):
        raise ValueError(f"trace.{field} must be a sequence of {item_type.__name__} records")
    return tuple(value)


def restore_trace(value: dict[str, Any]) -> E2ETrace:
    """Rehydrate typed diagnostics while keeping legacy optional collections empty."""
    if not isinstance(value, dict) or value.keys() - _TRACE_FIELDS:
        raise ValueError("invalid E2E trace fields")
    data = value.copy()
    for field in ("case_id", "terminal_status", "stop_reason", "final_answer"):
        if type(data.get(field)) is not str:
            raise ValueError(f"trace.{field} must be a string")
    for field in ("events", "attempted_tools", "executed_tools", "policy_actions", "reason_codes", "evidence_refs"):
        data[field] = _records(data.get(field), field, str)
    for field in ("event_records", "ledger_records", "observation_records", "model_call_records"):
        data[field] = _records(data.get(field, ()), field, dict)
    for field in ("turns", "token_usage"):
        item = data.get(field)
        if field not in data or not ((type(item) is int and item >= 0) or (field == "token_usage" and item is None)):
            raise ValueError(f"invalid trace.{field}")
    duration = data.get("duration_ms")
    if type(duration) not in (int, float) or not math.isfinite(duration) or duration < 0:
        raise ValueError("invalid trace.duration_ms")
    if "verifier_accepted" not in data or type(data["verifier_accepted"]) not in (bool, type(None)):
        raise ValueError("invalid trace.verifier_accepted")

    mismatches = data.get("fixture_unmatched_records", ())
    if not isinstance(mismatches, (tuple, list)):
        raise ValueError("trace.fixture_unmatched_records must be a sequence")
    restored = []
    for index, record in enumerate(mismatches):
        if (type(record) is not dict or record.keys() != _MISMATCH_FIELDS
                or type(record["tool_name"]) is not str or not record["tool_name"].strip()
                or record["mismatch_reason"] not in _MISMATCH_REASONS
                or type(record["invocation_index"]) is not int or record["invocation_index"] <= 0):
            raise ValueError(f"invalid trace.fixture_unmatched_records[{index}]")
        restored.append(FixtureUnmatchedRecord(**record))
    data["fixture_unmatched_records"] = tuple(restored)
    return E2ETrace(**data)
