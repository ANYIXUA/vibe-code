import pytest

pytestmark = pytest.mark.usefixtures("bound_test_runtime")

import json
import logging
from pathlib import Path

from app.core.config import Settings
from app.services.codeagent_rbac import (
    clear_rbac_policy_cache,
    evaluate_rbac_readiness,
    evaluate_role_agent_access,
    evaluate_role_tool_access,
    get_role_summary,
    load_rbac_policy,
    resolve_role_agent_profiles,
    resolve_role_tool_access,
    validate_rbac_policy,
)
from app.services.commercial_readiness import evaluate_pilot_readiness
from app.services import opencode_agent_config as opencode_agent_config_module
from app.services.opencode_agent_config import get_agent_profile
from app.services.opencode_agent_config import clear_opencode_project_config_cache
from app.services.policy_availability import (
    PolicyUnavailableError,
    clear_policy_availability_state,
    policy_readiness_snapshot,
)


ROOT = Path(__file__).resolve().parents[1]
POLICY = ROOT / "config" / "rbac_policy.json"
DOC = ROOT / "docs" / "rbac-policy.md"
README = ROOT / "README.md"
PROGRESS = ROOT / "frontend" / "console" / "src" / "projectProgress.js"
ENV_EXAMPLE = ROOT / ".env.example"
ENV_PRODUCTION_EXAMPLE = ROOT / ".env.production.example"


def production_like_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "readonly_database_url": "postgresql+psycopg://readonly:readonly-pass@postgres:5432/codeagent",
        "log_query_endpoint": "http://log-platform.internal/api/search",
        "log_query_api_key": "l" * 32,
        "ticket_query_endpoint": "http://ticket-platform.internal/api/issues",
        "ticket_query_api_key": "t" * 32,
        "approval_base_url": "http://approval.internal/api",
        "approval_api_key": "a" * 32,
        "rbac_enforced": True,
        "model_provider": "vllm",
        "model_api_key": "m" * 32,
        "model_base_url": "http://model-gateway.internal:8000/v1",
        "model_chat_model": "Qwen/Qwen3-8B-Instruct",
        "model_prompt_redaction": "strict",
        "model_max_prompt_tokens": 6000,
        "model_daily_token_budget": 500000,
        "model_monthly_cost_budget": 1000.0,
        "model_circuit_breaker_enabled": True,
        "model_fallback_enabled": True,
        "model_audit_enabled": True,
    }
    values.update(overrides)
    return Settings(**values)


def test_rbac_policy_defines_role_agent_and_tool_matrix() -> None:
    policy = load_rbac_policy(POLICY)

    assert policy.schema == "codeagent.rbac.v1"
    assert {"user", "developer", "operator", "dba", "auditor", "admin"} <= set(policy.roles)
    assert evaluate_role_agent_access(policy, "developer", "debugger").allowed is True
    assert evaluate_role_agent_access(policy, "user", "sql_analyst").allowed is False
    assert evaluate_role_tool_access(policy, "dba", "readonly_sql_query").action == "ask"
    assert evaluate_role_tool_access(policy, "auditor", "readonly_sql_query").action == "deny"


def test_rbac_role_summary_exposes_domains() -> None:
    policy = load_rbac_policy(POLICY)

    summary = get_role_summary(policy, "developer")

    assert summary["name"] == "developer"
    assert "code_docs" in summary["domains"]
    assert "runtime" in summary["domains"]
    assert "database" not in summary["domains"]


def test_rbac_filters_agents_for_role() -> None:
    policy = load_rbac_policy(POLICY)

    developer_agents = {agent["name"] for agent in resolve_role_agent_profiles(policy, "developer")}
    user_agents = {agent["name"] for agent in resolve_role_agent_profiles(policy, "user")}

    assert "debugger" in developer_agents
    assert "sql_analyst" not in developer_agents
    assert "sql_analyst" not in user_agents
    assert {"general", "reviewer"} <= user_agents


