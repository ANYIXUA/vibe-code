import json
from pathlib import Path

import pytest

from app.services.opencode_agent_config import (
    evaluate_tool_permission,
    get_agent_profile,
    list_agent_profiles,
    load_opencode_project_config,
)
from app.services.policy_availability import PolicyUnavailableError


def test_project_config_exposes_opencode_style_agents() -> None:
    config = load_opencode_project_config()

    assert config["schema"] == "codeagent.opencode.v1"
    assert config["default_agent"] == "general"
    # MCP client startup is controlled by runtime configuration; this optional
    # project metadata flag is not read by the client and may be omitted.
    assert config["mcp"]["servers"]["codeagent-tools"]["args"] == ["-m", "app.mcp.codeagent_server"]
    assert {agent["name"] for agent in list_agent_profiles(config)} >= {
        "general",
        "debugger",
        "reviewer",
        "sql_analyst",
    }


def test_reviewer_agent_denies_sensitive_runtime_tools() -> None:
    reviewer = get_agent_profile("reviewer")

    assert evaluate_tool_permission(reviewer, "search_code").action == "allow"
    assert evaluate_tool_permission(reviewer, "log_query").action == "deny"
    assert evaluate_tool_permission(reviewer, "readonly_sql_query").action == "deny"


def test_debugger_agent_can_auto_search_but_must_ask_for_logs() -> None:
    debugger = get_agent_profile("debugger")

    assert evaluate_tool_permission(debugger, "error_code_query").action == "allow"
    assert evaluate_tool_permission(debugger, "api_doc_search").action == "allow"
    log_permission = evaluate_tool_permission(debugger, "log_query")
    assert log_permission.action == "ask"
    assert log_permission.requires_human_confirm is True


def test_unknown_agent_falls_back_to_general_profile() -> None:
    profile = get_agent_profile("missing-agent")

    assert profile.name == "general"


def test_coding_tools_follow_staged_read_then_write_policy() -> None:
    general = get_agent_profile("general")
    reviewer = get_agent_profile("reviewer")

    assert evaluate_tool_permission(general, "read_file").action == "allow"
    assert evaluate_tool_permission(general, "git_diff").action == "allow"
    assert evaluate_tool_permission(general, "apply_patch").action == "ask"
    assert evaluate_tool_permission(general, "run_test").action == "ask"
    assert evaluate_tool_permission(reviewer, "apply_patch").action == "deny"


def test_missing_agent_config_never_falls_back_to_builtin_permissions(tmp_path: Path) -> None:
    with pytest.raises(PolicyUnavailableError) as caught:
        load_opencode_project_config(tmp_path / "missing-opencode.json")

    assert caught.value.policy_name == "opencode"


def test_invalid_agent_config_schema_fails_closed(tmp_path: Path) -> None:
    invalid = tmp_path / "invalid-opencode.json"
    invalid.write_text(
        json.dumps(
            {
                "schema": "codeagent.opencode.v1",
                "default_agent": "general",
                "agents": {"general": {"tools": {"read_file": "permit"}}},
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(PolicyUnavailableError):
        load_opencode_project_config(invalid)
