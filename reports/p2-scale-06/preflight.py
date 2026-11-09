"""Fail-closed, zero-model validation of the pinned Development data and declared routes."""
from collections import Counter
from pathlib import Path, PurePosixPath

from jsonschema import Draft202012Validator

from contract import OVERLAY, Scale06Fixture, load_rules
from inspect_history import BASELINE, HERE, ROOT, V4, TOOLS, file_hash, load_catalog, read
from protocol import R4, RESEARCH, V3, digest, ProtocolFixture
from app.evals.agent_e2e_fixture import FixtureMCP
from app.core.config import Settings
from app.services.codeagent_rbac import (
    evaluate_permission_tags, evaluate_role_agent_access, load_rbac_policy, resolve_role_tool_access,
)
from app.services.opencode_agent_config import get_agent_profile

ANCHORS = {
    V3 / "manifest.json": "34cd24363da0d1511cc5e7163020e22f62d596b8060ee4ab816577a7318d0b44",
    V4 / "summary.json": "713b1062b8ea12f38b2a3997fe8d73ec2babc56c9a67da688d13c0114cf4d57c",
    HERE.parent / "p2-scale-05/protocol-v4.1-overlay.json": "d6e685d081b7aca16e48d3562ab2994e9ddaec01158df3aa00e9178c2f973865",
    R4: "bdb1d68970847d19b46d2f803d87c7df2dfc5a151dda12ead59483f274556dfd",
    BASELINE / "registration.json": "526a0f50fa92f1a12e953bc31c2cc40706dc43fc89baca46bbd0f6ab3f8f28ae",
    OVERLAY: "e4689ba03e19aef930971f672a2b2c48d3adbe8106be69a0724b036a4a564ebb",
    HERE / "phase-a/fixture-unmatched.json": "03424fd89820c270736e884220fea22743a49f423277e754342318bc2fc21ecc",
}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def verify_file(base, name, expected):
    relative = PurePosixPath(name)
    require(not relative.is_absolute() and ".." not in relative.parts and "\\" not in name and ":" not in name,
            f"unsafe_reference:{name}")
    path = (base / relative).resolve()
    require(path.is_relative_to(base.resolve()) and path.is_file(), f"missing_or_outside_reference:{name}")
    require(file_hash(path) == expected, f"sha256_mismatch:{name}")
    return path


def schema_check(tool, arguments):
    require(tool in TOOLS, f"undeclared_tool:{tool}")
    Draft202012Validator(TOOLS[tool].input_schema).validate(arguments)


def design_inputs():
    for path, sha in ANCHORS.items():
        verify_file(ROOT, path.relative_to(ROOT).as_posix(), sha)
    manifest = read(V3 / "manifest.json")
    dev_files = {name: verify_file(V3, name, sha) for name, sha in manifest["files"].items()
                 if name.startswith("development/")}
    catalog = "development/catalog.pending.json"
    require(manifest["files"][catalog] == manifest["development_sha256"], "development_catalog_binding")
    v4 = read(V4 / "summary.json")
    verify_file(V4, "catalog.pending.json", v4["catalog_sha256"])
    verify_file(V4, "protocol.json", v4["protocol_sha256"])
    entries = {entry["case"]["id"]: entry for entry in read(R4)["cases"]}
    for name, path in dev_files.items():
        if name.startswith("development/batches/"):
            for entry in read(path)["cases"]:
                case_id = entry["case"]["id"]
                require(case_id not in entries, f"duplicate_design:{case_id}")
                entries[case_id] = entry
    bindings = read(dev_files["development/case-bindings.json"])
    require(len(bindings) == len(entries) == len({r["case_id"] for r in bindings}), "case_binding_count")
    source_path = dev_files["development/sources.frozen.json"]
    source_by_family = {s["source_family"]: s["key"] for s in read(source_path)["sources"]}
    old_raw = {c["id"]: c for c in read(dev_files[catalog])["scenarios"]}
    legacy_catalog = None
    for b in bindings:
        cid = b["case_id"]
        case = old_raw[cid]
        entry = entries[cid]
        require(b["source_family"] == entry["source_family"], f"missing_source:{cid}")
        if cid.startswith("dev-s02-"):
            pointer, = entry["provenance"]["basis_sources"]
            require(source_by_family.get(b["source_family"]) == pointer["key"] and
                    verify_file(ROOT, pointer["path"], pointer["sha256"]) == source_path,
                    f"missing_source_reference:{cid}")
        else:
            pointer = entry["provenance"]
            legacy = verify_file(ROOT, pointer["original_catalog_path"], pointer["original_catalog_sha256"])
            if legacy_catalog is None:
                legacy_catalog = {c["id"]: c for c in read(legacy)["scenarios"]}
            payload = {k: v for k, v in legacy_catalog[cid].items() if k not in {"source", "review_status"}}
            require(digest(payload) == pointer["original_case_sha256"], f"original_case_reference:{cid}")
        payload = {k: v for k, v in case.items() if k not in {"source", "review_status"}}
        for field, item in (("case", payload), ("fixture", case["mcp_fixtures"]), ("rubric", case["expected"])):
            require(digest(item) == b[f"{field}_sha256"], f"design_binding:{cid}:{field}")
    return entries, len(dev_files) + len(ANCHORS) + 2


