"""离线验证 Docker Compose 变量插值，以及实际读取配置的 Settings。"""

import json
import os
from pathlib import Path
import shutil
import subprocess
from unittest.mock import patch

import pytest
from dotenv import dotenv_values

from app.core.config import Settings


ROOT = Path(__file__).resolve().parents[1]
TEST_CREDENTIALS = {
    "POSTGRES_PASSWORD": "compose-test-database-password",
    "JWT_SECRET_KEY": "compose-test-jwt-" + "j" * 32,
    "ALERT_WEBHOOK_TOKEN": "compose-test-alert-" + "a" * 32,
    "CODEAGENT_CONFIRMATION_SECRET": "compose-test-confirmation-" + "c" * 32,
    "GRAFANA_ADMIN_USER": "compose-test-operator",
    "GRAFANA_ADMIN_PASSWORD": "compose-test-grafana-password",
}


@pytest.fixture
def render_compose(tmp_path):
    if shutil.which("docker") is None:
        if os.getenv("CI"):
            pytest.fail("Docker Compose CLI is required for the CI configuration gate")
        pytest.skip("Docker Compose CLI is not installed (no daemon is needed)")
    empty_env = tmp_path / "empty.env"
    empty_env.write_text("", encoding="utf-8")

    def render(overrides=None, *, dev=False, example=None):
        # 禁止读取开发者的 dotenv、模型凭据或 CI 数据库连接地址。
        environment = {
            key: value for key, value in os.environ.items()
            if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "HOME",
                               "USERPROFILE", "COMSPEC", "PATHEXT", "APPDATA", "LOCALAPPDATA",
                               "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "DOCKER_CONFIG"}
        }
        environment.update(TEST_CREDENTIALS)
        environment.update(overrides or {})
        command = ["docker", "compose", "--env-file", str(ROOT / example if example else empty_env),
                   "-f", str(ROOT / "docker-compose.yml")]
        if dev:
            command.extend(["-f", str(ROOT / "docker-compose.dev.yml")])
        result = subprocess.run(
            [*command, "config", "--format", "json"], cwd=ROOT, env=environment,
            capture_output=True, text=True, encoding="utf-8", timeout=30,
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)["services"]

    return render


def settings_from_environment(environment):
    with patch.dict(os.environ, {k: str(v) for k, v in environment.items()}, clear=True):
        return Settings(_env_file=None)


def test_compose_defaults_match_settings_and_use_the_image_workspace(render_compose):
    services = render_compose()
    expected = settings_from_environment(TEST_CREDENTIALS)
    for name in ("api", "worker"):
        environment = services[name]["environment"]
        actual = settings_from_environment(environment)
        for field, definition in Settings.model_fields.items():
            alias = definition.validation_alias
            key = alias.choices[0] if hasattr(alias, "choices") else field.upper()
            assert key in environment, f"{name} does not pass {key}"
            assert getattr(actual, field) == (
                "/app" if field == "codeagent_workspace_root" else getattr(expected, field)
            ), f"{name}: {field} has drifted from the application default"
        assert "PRODUCTION_INTEGRATIONS_REQUIRED" not in environment


