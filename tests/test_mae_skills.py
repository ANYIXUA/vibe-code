"""Offline skill selection and MAE contract checks, without a database or live tools."""

import json
from pathlib import Path
import runpy

import pytest
import yaml
from jsonschema import Draft202012Validator, ValidationError

from app.api.routes.code_agent import CodeAgentTaskRequest, _resolve_skill_snapshot
from app.services.codeagent_skills import load_skill


SKILLS = Path(__file__).resolve().parents[1] / "app" / "skills"
ALARM = SKILLS / "alarm-diagnosis"
RESTORE = SKILLS / "config-drift-restore"


def read_yaml(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize(("folder", "query"), [
    (ALARM, "排查 MAE 告警 ALM-001"),
    (RESTORE, "检查 NE-001 的配置漂移"),
])
def test_explicit_selection_and_manifest(folder, query):
    def resolve(**kwargs):
        return _resolve_skill_snapshot(CodeAgentTaskRequest(query=query, **kwargs),
                                       agent_name="general", file_id=None)

    assert resolve() is None
    skill = load_skill(folder.name)
    assert resolve(skill=folder.name) == skill
    header = yaml.safe_load((folder / "SKILL.md").read_text(encoding="utf-8").split("---", 2)[1])
    manifest = read_yaml(folder / "assets/skill.yaml")
    assert manifest["name"] == skill["name"] == folder.name
    assert manifest["version"] == skill["version"]
    assert manifest["execution_mode"] == header["metadata"]["execution_mode"]
    tools = manifest["permissions"]["tools"]
    assert {tool for tool, policy in tools.items() if policy == "allow"} == set(header["allowed-tools"])
    assert all(step["tool"] in header["allowed-tools"] for step in manifest["steps"] if "tool" in step)
    assert all(step["type"] in {"read", "decide", "report"} for step in manifest["steps"])
    if folder == RESTORE:
        assert manifest["execution_mode"] == "shadow"
        assert manifest["permissions"]["writable_keys"] == []
        for tool in ("mae_update_config", "backup_ne_config", "snapshot_config"):
            assert tools[tool] == "deny"


def test_skill_selection_remains_allowlisted():
    with pytest.raises(KeyError):
        load_skill("../alarm-diagnosis")
    assert _resolve_skill_snapshot(CodeAgentTaskRequest(query="写一个旅游助手"),
                                   agent_name="general", file_id=None)["name"] == "code-write"


ALARM_CASES = read_yaml(ALARM / "assets/evals/cases.yaml")
RESTORE_CASES = read_yaml(RESTORE / "assets/evals/cases.yaml")
validate_report = runpy.run_path(str(ALARM / "scripts/validate_report.py"))["validate_report"]
preview = runpy.run_path(str(RESTORE / "scripts/preview.py"))["preview"]


def fixture_json(folder, path):
    return json.loads((folder / "assets/evals" / path).read_text(encoding="utf-8"))


@pytest.fixture
def diagnosis():
    return (fixture_json(ALARM, ALARM_CASES["report"]), fixture_json(ALARM, ALARM_CASES["evidence"]))


def test_schema_is_valid():
    schema = json.loads((ALARM / "assets/report-schema.json").read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)


@pytest.mark.parametrize("case", ALARM_CASES["cases"], ids=lambda case: case["id"])
def test_diagnosis_reports(diagnosis, case):
    report, evidence = diagnosis
    report.update(case.get("report", {}))
    evidence["records"].update(case.get("records", {}))
    if case["valid"]:
        validate_report(report, evidence)
    else:
        with pytest.raises((ValueError, ValidationError)):
            validate_report(report, evidence)


@pytest.mark.parametrize("change", [
    {"cause_type": "hardware_fault"}, {"confidence": 0.79},
    {"missing_evidence": ["时间窗口"]}, {"supporting_evidence": ["EV-001"]},
])
def test_another_qualified_candidate_cannot_authorize_handoff(diagnosis, change):
    report, evidence = diagnosis
    report["candidates"].append(dict(report["candidates"][0], candidate_id="C002", **change))
    report["root_cause_id"] = "C002"
    with pytest.raises(ValueError):
        validate_report(report, evidence)


@pytest.mark.parametrize("change", [
    {"approved": False}, {"value": 110}, {"baseline_version": "2"},
    {"ne_id": "NE-002"}, {"config_key": "other"}, {"unit": "s"},
])
def test_handoff_checks_actual_evidence(diagnosis, change):
    report, evidence = diagnosis
    evidence["records"]["EV-003"].update(change)
    with pytest.raises(ValueError):
        validate_report(report, evidence)


@pytest.mark.parametrize(("current", "target"), [
    ([110], [100]), ("", "100"), (float("nan"), 100.0), (True, False),
])
def test_handoff_rejects_non_numeric_or_invalid_values(diagnosis, current, target):
    report, evidence = diagnosis
    evidence["records"]["EV-002"]["value"] = current
    evidence["records"]["EV-003"]["value"] = target
    with pytest.raises(ValueError):
        validate_report(report, evidence)


def test_handoff_compares_numeric_values_across_json_number_formats(diagnosis):
    report, evidence = diagnosis
    evidence["records"]["EV-002"]["value"] = 110.0
    validate_report(report, evidence)


@pytest.mark.parametrize("omitted", ["EV-001", "EV-004"])
def test_config_difference_alone_is_not_causal_evidence(diagnosis, omitted):
    report, evidence = diagnosis
    report["candidates"][0]["supporting_evidence"].remove(omitted)
    report["recommended_action"]["handoff"]["evidence_refs"].remove(omitted)
    with pytest.raises(ValueError):
        validate_report(report, evidence)


@pytest.mark.parametrize("ref", ["EV-001", "EV-004"])
@pytest.mark.parametrize("field", ["ne_id", "alarm_id"])
def test_handoff_rejects_unrelated_observations(diagnosis, ref, field):
    report, evidence = diagnosis
    evidence["records"][ref][field] = "unrelated"
    with pytest.raises(ValueError):
        validate_report(report, evidence)


@pytest.fixture
def simulation():
    return (fixture_json(RESTORE, RESTORE_CASES["snapshot"]), fixture_json(RESTORE, RESTORE_CASES["policy"]))


@pytest.mark.parametrize("case", RESTORE_CASES["cases"], ids=lambda case: case["id"])
def test_restore_previews(simulation, case):
    data, policy = simulation
    data.update(case.get("override", {}))
    assert preview(data, policy) == dict(case["expect"], execution_mode="shadow", write_executed=False)


def test_diagnosis_handoff_only_allows_preview_after_recheck(diagnosis, simulation):
    report, evidence = diagnosis
    validate_report(report, evidence)
    data, policy = simulation
    data["handoff"] = report["recommended_action"]["handoff"]
    assert preview(data, {})["decision"] == "manual"
    assert preview(data, policy)["decision"] == "would_restore"
    assert preview(dict(data, baseline_version="2"), policy)["reason"] == "handoff_mismatch"
    aligned = dict(data, baseline_version="2", current_value=data["baseline_value"])
    assert preview(aligned, policy)["decision"] == "manual"
    assert preview(dict(data, verified_evidence_refs=[]), policy)["reason"] == "unverified_handoff"


@pytest.mark.parametrize("scope", ["NE-1\nNE-2", "NE-1;NE-2", "NE-1，NE-2", "NE-1 NE-2"])
def test_preview_rejects_multi_value_scope(simulation, scope):
    data, policy = simulation
    assert preview(dict(data, ne_id=scope), policy)["reason"] == "invalid_scope"