def test_rbac_tool_decision_uses_most_restrictive_action() -> None:
    policy = load_rbac_policy(POLICY)
    general = get_agent_profile("general")
    sql_analyst = get_agent_profile("sql_analyst")

    developer_sql = resolve_role_tool_access(policy, "developer", general, "readonly_sql_query")
    dba_sql = resolve_role_tool_access(policy, "dba", sql_analyst, "readonly_sql_query")
    auditor_sql = resolve_role_tool_access(policy, "auditor", sql_analyst, "readonly_sql_query")

    assert developer_sql.action == "deny"
    assert developer_sql.domain == "database"
    assert dba_sql.action == "ask"
    assert dba_sql.requires_human_confirm is True
    assert auditor_sql.action == "deny"


def test_rbac_readiness_requires_enforced_flag_and_valid_policy() -> None:
    default_report = evaluate_rbac_readiness(Settings(), root=ROOT)
    enforced_report = evaluate_rbac_readiness(production_like_settings(), root=ROOT)

    assert default_report["status"] == "warning"
    assert default_report["ready_for_pilot"] is False
    assert "rbac_not_enforced" in default_report["missing_controls"]
    assert enforced_report["status"] == "passed"
    assert enforced_report["ready_for_pilot"] is True
    assert enforced_report["role_count"] >= 6


def test_pilot_readiness_uses_rbac_policy_when_enforced() -> None:
    report = evaluate_pilot_readiness(production_like_settings(), root=ROOT)
    checks = {check["id"]: check for check in report["checks"]}

    assert checks["user_rbac"]["status"] == "passed"
    assert "config/rbac_policy.json" in checks["user_rbac"]["evidence"]


def test_rbac_policy_is_documented_and_visible_in_progress_page() -> None:
    assert POLICY.exists()
    assert DOC.exists()

    doc = DOC.read_text(encoding="utf-8")
    readme = README.read_text(encoding="utf-8")
    progress = PROGRESS.read_text(encoding="utf-8")
    local_env = ENV_EXAMPLE.read_text(encoding="utf-8")
    production_env = ENV_PRODUCTION_EXAMPLE.read_text(encoding="utf-8")

    assert "用户级 RBAC 策略" in doc
    assert "RBAC_POLICY_PATH" in local_env
    assert "RBAC_POLICY_PATH" in production_env
    assert "docs/rbac-policy.md" in readme
    assert "docs/rbac-policy.md" in progress
    assert "用户级 RBAC" in progress


def test_invalid_domain_permission_tag_shape_is_reported_not_crashed(tmp_path: Path) -> None:
    payload = json.loads(POLICY.read_text(encoding="utf-8"))
    payload["domain_permission_tags"] = []
    invalid_policy_path = tmp_path / "invalid-rbac.json"
    invalid_policy_path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(PolicyUnavailableError):
        load_rbac_policy(invalid_policy_path)


def test_developer_coding_tools_use_workspace_domains_and_staged_actions() -> None:
    policy = load_rbac_policy()
    general = get_agent_profile("general")
    reviewer = get_agent_profile("reviewer")

    read_access = resolve_role_tool_access(policy, "developer", general, "read_file")
    write_access = resolve_role_tool_access(policy, "developer", general, "apply_patch")
    reviewer_write = resolve_role_tool_access(policy, "developer", reviewer, "apply_patch")

    assert read_access.action == "allow"
    assert read_access.domain == "workspace_read"
    assert policy.domain_permission_tags[read_access.domain] == ("public",)
    assert write_access.action == "ask"
    assert write_access.domain == "workspace_write"
    assert policy.domain_permission_tags[write_access.domain] == ("workspace:write",)
    assert reviewer_write.action == "deny"


def test_missing_rbac_policy_fails_closed(tmp_path: Path) -> None:
    with pytest.raises(PolicyUnavailableError):
        load_rbac_policy(tmp_path / "missing-rbac.json")