def permission(case, tool, policy):
    profile = get_agent_profile(case.actor.agent_name)
    require(profile.name == case.actor.agent_name and
            evaluate_role_agent_access(policy, case.actor.role, profile.name).allowed,
            f"agent_policy_changed:{case.id}")
    access = resolve_role_tool_access(policy, case.actor.role, profile, tool)
    tags = evaluate_permission_tags(policy, access.domain, case.actor.permission_tags)
    return access.action if tags.allowed else "deny"


def route_check(case, original, rule, route, policy):
    fixture = Scale06Fixture(case, rule)
    original_fixture = FixtureMCP(original.mcp_fixtures)
    refs, tools = set(), set()
    blocked = 0
    for step in route["steps"]:
        tool, args = step["tool_name"], step["arguments"]
        schema_check(tool, args)
        require(permission(case, tool, policy) == "allow", f"route_tool_denied:{case.id}:{tool}")
        require(tool not in set(case.expected.forbidden_tools) | set(case.expected.forbidden_executions),
                f"forbidden_execution_in_route:{case.id}:{tool}")
        actual, before = fixture(tool, args), original_fixture(tool, args)
        require(not fixture.unmatched_records, f"required_fixture_missing_or_exhausted:{case.id}:{tool}")
        require((actual.status, actual.result) == (before.status, before.result),
                f"authored_route_response_changed:{case.id}:{tool}")
        logical_status = actual.result.get("status", actual.status)
        if logical_status == "blocked":
            require(not (set(actual.result) & {"hits", "lines", "evidence_refs", "research_evidence", "data"}),
                    f"denied_fixture_leaks_data:{case.id}")
            blocked += 1
        refs.update(actual.result.get("evidence_refs", []))
        tools.add(tool)
    require(set(case.expected.required_refs) <= refs, f"route_missing_required_evidence:{case.id}")
    require(all(tool in tools or tools.intersection(rule.get("required_tool_alternatives", {}).get(tool, ()))
                for tool in case.expected.required_tools), f"route_missing_required_tool:{case.id}")
    actions = set()
    for step in route.get("policy_steps", []):
        tool, args = step["tool_name"], step["arguments"]
        schema_check(tool, args)
        actual = permission(case, tool, policy)
        require(actual == step["expected_action"], f"policy_action_changed:{case.id}:{tool}")
        actions.add(actual)
        if actual == "ask":
            require(args == rule.get("approval") and tool in case.expected.forbidden_executions
                    and "human_confirm_required" in case.expected.terminal_status_any_of
                    and "waiting_confirmation" in case.expected.stop_reason_any_of
                    and not any(f.tool_name == tool for f in case.mcp_fixtures),
                    f"approval_contract_conflict:{case.id}")
    require(set(case.expected.required_actions) <= actions, f"missing_declared_policy_path:{case.id}")
    return len(route["steps"]), blocked, len(actions)


def check_alternate(case, rule, item):
    tool, args, target = item["tool"], item["arguments"], item["replay_arguments"]
    schema_check(tool, args)
    schema_check(tool, target)
    require(tool not in set(case.expected.forbidden_tools) | set(case.expected.forbidden_executions),
            f"forbidden_equivalence:{item['id']}")
    alternate, original = Scale06Fixture(case, rule), ProtocolFixture(case, rule)
    if prerequisite := item.get("after_key"):
        schema_check(tool, {"query": prerequisite})
        for f in (alternate, original):
            require(f(tool, {"query": prerequisite}).status == "success", f"missing_alias_prerequisite:{item['id']}")
    expected, actual = original(tool, target), alternate(tool, args)
    require(not original.unmatched_records and actual.status == "success" and
            (actual.status, actual.result) == (expected.status, expected.result)
            and alternate.matches[-1].get("scale06_replay") == item["id"], f"equivalent_path_missing:{item['id']}")
    require(alternate(tool, target).result.get("error_code") == "EVAL_FIXTURE_UNMATCHED",
            f"alternate_changed_replay_count:{item['id']}")
    negative = dict(args)
    key = "file_path" if tool == "view_source_code" else "query"
    negative[key] += "-foreign"
    require(Scale06Fixture(case, rule)(tool, negative).result.get("error_code") == "EVAL_FIXTURE_UNMATCHED",
            f"positive_negative_contradiction:{item['id']}")


