"""Offline, read-only simulation on a normalized single-parameter snapshot."""

from decimal import Decimal
import json
import math
from pathlib import Path
import sys


def _identifier(value):
    return (isinstance(value, str) and bool(value) and value.isprintable()
            and not any(c.isspace() or c in "*?[],;，；、|" for c in value))


def _number(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _decide(data, policy):
    if not all(_identifier(data.get(key)) for key in ("event_id", "ne_id", "config_key")):
        return "manual", "invalid_scope"
    if data.get("duplicate_event") is True:
        return "no_action", "duplicate_event"
    if data.get("scope_and_time_verified") is not True or data.get("baseline_approved") is not True:
        return "manual", "unverified_baseline"
    if not all(_identifier(data.get(key)) for key in ("baseline_id", "baseline_version", "current_version")):
        return "manual", "missing_version"
    if data.get("rechecked_version") != data["current_version"]:
        return "manual", "version_conflict"

    if "handoff" in data:
        handoff = data["handoff"]
        if not isinstance(handoff, dict) or any(
            handoff.get(key) != data[key] for key in ("ne_id", "config_key", "baseline_id", "baseline_version")
        ):
            return "manual", "handoff_mismatch"
        refs = handoff.get("evidence_refs")
        verified = data.get("verified_evidence_refs")
        if (not isinstance(refs, list) or not refs or not isinstance(verified, list)
                or not all(_identifier(ref) and ref in verified for ref in refs)):
            return "manual", "unverified_handoff"

    current, target = data.get("current_value"), data.get("baseline_value")
    if not _number(current) or not _number(target) or not _identifier(data.get("unit")):
        return "manual", "incomparable_values"
    if current == target:
        return "no_action", "aligned"
    if data.get("active_exception") is True:
        return "no_action", "active_exception"
    if data.get("recent_or_pending_change") is True:
        return "manual", "related_change"
    if (data.get("active_exception") is not False or data.get("recent_or_pending_change") is not False
            or data.get("duplicate_event") is not False):
        return "manual", "incomplete_history"
    if (data.get("cooldown_passed") is not True or data.get("daily_limit_available") is not True
            or data.get("circuit_open") is not False):
        return "manual", "policy_blocked"

    rule = policy.get(data["config_key"])
    if not isinstance(rule, dict) or rule.get("unit") != data["unit"]:
        return "manual", "no_matching_policy"
    limit = rule.get("max_delta_percent")
    if not _number(limit) or limit < 0 or target == 0:
        return "manual", "undefined_limit"
    actual, baseline, percent = (Decimal(str(v)) for v in (current, target, limit))
    if abs(actual - baseline) * 100 > abs(baseline) * percent:
        return "manual", "delta_exceeded"
    return "would_restore", "eligible_for_preview"


def preview(data, policy):
    decision, reason = _decide(data, policy)
    return {"execution_mode": "shadow", "decision": decision, "reason": reason, "write_executed": False}


if __name__ == "__main__":
    if len(sys.argv) not in (2, 3):
        sys.exit("Usage: preview.py SNAPSHOT.json [SIMULATION_POLICY.json]")
    snapshot = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    rules = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8")) if len(sys.argv) == 3 else {}
    print(json.dumps(preview(snapshot, rules)))
