from pathlib import Path

import pytest

pytestmark = pytest.mark.usefixtures("bound_test_runtime")

from app.services.codeagent_tools import (
    SqlToolPolicy,
    get_tool_spec,
    list_tool_specs,
    load_sql_tool_policy,
    validate_readonly_sql,
)
from app.services.codeagent_tool_runtime import _mask_value
from app.services.codeagent_mcp_tools import execute_mcp_tool
from app.services.policy_availability import PolicyUnavailableError


def test_readonly_sql_appends_limit() -> None:
    result = validate_readonly_sql("select id, username from user_accounts", max_rows=25)

    assert result.allowed is True
    assert result.normalized_sql.endswith("FROM public.user_accounts LIMIT 25")
    assert result.tables == ["user_accounts"]
    assert result.selected_fields == ["id", "username"]
    assert result.effective_max_rows == 25
    assert result.policy_violations == []
    assert "LIMIT was appended by system policy." in result.reasons


def test_readonly_sql_lowers_existing_limit_to_max_rows() -> None:
    result = validate_readonly_sql("select id from user_accounts limit 1000", max_rows=50)

    assert result.allowed is True
    assert result.normalized_sql.endswith("FROM public.user_accounts LIMIT 50")
    assert "LIMIT was reduced by system policy." in result.reasons


def test_readonly_sql_blocks_write_statement() -> None:
    result = validate_readonly_sql("delete from user_accounts")

    assert result.allowed is False
    assert result.risk_level == "high"
    assert "Only SELECT queries are allowed." in result.reasons
    assert "SQL contains forbidden write or admin keyword." in result.reasons


def test_sensitive_field_masking() -> None:
    assert _mask_value("email", "operator@example.com") == "op***om"
    assert _mask_value("username", "operator") == "operator"


def test_tool_specs_include_io_contracts() -> None:
    specs = list_tool_specs()

    assert specs
    for spec in specs:
        assert spec["input_schema"]
        assert spec["output_schema"]
        assert "status" in spec["output_schema"]


def test_get_tool_spec_enforces_registry_whitelist() -> None:
    assert get_tool_spec("readonly_sql_query").name == "readonly_sql_query"
    assert get_tool_spec("unknown_tool") is None


def test_readonly_sql_tool_defaults_to_medium_and_requires_confirm() -> None:
    specs = {spec["name"]: spec for spec in list_tool_specs()}

    assert specs["readonly_sql_query"]["risk_level"] == "medium"
    assert specs["readonly_sql_query"]["auto_execute"] is False
    assert specs["readonly_sql_query"]["requires_human_confirm"] is True


def test_readonly_sql_blocks_comments() -> None:
    result = validate_readonly_sql("select id from user_accounts -- hide write intent")

    assert result.allowed is False
    assert result.risk_level == "high"
    assert "SQL comments are not allowed." in result.reasons


def test_readonly_sql_checks_columns_outside_the_projection() -> None:
    result = validate_readonly_sql("select id from user_accounts order by password_hash")

    assert result.allowed is False
    assert "Field user_accounts.password_hash is blocked by SQL policy." in result.policy_violations


def test_readonly_sql_resolves_table_aliases_in_a_join() -> None:
    result = validate_readonly_sql(
        "select u.id, s.id as session_id from user_accounts u "
        "join chat_sessions s on s.owner_username = u.username"
    )

    assert result.allowed is True
    assert result.tables == ["user_accounts", "chat_sessions"]


def test_readonly_sql_rejects_an_ambiguous_join_column() -> None:
    result = validate_readonly_sql(
        "select id from user_accounts u join chat_sessions s on s.owner_username = u.username"
    )

    assert result.allowed is False
    assert "Cannot resolve table for field id." in result.policy_violations


def test_readonly_sql_limits_the_outer_query_and_preserves_literals() -> None:
    result = validate_readonly_sql(
        "select u.id, 'a  b' as label from "
        "(select id from user_accounts limit 2) u",
        max_rows=5,
    )

    assert result.allowed is True
    assert "LIMIT 2" in result.normalized_sql
    assert result.normalized_sql.endswith("LIMIT 5")
    assert "'a  b'" in result.normalized_sql


def test_readonly_sql_rejects_an_incomplete_query_before_execution() -> None:
    result = validate_readonly_sql("select id from user_accounts where (id = 1")

    assert result.allowed is False


def test_readonly_sql_blocks_sensitive_policy_violations() -> None:
    policy = SqlToolPolicy(
        allowed_tables=["orders"],
        blocked_tables=["secret_orders"],
        allowed_fields={"orders": ["id", "total", "email"]},
        blocked_fields={"orders": ["token"]},
        masked_fields={"orders": ["email"]},
        allow_select_star_tables=[],
    )

    blocked_table = validate_readonly_sql("select id from secret_orders", policy=policy)
    blocked_field = validate_readonly_sql("select token from orders", policy=policy)
    unauthorized_field = validate_readonly_sql("select internal_note from orders", policy=policy)
    blocked_star = validate_readonly_sql("select * from orders", policy=policy)
    masked_field = validate_readonly_sql("select id, email from orders", policy=policy)

    assert blocked_table.allowed is False
    assert "Table secret_orders is blocked by SQL policy." in blocked_table.policy_violations
    assert blocked_field.allowed is False
    assert "Field orders.token is blocked by SQL policy." in blocked_field.policy_violations
    assert unauthorized_field.allowed is False
    assert "Field orders.internal_note is not in allowed_fields policy." in unauthorized_field.policy_violations
    assert blocked_star.allowed is False
    assert "SELECT * is not allowed for table orders." in blocked_star.policy_violations
    assert masked_field.allowed is True
    assert "Field orders.email will be masked by SQL policy." in masked_field.reasons


def test_missing_sql_policy_fails_closed_instead_of_using_default(tmp_path) -> None:
    with pytest.raises(PolicyUnavailableError):
        load_sql_tool_policy(tmp_path / "missing-sql-policy.json")


def test_invalid_sql_policy_schema_fails_closed(tmp_path) -> None:
    invalid = tmp_path / "invalid-sql-policy.json"
    invalid.write_text('{"allowed_tables": "all"}', encoding="utf-8")

    with pytest.raises(PolicyUnavailableError):
        load_sql_tool_policy(invalid)


def test_non_string_sql_policy_identifiers_fail_closed(tmp_path: Path) -> None:
    invalid = tmp_path / "invalid-sql-identifiers.json"
    invalid.write_text(
        '{"allowed_tables":[1],"blocked_tables":[],"allowed_fields":{},'
        '"blocked_fields":{},"masked_fields":{},"allow_select_star_tables":[]}',
        encoding="utf-8",
    )

    with pytest.raises(PolicyUnavailableError):
        load_sql_tool_policy(invalid)


def test_mcp_sql_tool_returns_safe_policy_unavailable_observation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.services.codeagent_tools.load_sql_tool_policy",
        lambda: (_ for _ in ()).throw(
            PolicyUnavailableError("sql_tool", Path("private-sql.json"), "missing")
        ),
    )

    result = execute_mcp_tool(
        "readonly_sql_query",
        {"sql": "select id from user_accounts", "max_rows": 10, "human_confirmed": False},
    )

    assert result.status == "failed"
    assert result.result["error_code"] == "POLICY_UNAVAILABLE"
    assert "private-sql.json" not in str(result.result)
