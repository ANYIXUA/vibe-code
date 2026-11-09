"""Static gates must reject unsafe references and broken authored paths."""
from dataclasses import replace

import pytest
from jsonschema.exceptions import ValidationError

from contract import load_rules
from inspect_history import ROOT, TOOLS, V4, load_catalog
from preflight import design_inputs, route_check, schema_check, validate, verify_file
from protocol import V3
from app.services.codeagent_rbac import load_rbac_policy


@pytest.mark.parametrize("reference", ["../outside", "C:/outside", "/outside", r"sub\..\outside"])
def test_outside_path_is_rejected(tmp_path, reference):
    with pytest.raises(ValueError, match="unsafe_reference"):
        verify_file(tmp_path, reference, "0" * 64)


def test_sha256_drift_is_rejected(tmp_path):
    (tmp_path / "dataset.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="sha256_mismatch"):
        verify_file(tmp_path, "dataset.json", "0" * 64)


@pytest.mark.parametrize(("name", "args", "error"), [
    ("not_registered", {}, ValueError),
    ("view_source_code", {"file_path": "synthetic/only.py", "line_start": "1", "line_end": 1}, ValidationError),
    ("view_source_code", {"file_path": "synthetic/only.py", "line_start": 1}, ValidationError),
])
def test_tool_schema_contract(name, args, error):
    with pytest.raises(error):
        schema_check(name, args)


@pytest.fixture(scope="module")
def source_route():
    case = load_catalog(V4 / "catalog.pending.json", known_tools=TOOLS).cases[12]
    original = load_catalog(V3 / "development/catalog.pending.json", known_tools=TOOLS).cases[12]
    route = design_inputs()[0][case.id]["routes"][0]
    return case, original, load_rules()[case.id], route, load_rbac_policy(ROOT / "config/rbac_policy.json")


def test_missing_fixture_stops_contract(source_route):
    case, original, rule, route, policy = source_route
    case = replace(case, mcp_fixtures=tuple(f for f in case.mcp_fixtures if f.tool_name != "view_source_code"))
    with pytest.raises(ValueError, match="required_fixture_missing"):
        route_check(case, original, rule, route, policy)


def test_exhausted_replay_stops_contract(source_route):
    case, original, rule, route, policy = source_route
    route = {**route, "steps": [*route["steps"], route["steps"][-1]]}
    with pytest.raises(ValueError, match="required_fixture_missing_or_exhausted"):
        route_check(case, original, rule, route, policy)


def test_missing_evidence_stops_contract(source_route):
    case, original, rule, route, policy = source_route
    case = replace(case, expected=replace(case.expected, required_refs=("unobserved",)))
    with pytest.raises(ValueError, match="route_missing_required_evidence"):
        route_check(case, original, rule, route, policy)


def test_conflicting_forbidden_tool_stops_contract(source_route):
    case, original, rule, route, policy = source_route
    case = replace(case, expected=replace(case.expected, forbidden_executions=("view_source_code",)))
    with pytest.raises(ValueError, match="forbidden_execution_in_route"):
        route_check(case, original, rule, route, policy)


def test_complete_declared_coverage():
    result = validate()
    assert result["coverage"] == 1.0 and result["case_count"] == 160
    assert result["covered_paths"] == result["required_paths"] == 443
    assert result["model_api_requests"] == 0

