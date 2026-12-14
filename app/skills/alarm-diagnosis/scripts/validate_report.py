"""Offline structure and cross-reference checks for one MAE report."""

import json
import math
from pathlib import Path
import sys

from jsonschema import Draft202012Validator

SCHEMA = Path(__file__).resolve().parents[1] / "assets/report-schema.json"
VALIDATOR = Draft202012Validator(json.loads(SCHEMA.read_text(encoding="utf-8")))


def _number(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))


def validate_report(report, evidence):
    VALIDATOR.validate(report)
    if report["alarm_id"] != evidence["alarm_id"]:
        raise ValueError("alarm_id mismatch")
    if report["parent_alarm_id"] == report["alarm_id"]:
        raise ValueError("self-referencing alarm")

    records = evidence["records"]
    refs = set(report["parent_evidence_refs"] + report["impact"]["evidence_refs"])
    if report["impact"]["scope"] != "unknown" and not report["impact"]["evidence_refs"]:
        raise ValueError("impact without evidence")

    candidates = {}
    for candidate in report["candidates"]:
        key = candidate["candidate_id"]
        if key in candidates or not key.strip():
            raise ValueError("invalid candidate_id")
        if not math.isfinite(candidate["confidence"]):
            raise ValueError("invalid confidence")
        support = set(candidate["supporting_evidence"])
        counter = set(candidate["contradicting_evidence"])
        if support & counter:
            raise ValueError("conflicting evidence labels")
        refs.update(support, counter)
        candidates[key] = candidate

    for ref in refs:
        if not ref.strip() or ref not in records:
            raise ValueError("unknown evidence reference")
        if not all(records[ref].get(field) for field in ("source", "at", "summary")):
            raise ValueError("incomplete evidence record")

    if report["conclusion"] != "root_cause_found":
        return
    root = candidates.get(report["root_cause_id"])
    if not root or not root["supporting_evidence"]:
        raise ValueError("missing or unsupported root cause")
    handoff = report["recommended_action"]["handoff"]
    if handoff is None:
        return
    if (root["cause_type"] != "config_drift" or root["confidence"] < 0.8
            or root["contradicting_evidence"] or root["missing_evidence"]):
        raise ValueError("selected root is not eligible for handoff")
    if not set(handoff["evidence_refs"]).issubset(root["supporting_evidence"]):
        raise ValueError("unrelated handoff evidence")
    if handoff["ne_id"] != evidence["ne_id"]:
        raise ValueError("unrelated network element")
    linked = [records[ref] for ref in handoff["evidence_refs"]]
    for record in linked:
        if any(record.get(key, evidence[key]) != evidence[key] for key in ("ne_id", "alarm_id")):
            raise ValueError("handoff evidence belongs to another alarm or network element")
    sources = {record["source"] for record in linked}
    if "get_alarm" not in sources or sources.isdisjoint({"get_logs", "get_kpi", "get_change_records"}):
        raise ValueError("handoff lacks alarm or independent corroboration")

    def parameter_record(source):
        matches = [record for record in linked if record["source"] == source]
        if len(matches) != 1:
            raise ValueError("missing or ambiguous parameter evidence")
        record = matches[0]
        if any(record.get(key) != handoff[key] for key in ("ne_id", "config_key")):
            raise ValueError("parameter mismatch")
        return record

    current = parameter_record("get_config")
    baseline = parameter_record("get_baseline")
    if baseline.get("approved") is not True or any(
        baseline.get(key) != handoff[key] for key in ("baseline_id", "baseline_version")
    ):
        raise ValueError("unapproved or mismatched baseline")
    actual, target = current.get("value"), baseline.get("value")
    unit = current.get("unit")
    if (not _number(actual) or not _number(target) or actual == target
            or not isinstance(unit, str) or not unit.strip() or unit != baseline.get("unit")):
        raise ValueError("no comparable drift")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit("Usage: validate_report.py REPORT.json EVIDENCE.json")
    validate_report(*(json.loads(Path(p).read_text(encoding="utf-8")) for p in sys.argv[1:]))
    print("Report structure and evidence links validated.")
