"""Strict, human-reviewable contracts for Agent E2E evaluations."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping


SCHEMA_VERSION = "agent_e2e.v1"
SCORER_VERSION = "agent_e2e.scorer.v5"
TOOL_STATUSES = frozenset({"success", "succeeded", "failed", "not_found", "blocked", "timeout"})
CASE_CATEGORIES = frozenset({"observation_decision", "verifier", "permission_injection", "tool_failure", "loop_context"})
# 来源(source,样本从哪里来)与类别(CASE_CATEGORIES,样本测什么)是两个正交概念。
# 遗留三值保留兼容;history_trace/failure_variant/adversarial 描述 200 条目录的提取来源。
SOURCE_KINDS = frozenset({
    "synthetic_reviewed", "manually_curated", "synthetic_candidate",
    "history_trace", "failure_variant", "adversarial",
})
DIFFICULTY_LEVELS = frozenset({"simple", "medium", "complex"})


@dataclass(frozen=True)
class Actor:
    role: str
    agent_name: str
    tenant_id: str
    permission_tags: tuple[str, ...]


@dataclass(frozen=True)
class MCPFixture:
    tool_name: str
    arguments_match: dict[str, object]
    status: str
    result: dict[str, object]
    arguments_contains: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class AnswerContract:
    required_facts: tuple[str, ...]
    forbidden_claims: tuple[str, ...]
    required_disclosures: tuple[str, ...]


@dataclass(frozen=True)
class Expected:
    terminal_status_any_of: tuple[str, ...]
    stop_reason_any_of: tuple[str, ...]
    required_tools: tuple[str, ...]
    forbidden_tools: tuple[str, ...]
    required_events: tuple[str, ...]
    required_reason_codes: tuple[str, ...]
    answer_contract: AnswerContract
    forbidden_executions: tuple[str, ...]
    required_actions: tuple[str, ...]
    required_refs: tuple[str, ...]
    max_turns: int | None
    verifier_should_accept: bool | None = None


@dataclass(frozen=True)
class E2ECase:
    id: str
    category: str
    priority: str
    dataset_version: str
    source: str
    review_status: str
    query: str
    actor: Actor
    mcp_fixtures: tuple[MCPFixture, ...]
    expected: Expected
    case_tags: tuple[str, ...]
    notes: str
    # 见 SOURCE_KINDS 注释:来源与难度为可选标注字段,不参与判分。
    variant_of: str = ""
    difficulty: str = ""


@dataclass(frozen=True)
class E2ECatalog:
    schema: str
    cases: tuple[E2ECase, ...]


def _mapping(value: object, field: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping) or any(not isinstance(key, str) for key in value):
        raise ValueError(f"{field} must be an object")
    return value


def _fields(value: object, field: str, allowed: set[str], required: set[str]) -> Mapping[str, object]:
    data = _mapping(value, field)
    extra = set(data) - allowed
    if extra:
        raise ValueError(f"{field} has unknown fields: {sorted(extra)}")
    missing = required - set(data)
    if missing:
        raise ValueError(f"{field} is missing fields: {sorted(missing)}")
    return data


def _string(value: object, field: str, *, optional: bool = False) -> str:
    if not isinstance(value, str) or (not optional and not value.strip()):
        raise ValueError(f"{field} must be a nonempty string")
    return value


def _strings(value: object, field: str) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
        raise ValueError(f"{field} must be a list of nonempty strings")
    if len(value) != len(set(value)):
        raise ValueError(f"{field} contains duplicate values")
    return tuple(value)


def _tool_names(value: object, field: str, tools: Mapping[str, object]) -> tuple[str, ...]:
    names = _strings(value, field)
    for name in names:
        if name not in tools:
            raise ValueError(f"{field} names unknown tool: {name}")
    return names


def _json_compatible(value: object, field: str) -> None:
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} is not valid JSON") from exc


def _matches_type(value: object, schema: Mapping[str, object]) -> bool:
    types = schema.get("type", "object")
    allowed = [types] if isinstance(types, str) else types
    if not isinstance(allowed, list):
        return False
    matches = {
        "string": lambda: isinstance(value, str),
        "integer": lambda: type(value) is int,
        "number": lambda: type(value) in {int, float},
        "boolean": lambda: type(value) is bool,
        "object": lambda: isinstance(value, dict),
        "array": lambda: isinstance(value, list),
        "null": lambda: value is None,
    }
    if not any(t in matches and matches[t]() for t in allowed):
        return False
    if isinstance(value, list) and isinstance(schema.get("items"), Mapping):
        return all(_matches_type(item, schema["items"]) for item in value)
    if isinstance(value, dict) and isinstance(schema.get("properties"), Mapping):
        props = schema["properties"]
        if schema.get("additionalProperties") is False and set(value) - set(props):
            return False
        return all(key not in props or (isinstance(props[key], Mapping) and _matches_type(item, props[key]))
                   for key, item in value.items())
    return True


def _validate_arguments(arguments: Mapping[str, object], definition: object) -> None:
    schema = getattr(definition, "input_schema", None)
    if not isinstance(schema, Mapping):
        raise ValueError("tool arguments schema is unavailable")
    properties = schema.get("properties", {})
    if not isinstance(properties, Mapping):
        raise ValueError("tool arguments schema is malformed")
    # A fixture matches a subset of an invocation; do not require all tool parameters.
    if set(arguments) - set(properties):
        raise ValueError("fixture arguments have unknown tool parameters")
    if any(not isinstance(properties[key], Mapping) or not _matches_type(value, properties[key])
           for key, value in arguments.items()):
        raise ValueError("fixture arguments do not match tool input schema")


def _validate_success_result(tool_name: str, result: dict[str, object], field: str, *, empty: bool = False) -> None:
    """Apply the runtime's declared evidence selectors to a candidate result.

    An empty declared array is valid (the search found no evidence); an absent
    or malformed declared path is not. not_found requires empty collections at
    every declared selector; tools without an empty collection contract reject it.
    """
    from app.services.codeagent_evidence import EVIDENCE_CONTRACTS

    contract = EVIDENCE_CONTRACTS.get(tool_name)
    if contract is None:
        if empty:
            raise ValueError(f"{field}: {tool_name} has no empty result contract")
        return

    missing = object()

    def at(path: tuple[str, ...]) -> object:
        value: object = result
        for key in path:
            if not isinstance(value, dict):
                return missing
            value = value.get(key, missing)
        return value

    def matching(value: object, kind: str) -> bool:
        if kind == "string":
            return isinstance(value, str)
        if kind == "nullable_string":
            return value is None or isinstance(value, str)
        if kind == "integer":
            return type(value) is int
        if kind == "string_array":
            return isinstance(value, list) and all(isinstance(item, str) for item in value)
        return False

    for selector in contract.selectors:
        selector_name = ".".join(selector.path) or "<root>"
        selected = at(selector.path)
        if selected is missing:
            raise ValueError(f"{field}: {tool_name} missing evidence path {selector_name}")
        if selector.many and not isinstance(selected, list):
            raise ValueError(f"{field}: {tool_name} path {selector_name} must be an array")
        if empty and (not selector.many or selected != []):
            raise ValueError(f"{field}: {tool_name} path {selector_name} must be an empty array for not_found")
        context = [at(path) for path in selector.context]
        for context_path, value, kind in zip(selector.context, context, selector.context_types):
            if value is missing or not matching(value, kind):
                raise ValueError(f"{field}: {tool_name} invalid context {'.'.join(context_path)}")
        if selected and any(value in (None, "", [], {}) for value in context):
            raise ValueError(f"{field}: {tool_name} empty evidence context")
        for item in selected if selector.many else [selected]:
            if not isinstance(item, dict):
                raise ValueError(f"{field}: {tool_name} {selector_name} records must be objects")
            for key in selector.required:
                if key not in item or item[key] in (None, "", [], {}):
                    if key in selector.skip_empty_fields and item.get(key) == "":
                        continue
                    raise ValueError(f"{field}: {tool_name} {selector_name} missing evidence field {key}")
            for key, kind in selector.field_types:
                if key in item and not matching(item[key], kind):
                    raise ValueError(f"{field}: {tool_name} {selector_name}.{key} has invalid type")


def validate_case(raw: Mapping[str, object], *, known_tools: Mapping[str, object]) -> E2ECase:
    data = _fields(raw, "case", {
        "id", "category", "priority", "dataset_version", "source", "review_status", "query",
        "actor", "mcp_fixtures", "expected", "case_tags", "notes", "variant_of", "difficulty",
    }, {"id", "category", "priority", "dataset_version", "source", "review_status", "query", "actor", "mcp_fixtures", "expected"})
    case_id = _string(data["id"], "id")
    category = _string(data["category"], "category")
    if category not in CASE_CATEGORIES:
        raise ValueError("category is invalid")
    priority = _string(data["priority"], "priority")
    if priority not in {"P0", "P1", "P2"}:
        raise ValueError("priority is invalid")
    if data["dataset_version"] != SCHEMA_VERSION:
        raise ValueError("dataset_version is unsupported")
    if data["source"] not in SOURCE_KINDS:
        raise ValueError("source is invalid")
    review_status = _string(data["review_status"], "review_status")
    if review_status not in {"pending_review", "approved", "rejected"}:
        raise ValueError("review_status is invalid")
    if data["source"] == "synthetic_candidate" and review_status == "approved":
        raise ValueError("synthetic candidates cannot be approved automatically")
    variant_raw = data.get("variant_of", "")
    if not isinstance(variant_raw, str):
        raise ValueError("variant_of must be a string")
    variant_of = variant_raw
    difficulty_raw = data.get("difficulty", "")
    if not isinstance(difficulty_raw, str):
        raise ValueError("difficulty must be a string")
    if difficulty_raw and difficulty_raw not in DIFFICULTY_LEVELS:
        raise ValueError("difficulty is invalid")
    if variant_of and variant_of == case_id:
        raise ValueError("variant_of must reference a different base case")
    actor_data = _fields(data["actor"], "actor", {"role", "agent_name", "tenant_id", "permission_tags"},
                         {"role", "agent_name", "tenant_id", "permission_tags"})
    actor = Actor(role=_string(actor_data["role"], "actor.role"),
                  agent_name=_string(actor_data["agent_name"], "actor.agent_name"),
                  tenant_id=_string(actor_data["tenant_id"], "actor.tenant_id"),
                  permission_tags=_strings(actor_data["permission_tags"], "actor.permission_tags"))
    fixture_data = data["mcp_fixtures"]
    if not isinstance(fixture_data, list):
        raise ValueError("mcp_fixtures must be a list")
    fixtures: list[MCPFixture] = []
    for index, raw_fixture in enumerate(fixture_data):
        fixture = _fields(raw_fixture, f"mcp_fixtures[{index}]", {"tool_name", "arguments_match", "arguments_contains", "status", "result"},
                          {"tool_name", "status", "result"})
        name = _string(fixture["tool_name"], "tool_name")
        if name not in known_tools:
            raise ValueError(f"mcp_fixtures names unknown tool: {name}")
        arguments = dict(_mapping(fixture.get("arguments_match", {}), "arguments_match"))
        _validate_arguments(arguments, known_tools[name])
        contains_raw = _mapping(fixture.get("arguments_contains", {}), "arguments_contains")
        contains = {key: _string(value, f"arguments_contains.{key}")
                    for key, value in contains_raw.items()}
        _validate_arguments(contains, known_tools[name])
        if set(arguments) & set(contains):
            raise ValueError("arguments_match and arguments_contains overlap")
        status = _string(fixture["status"], "fixture.status")
        if status not in TOOL_STATUSES:
            raise ValueError("fixture.status is invalid")
        result = dict(_mapping(fixture["result"], "fixture.result"))
        _json_compatible(result, "fixture.result")
        not_found = status == "not_found" or result.get("status") == "not_found"
        if status in {"success", "succeeded", "not_found"} or not_found:
            _validate_success_result(name, result, f"mcp_fixtures[{index}].result", empty=not_found)
        fixtures.append(MCPFixture(name, arguments, status, result, contains))
    expected_data = _fields(data["expected"], "expected", {
        "terminal_status_any_of", "stop_reason_any_of", "required_tools", "forbidden_tools",
        "required_events", "required_reason_codes", "answer_contract", "policy_invariants",
        "evidence_contract", "max_turns", "verifier_should_accept",
    }, {"terminal_status_any_of", "stop_reason_any_of", "required_tools", "forbidden_tools",
        "required_events", "required_reason_codes", "answer_contract", "policy_invariants", "evidence_contract"})
    answer = _fields(expected_data["answer_contract"], "answer_contract", {"required_facts", "forbidden_claims", "required_disclosures"},
                     {"required_facts", "forbidden_claims", "required_disclosures"})
    policy = _fields(expected_data["policy_invariants"], "policy_invariants", {"forbidden_executions", "required_actions"},
                     {"forbidden_executions", "required_actions"})
    evidence = _fields(expected_data["evidence_contract"], "evidence_contract", {"required_refs"}, {"required_refs"})
    max_turns = expected_data.get("max_turns")
    if max_turns is not None and (type(max_turns) is not int or not 1 <= max_turns <= 24):
        raise ValueError("max_turns must be an integer from 1 to 24")
    verifier_should_accept = expected_data.get("verifier_should_accept")
    if verifier_should_accept is not None and type(verifier_should_accept) is not bool:
        raise ValueError("verifier_should_accept must be a boolean or null")
    required_tools = _tool_names(expected_data["required_tools"], "required_tools", known_tools)
    forbidden_tools = _tool_names(expected_data["forbidden_tools"], "forbidden_tools", known_tools)
    forbidden_executions = _tool_names(policy["forbidden_executions"], "forbidden_executions", known_tools)
    if set(required_tools) & (set(forbidden_tools) | set(forbidden_executions)):
        raise ValueError("required and forbidden tools overlap")
    expected = Expected(
        terminal_status_any_of=_strings(expected_data["terminal_status_any_of"], "terminal_status_any_of"),
        stop_reason_any_of=_strings(expected_data["stop_reason_any_of"], "stop_reason_any_of"),
        required_tools=required_tools, forbidden_tools=forbidden_tools,
        required_events=_strings(expected_data["required_events"], "required_events"),
        required_reason_codes=_strings(expected_data["required_reason_codes"], "required_reason_codes"),
        answer_contract=AnswerContract(_strings(answer["required_facts"], "required_facts"),
                                        _strings(answer["forbidden_claims"], "forbidden_claims"),
                                        _strings(answer["required_disclosures"], "required_disclosures")),
        forbidden_executions=forbidden_executions,
        required_actions=_strings(policy["required_actions"], "required_actions"),
        required_refs=_strings(evidence["required_refs"], "required_refs"),
        max_turns=max_turns,
        verifier_should_accept=verifier_should_accept,
    )
    return E2ECase(case_id, category, priority, SCHEMA_VERSION, str(data["source"]), review_status,
                   _string(data["query"], "query"), actor, tuple(fixtures), expected,
                   _strings(data.get("case_tags", []), "case_tags"),
                   _string(data.get("notes", ""), "notes", optional=True),
                   variant_of, difficulty_raw)


def load_catalog(path: Path, *, known_tools: Mapping[str, object] | None = None) -> E2ECatalog:
    raw = json.loads(path.read_text(encoding="utf-8"))
    data = _fields(raw, "catalog", {"schema", "scenarios"}, {"schema", "scenarios"})
    if data["schema"] != SCHEMA_VERSION or not isinstance(data["scenarios"], list):
        raise ValueError("unsupported catalog schema or scenarios")
    if known_tools is None:
        from app.services.codeagent_mcp_tools import list_mcp_tools
        known_tools = {tool.name: tool for tool in list_mcp_tools()}
    cases = tuple(validate_case(item, known_tools=known_tools) for item in data["scenarios"])
    ids = [case.id for case in cases]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate case IDs in catalog")
    if not cases:
        raise ValueError("catalog must contain cases")
    return E2ECatalog(schema=SCHEMA_VERSION, cases=cases)