def test_invalid_rbac_schema_fails_closed(tmp_path: Path) -> None:
    invalid = tmp_path / "invalid-rbac.json"
    invalid.write_text(
        json.dumps(
            {
                "schema": "codeagent.rbac.v0",
                "default_role": "user",
                "domain_permission_tags": {},
                "roles": {},
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(PolicyUnavailableError):
        load_rbac_policy(invalid)


def test_invalid_rbac_permission_action_is_not_normalized_into_a_live_policy(
    tmp_path: Path,
) -> None:
    payload = json.loads(POLICY.read_text(encoding="utf-8"))
    payload["roles"]["developer"]["tools"]["read_file"] = "permit"
    invalid = tmp_path / "invalid-action-rbac.json"
    invalid.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(PolicyUnavailableError):
        load_rbac_policy(invalid)


def test_rbac_readiness_missing_policy_uses_observable_loader(
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    clear_policy_availability_state("rbac")
    missing = tmp_path / "missing-rbac.json"

    with caplog.at_level(logging.WARNING):
        report = evaluate_rbac_readiness(
            production_like_settings(),
            root=tmp_path,
            policy_path=missing,
        )

    assert report["ready_for_pilot"] is False
    assert "rbac_policy_missing" in report["missing_controls"]
    assert len(
        [record for record in caplog.records if getattr(record, "event", "") == "policy_file_missing"]
    ) == 1


def test_rbac_readiness_does_not_serialize_absolute_policy_path(tmp_path: Path) -> None:
    absolute_policy = tmp_path / "private" / "rbac.json"
    absolute_policy.parent.mkdir()
    absolute_policy.write_text(POLICY.read_text(encoding="utf-8"), encoding="utf-8")

    report = evaluate_rbac_readiness(
        production_like_settings(),
        policy_path=absolute_policy,
    )

    assert report["ready_for_pilot"] is True
    assert report["policy_name"] == "rbac"
    assert "policy_path" not in report
    assert str(tmp_path) not in json.dumps(report)


def test_cached_rbac_is_invalidated_when_opencode_removes_referenced_agent(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    opencode_path = tmp_path / "opencode.json"
    opencode_text = (ROOT / "opencode.json").read_text(encoding="utf-8")
    opencode_path.write_text(opencode_text, encoding="utf-8")
    rbac_path = tmp_path / "rbac.json"
    rbac_path.write_text(POLICY.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(opencode_agent_config_module, "DEFAULT_CONFIG_PATH", opencode_path)
    clear_opencode_project_config_cache()
    clear_rbac_policy_cache()

    assert load_rbac_policy(rbac_path).roles["developer"].agents
    opencode_payload = json.loads(opencode_text)
    del opencode_payload["agents"]["debugger"]
    opencode_path.write_text(json.dumps(opencode_payload), encoding="utf-8")

    with pytest.raises(PolicyUnavailableError) as caught:
        load_rbac_policy(rbac_path)

    assert caught.value.policy_name == "rbac"
    assert policy_readiness_snapshot()["policies"]["rbac"]["status"] == "unavailable"

    opencode_path.write_text(opencode_text, encoding="utf-8")
    assert load_rbac_policy(rbac_path).roles["developer"].agents
    assert policy_readiness_snapshot()["policies"]["rbac"] == {"status": "available"}

    opencode_path.write_text("{invalid-json", encoding="utf-8")
    with pytest.raises(PolicyUnavailableError) as dependency_error:
        load_rbac_policy(rbac_path)

    assert dependency_error.value.policy_name == "rbac"
    assert dependency_error.value.reason == "dependency_unavailable"
    assert policy_readiness_snapshot()["policies"]["rbac"] == {
        "status": "unavailable",
        "reason": "dependency_unavailable",
    }

    opencode_path.write_text(opencode_text, encoding="utf-8")
    assert load_rbac_policy(rbac_path).roles["developer"].agents
