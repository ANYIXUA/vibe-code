from pathlib import Path

from app.core.config import Settings
from app.services.commercial_readiness import evaluate_pilot_readiness
from app.services.model_gateway import evaluate_model_governance, model_status


ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "model-governance.md"
README = ROOT / "README.md"
PROGRESS = ROOT / "frontend" / "console" / "src" / "projectProgress.js"
ENV_EXAMPLE = ROOT / ".env.example"
ENV_PRODUCTION_EXAMPLE = ROOT / ".env.production.example"


def governed_model_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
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


def test_model_governance_defaults_warn_without_policy() -> None:
    report = evaluate_model_governance(Settings(model_api_key="", qwen_api_key=""))

    assert report["status"] == "warning"
    assert report["ready_for_pilot"] is False
    assert "model_not_configured" in report["missing_controls"]


def test_model_governance_does_not_pass_from_switches_alone() -> None:
    report = evaluate_model_governance(governed_model_settings())

    assert report["status"] == "warning"
    assert report["ready_for_pilot"] is False
    assert "fallback_unimplemented" in report["missing_controls"]
    assert report["controls"]["prompt_redaction"] == "strict"
    assert report["controls"]["max_prompt_tokens"] == 6000
    assert report["controls"]["fallback_enabled"] is False


def test_model_status_exposes_governance_summary() -> None:
    status = model_status(governed_model_settings())

    assert status["governance"]["status"] == "warning"
    assert status["governance"]["ready_for_pilot"] is False


def test_readiness_model_governance_requires_policy_controls() -> None:
    base_values = {
        "readonly_database_url": "postgresql+psycopg://readonly:readonly-pass@postgres:5432/codeagent",
        "log_query_endpoint": "http://log-platform.internal/api/search",
        "log_query_api_key": "l" * 32,
        "ticket_query_endpoint": "http://ticket-platform.internal/api/issues",
        "ticket_query_api_key": "t" * 32,
        "approval_base_url": "http://approval.internal/api",
        "approval_api_key": "a" * 32,
        "model_provider": "vllm",
        "model_api_key": "m" * 32,
        "model_base_url": "http://model-gateway.internal:8000/v1",
        "model_chat_model": "Qwen/Qwen3-8B-Instruct",
    }

    weak_report = evaluate_pilot_readiness(Settings(**base_values), root=ROOT)
    strong_report = evaluate_pilot_readiness(governed_model_settings(**base_values), root=ROOT)
    weak_checks = {check["id"]: check for check in weak_report["checks"]}
    strong_checks = {check["id"]: check for check in strong_report["checks"]}

    assert weak_checks["model_governance"]["status"] == "warning"
    assert strong_checks["model_governance"]["status"] == "warning"


def test_model_governance_is_documented_and_configured() -> None:
    assert DOC.exists()

    doc = DOC.read_text(encoding="utf-8")
    readme = README.read_text(encoding="utf-8")
    progress = PROGRESS.read_text(encoding="utf-8")
    local_env = ENV_EXAMPLE.read_text(encoding="utf-8")
    production_env = ENV_PRODUCTION_EXAMPLE.read_text(encoding="utf-8")

    for key in (
        "MODEL_PROMPT_REDACTION",
        "MODEL_MAX_PROMPT_TOKENS",
        "MODEL_DAILY_TOKEN_BUDGET",
        "MODEL_MONTHLY_COST_BUDGET",
        "MODEL_CIRCUIT_BREAKER_ENABLED",
        "MODEL_FALLBACK_ENABLED",
        "MODEL_AUDIT_ENABLED",
    ):
        assert key in local_env
        assert key in production_env

    assert "模型治理策略" in doc
    assert "MODEL_PROMPT_REDACTION" in doc
    assert "docs/model-governance.md" in readme
    assert "docs/model-governance.md" in progress
    assert "模型治理策略" in progress