def test_nondefault_runtime_controls_reach_both_services(render_compose):
    requested = {
        "APP_NAME": "Configured application", "REDIS_DB": "4",
        "RBAC_ENFORCED": "true", "RBAC_POLICY_PATH": "config/custom-rbac.json",
        "CODEAGENT_CONTEXT_TRUST_ENABLED": "true", "CODEAGENT_BUDGETS_ENABLED": "true",
        "CODEAGENT_USER_CONSTRAINTS_ENABLED": "true", "CODEAGENT_REPOSITORY_READING_ENABLED": "false",
        "REPOSITORY_SNAPSHOT_CACHE_DIR": "/tmp/repository-cache",
        "REPOSITORY_CREDENTIALS_FILE": "/run/secrets/repository.json",
        "TRUSTED_DATA_POLICY_PATH": "config/custom-trust.json",
        "BUDGET_POLICY_PATH": "config/custom-budget.json",
        "CODEAGENT_MAX_AGENT_TURNS": "17", "CODEAGENT_AGENT_DEADLINE_SECONDS": "120",
        "CODEAGENT_AGENT_MODEL_TIMEOUT_SECONDS": "45", "CODEAGENT_AGENT_CONTEXT_BUDGET_TOKENS": "12000",
        "CODEAGENT_MAX_OBSERVATION_BYTES": "50000", "CODEAGENT_CONFIRMATION_TTL_SECONDS": "600",
        "CODEAGENT_MCP_MAX_PENDING_CALLS": "10", "CODEAGENT_MCP_CALL_TIMEOUT_SECONDS": "120",
        "CODEAGENT_MCP_STARTUP_TIMEOUT_SECONDS": "40", "CODEAGENT_MCP_MAX_RESULT_BYTES": "90000",
        "CODEAGENT_SANDBOX_TIMEOUT_SECONDS": "80", "CODEAGENT_SANDBOX_MAX_FILE_BYTES": "524288",
        "CODEAGENT_SANDBOX_MAX_PATCH_BYTES": "262144", "CODEAGENT_SANDBOX_MAX_OUTPUT_BYTES": "131072",
        "CODEAGENT_SANDBOX_CPU_LIMIT": "2.0", "CODEAGENT_SANDBOX_MEMORY_LIMIT": "768m",
        "CODEAGENT_SANDBOX_PIDS_LIMIT": "128", "JWT_EXPIRE_MINUTES": "90",
        "WEBSOCKET_AUTH_TIMEOUT_SECONDS": "9", "WEBSOCKET_POLL_INITIAL_SECONDS": "0.5",
        "WEBSOCKET_POLL_MAX_SECONDS": "3", "WEBSOCKET_POLL_MULTIPLIER": "3",
        "WEBSOCKET_POLL_JITTER_RATIO": "0.2", "MODEL_PROMPT_REDACTION": "strict",
        "MODEL_DAILY_TOKEN_BUDGET": "500000", "MODEL_MONTHLY_COST_BUDGET": "1000",
        "MODEL_MAX_PROMPT_TOKENS": "6000", "MODEL_CIRCUIT_BREAKER_ENABLED": "true",
        "MODEL_FALLBACK_ENABLED": "false", "MODEL_AUDIT_ENABLED": "true",
        "MODEL_TIMEOUT_SECONDS": "45", "MODEL_MAX_RETRIES": "4", "MODEL_TEMPERATURE": "0.7",
        "MODEL_MAX_OUTPUT_TOKENS": "2048", "MODEL_BUDGET_CURRENCY": "CNY",
        "MODEL_PRICE_CATALOG": json.dumps({"test/model": {"input_per_million": 1,
            "output_per_million": 2, "currency": "CNY", "version": "test-only"}}),
        "QWEN_ENABLE_WRITER": "false", "QWEN_EMBEDDING_MODEL": "configured-embedding",
        "QWEN_RERANK_MODEL": "configured-reranker", "QWEN_TIMEOUT_SECONDS": "40",
        "CODEAGENT_MAX_RETRIES": "5", "CODEAGENT_RETRY_BACKOFF_SECONDS": "4",
        "WORKER_ERROR_BACKOFF_INITIAL_SECONDS": "2", "WORKER_ERROR_BACKOFF_MAX_SECONDS": "40",
        "STATE_TRANSITION_MAX_ATTEMPTS": "4", "REDIS_CODEAGENT_STREAM": "isolated-stream",
        "REDIS_CODEAGENT_GROUP": "isolated-workers", "DB_POOL_SIZE": "7",
        "RAG_NODE_TIMEOUT_SECONDS": "50", "RAG_NODE_TOP_K": "8",
    }
    expected = settings_from_environment(requested)
    services = render_compose(requested)
    for name in ("api", "worker"):
        actual = settings_from_environment(services[name]["environment"])
        for key in requested:
            assert getattr(actual, key.lower()) == getattr(expected, key.lower()), f"{name}: {key}"