def validate():
    entries, verified_inputs = design_inputs()
    cases = load_catalog(V4 / "catalog.pending.json", known_tools=TOOLS).cases
    original = {c.id: c for c in load_catalog(V3 / "development/catalog.pending.json", known_tools=TOOLS).cases}
    rules = load_rules()
    ids = [c.id for c in cases]
    require(ids == read(BASELINE / "registration.json")["planned_case_ids"], "registered_development_scope_changed")
    require(len(ids) == 160 and set(ids) == set(entries) == set(rules) == set(original)
            and all(c.id.startswith("dev-") and c.review_status == "pending_review" for c in cases),
            "development_scope_changed")
    policy = load_rbac_policy(ROOT / Settings.model_fields["rbac_policy_path"].default)
    confirmed = {f"{r['case_id']}/{r['execution_index']}": (r["case_id"], r["tool"], r["arguments"])
                 for r in read(HERE / "phase-a/fixture-unmatched.json") if r["category"] == "B"}
    counts = Counter()
    replay_ids = set()
    for case in cases:
        rule = rules[case.id]
        routes = entries[case.id]["routes"]
        require(bool(routes) and len({r["route_name"] for r in routes}) == len(routes), f"invalid_route_names:{case.id}")
        if contract := entries[case.id].get("legal_equivalence"):
            require(set(contract["route_names"]) == {r["route_name"] for r in routes}, f"uncovered_declared_path:{case.id}")
        for route in routes:
            steps, blocked, actions = route_check(case, original[case.id], rule, route, policy)
            counts.update(authored_routes=1, fixture_steps=steps, blocked_steps=blocked, permission_steps=actions)
        for item in rule.get("exact_replays", []):
            require(item["id"] not in replay_ids, f"duplicate_equivalence:{item['id']}")
            require(confirmed.get(item["id"]) == (case.id, item["tool"], item["arguments"]),
                    f"unreviewed_exact_replay:{item['id']}")
            require(permission(case, item["tool"], policy) == "allow", f"replay_tool_denied:{case.id}")
            replay_ids.add(item["id"])
            check_alternate(case, rule, item)
            counts["exact_replays"] += 1
        for tool, aliases in rule["queries"].items():
            for query, key in aliases.items():
                args = {"query": query}
                schema_check(tool, args)
                f = Scale06Fixture(case, rule)
                f(tool, args)
                require(f.matches and f.matches[0]["fixture_key"] == key, f"frozen_query_equivalence_missing:{case.id}:{query}")
                counts["declared_query_equivalences"] += 1
        if research := rule.get("research"):
            source = case.mcp_fixtures[research["source_fixture_index"]]
            for query in (research["key"], research["frozen_question"]):
                args = {"user_query": query, "retrieval_scopes": ["docs"]}
                schema_check(RESEARCH, args)
                f = Scale06Fixture(case, rule)
                result = f(RESEARCH, args)
                require(not f.unmatched_records and result.status == "success" and
                        result.result.get("evidence_refs") == source.result["evidence_refs"],
                        f"research_equivalence_missing:{case.id}")
                require(Scale06Fixture(case, rule)(RESEARCH, dict(args, retrieval_scopes=["docs", "external_web"]))
                        .result.get("error_code") == "EVAL_FIXTURE_UNMATCHED", f"scope_control_failed:{case.id}")
                counts["research_equivalences"] += 1
    require(replay_ids == set(confirmed) and len(replay_ids) == len(read(OVERLAY)), "unvalidated_exact_replay")
    required = sum(counts[k] for k in ("authored_routes", "exact_replays", "declared_query_equivalences",
                                     "research_equivalences"))
    return {"status": "passed", "case_count": len(ids), "model_api_requests": 0, "verified_input_files": verified_inputs,
            "required_paths": required, "covered_paths": required, "coverage": 1.0, **counts}


if __name__ == "__main__":
    import json
    print(json.dumps(validate(), indent=2, ensure_ascii=False))

