from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.services.codeagent_trusted_data import (
    classify_tool_result,
    clear_trusted_data_policy_cache,
    load_trusted_data_policy,
)
from app.services.policy_availability import PolicyUnavailableError


@pytest.fixture(autouse=True)
def _clear_policy_cache() -> None:
    clear_trusted_data_policy_cache()
    yield
    clear_trusted_data_policy_cache()


def _write_policy(path: Path, *, rules: list[dict], default: str = "untrusted") -> None:
    path.write_text(
        json.dumps(
            {
                "version": "20260811-01",
                "default_result_trust": default,
                "tools": rules,
            }
        ),
        encoding="utf-8",
    )


@pytest.mark.parametrize(
    ("operator", "actual", "expected"),
    [
        ("equal", "alice", "alice"),
        ("notEqual", "alice", "bob"),
        ("contains", "hello world", "world"),
        ("notContains", ["public"], "secret"),
        ("startsWith", "/mnt/user-data/app.py", "/mnt/user-data"),
        ("endsWith", "app.py", ".py"),
        ("regex", "alice@example.com", r"@example\.com$"),
    ],
)
def test_all_condition_operators_match(
    tmp_path: Path,
    operator: str,
    actual: object,
    expected: object,
) -> None:
    policy_path = tmp_path / "trusted.json"
    _write_policy(
        policy_path,
        rules=[
            {
                "tool": "read_file",
                "conditions": [
                    {"key": "metadata.value", "operator": operator, "value": expected}
                ],
                "result_trust": "trusted",
                "reason": "matched deterministic condition",
            }
        ],
    )

    decision = classify_tool_result(
        "read_file",
        {"metadata": {"value": actual}},
        {"summary": "not inspected by the condition"},
        path=policy_path,
    )

    assert decision.result_trust == "trusted"
    assert decision.reason == "matched deterministic condition"
    assert decision.policy_version == "20260811-01"


def test_wildcard_path_matches_nested_array_value(tmp_path: Path) -> None:
    policy_path = tmp_path / "trusted.json"
    _write_policy(
        policy_path,
        rules=[
            {
                "tool": "ticket_query",
                "conditions": [
                    {
                        "key": "emails[*].from",
                        "operator": "endsWith",
                        "value": "@corp.example",
                    }
                ],
                "result_trust": "trusted",
                "reason": "corporate sender",
            }
        ],
    )

    decision = classify_tool_result(
        "ticket_query",
        {
            "emails": [
                {"from": "external@example.net"},
                {"from": "alice@corp.example"},
            ]
        },
        {},
        path=policy_path,
    )

    assert decision.result_trust == "trusted"


def test_unmatched_tool_uses_fail_closed_default(tmp_path: Path) -> None:
    policy_path = tmp_path / "trusted.json"
    _write_policy(policy_path, rules=[])

    decision = classify_tool_result("web_search_engine", {"query": "x"}, {}, path=policy_path)

    assert decision.result_trust == "untrusted"
    assert "default" in decision.reason.casefold()


def test_blocked_is_a_supported_classification(tmp_path: Path) -> None:
    policy_path = tmp_path / "trusted.json"
    _write_policy(
        policy_path,
        rules=[
            {
                "tool": "web_search_engine",
                "result_trust": "blocked",
                "reason": "tool results are prohibited",
            }
        ],
    )

    decision = classify_tool_result("web_search_engine", {"query": "x"}, {}, path=policy_path)

    assert decision.result_trust == "blocked"


@pytest.mark.parametrize(
    "payload",
    [
        {"version": "v0", "default_result_trust": "untrusted", "tools": []},
        {
            "version": "20260811-01",
            "default_result_trust": "trusted",
            "tools": [],
        },
        {
            "version": "20260811-01",
            "default_result_trust": "untrusted",
            "tools": [
                {
                    "tool": "read_file",
                    "conditions": [{"key": "file_path", "operator": "unknown", "value": "x"}],
                    "result_trust": "trusted",
                    "reason": "invalid",
                }
            ],
        },
    ],
)
def test_invalid_policy_fails_closed(tmp_path: Path, payload: dict) -> None:
    policy_path = tmp_path / "trusted.json"
    policy_path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(PolicyUnavailableError):
        load_trusted_data_policy(policy_path)


def test_missing_policy_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(PolicyUnavailableError):
        load_trusted_data_policy(tmp_path / "missing.json")