@pytest.mark.parametrize("prefer_new", [False, True])
def test_legacy_poll_aliases_and_new_name_precedence(render_compose, prefer_new):
    old = {"SSE_POLL_INITIAL_SECONDS": "0.6", "SSE_POLL_MAX_SECONDS": "4",
           "SSE_POLL_MULTIPLIER": "3", "SSE_POLL_JITTER_RATIO": "0.3"}
    new = {"WEBSOCKET_POLL_INITIAL_SECONDS": "0.8", "WEBSOCKET_POLL_MAX_SECONDS": "5",
           "WEBSOCKET_POLL_MULTIPLIER": "4", "WEBSOCKET_POLL_JITTER_RATIO": "0.4"}
    requested = old | (new if prefer_new else {})
    expected = settings_from_environment(requested)
    services = render_compose(requested)
    for name in ("api", "worker"):
        actual = settings_from_environment(services[name]["environment"])
        for key in new:
            assert getattr(actual, key.lower()) == getattr(expected, key.lower())


def test_dev_overlay_preserves_resource_overrides_and_disables_mutation(render_compose):
    requested = {"CODEAGENT_SANDBOX_IDLE_TTL_SECONDS": "720",
                 "CODEAGENT_SANDBOX_TRANSFER_CHUNK_BYTES": "8192",
                 "CODEAGENT_SANDBOX_SKILLS_ROOT": "/approved-skills",
                 "CODEAGENT_SANDBOX_WORKSPACE_POOL_ROOT": "/task-snapshots",
                 "CODEAGENT_SANDBOX_WRITE_ENABLED": "true",
                 "CODEAGENT_SANDBOX_EXECUTION_ENABLED": "true"}
    services = render_compose(requested, dev=True)
    for name in ("api", "worker"):
        cfg = settings_from_environment(services[name]["environment"])
        assert cfg.codeagent_sandbox_idle_ttl_seconds == 720
        assert cfg.codeagent_sandbox_transfer_chunk_bytes == 8192
        assert cfg.codeagent_sandbox_skills_root == "/approved-skills"
        assert cfg.codeagent_sandbox_workspace_pool_root == "/task-snapshots"
        assert cfg.codeagent_workspace_root == "/app"
        assert cfg.codeagent_sandbox_backend == "local"
        assert not cfg.codeagent_sandbox_write_enabled
        assert not cfg.codeagent_sandbox_execution_enabled


@pytest.mark.parametrize("example", [".env.example", ".env.production.example"])
def test_example_configuration_reaches_settings(render_compose, example):
    supplied = {"MODEL_API_KEY": "compose-test-model-key",
                "READONLY_DATABASE_URL": "postgresql+psycopg://readonly:compose-test-readonly-password@postgres/codeagent"}
    values = {k: v for k, v in dotenv_values(ROOT / example).items() if v is not None}
    expected = settings_from_environment(values | TEST_CREDENTIALS | supplied)
    services = render_compose(supplied, example=example)
    for name in ("api", "worker"):
        cfg = settings_from_environment(services[name]["environment"])
        cfg.validate_runtime_security()
        assert cfg.model_dump() == expected.model_dump()
        if example == ".env.production.example":
            assert cfg.codeagent_workspace_root == "/app"
            assert cfg.codeagent_sandbox_backend == "local"


def test_container_connections_ignore_host_published_ports(render_compose):
    services = render_compose({"API_PORT": "18001", "POSTGRES_HOST": "127.0.0.1",
                               "POSTGRES_PORT": "15433", "REDIS_HOST": "127.0.0.1",
                               "REDIS_PORT": "16380"})
    for name in ("api", "worker"):
        cfg = settings_from_environment(services[name]["environment"])
        assert (cfg.postgres_host, cfg.postgres_port) == ("postgres", 5432)
        assert (cfg.redis_host, cfg.redis_port) == ("redis", 6379)
    assert services["api"]["ports"][0]["published"] == "18001"


@pytest.mark.parametrize('dev', [False, True])
def test_worker_waits_for_migrated_api_before_starting(render_compose, dev):
    services = render_compose(dev=dev)
    assert services['worker']['depends_on']['api']['condition'] == 'service_healthy'
    assert services['api']['healthcheck']['test'], 'API needs a readiness probe after migration'
