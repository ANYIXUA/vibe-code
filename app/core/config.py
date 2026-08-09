from functools import lru_cache
from typing import NamedTuple, Self

from pydantic import AliasChoices, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError


DEFAULT_JWT_SECRET_KEY = "change-me-in-production"
DEFAULT_POSTGRES_PASSWORD = "codeagent"
DEFAULT_AUTH_DEMO_USERNAME = "admin"
DEFAULT_AUTH_DEMO_PASSWORD = "admin123456"
DEFAULT_ALERT_WEBHOOK_TOKEN = "local-alertmanager-token"
DEFAULT_CODEAGENT_CONFIRMATION_SECRET = "local-codeagent-confirmation-secret"
MIN_PRODUCTION_SECRET_LENGTH = 32


class _DatabaseRoleIdentity(NamedTuple):
    backend: str
    host: str
    port: int | None
    database: str
    username: str


def _database_role_identity(database_url: str) -> _DatabaseRoleIdentity:
    url = make_url(database_url)
    backend = url.get_backend_name()
    default_port = 5432 if backend == "postgresql" else None
    return _DatabaseRoleIdentity(
        backend=backend,
        host=(url.host or "").lower(),
        port=url.port or default_port,
        database=url.database or "",
        username=url.username or "",
    )


class Settings(BaseSettings):
    app_name: str = "CodeAgent Enterprise Engineering Assistant"
    app_env: str = "development"
    log_level: str = "INFO"
    api_v1_prefix: str = "/api/v1"

    postgres_host: str = "postgres"
    postgres_port: int = 5432
    postgres_db: str = "codeagent"
    postgres_user: str = "codeagent"
    postgres_password: str = DEFAULT_POSTGRES_PASSWORD
    database_url_override: str = Field(
        default="",
        validation_alias=AliasChoices("DATABASE_URL", "DATABASE_URL_OVERRIDE"),
    )
    db_pool_size: int = Field(default=5, ge=1)
    db_max_overflow: int = Field(default=10, ge=0)
    db_pool_timeout_seconds: int = Field(default=30, ge=1)
    db_pool_recycle_seconds: int = Field(default=1800, ge=0)
    db_pool_pre_ping: bool = True

    redis_host: str = "redis"
    redis_port: int = 6379
    redis_db: int = 0
    redis_codeagent_queue: str = "codeagent_tasks"
    redis_codeagent_stream: str = "codeagent_tasks_stream"
    redis_codeagent_group: str = "codeagent_workers"
    redis_codeagent_dlq_stream: str = "codeagent_tasks_dlq"
    redis_codeagent_retry_schedule: str = "codeagent_tasks_retry_schedule"
    redis_block_timeout_seconds: int = 5
    redis_stream_block_milliseconds: int = 5000
    redis_claim_idle_seconds: int = 60

    codeagent_max_retries: int = 3
    codeagent_retry_backoff_seconds: int = 2
    codeagent_running_timeout_seconds: int = 300
    codeagent_recovery_interval_seconds: int = 10
    codeagent_recovery_batch_size: int = 50
    codeagent_confirmation_secret: str = DEFAULT_CODEAGENT_CONFIRMATION_SECRET
    codeagent_confirmation_ttl_seconds: int = Field(default=300, ge=30, le=3600)
    codeagent_max_agent_turns: int = Field(default=8, ge=1, le=50)
    codeagent_agent_deadline_seconds: int = Field(default=60, ge=1, le=3600)
    codeagent_agent_model_timeout_seconds: int = Field(default=20, ge=1, le=300)
    codeagent_agent_context_budget_tokens: int = Field(default=8000, ge=256, le=200000)
    codeagent_max_observation_bytes: int = Field(default=32768, ge=1024, le=1048576)
    codeagent_mcp_max_pending_calls: int = Field(default=32, ge=1, le=1000)
    codeagent_mcp_call_timeout_seconds: int = Field(default=90, ge=1, le=3600)
    codeagent_mcp_startup_timeout_seconds: int = Field(default=30, ge=1, le=300)
    codeagent_mcp_max_result_bytes: int = Field(default=65536, ge=256, le=1048576)
    codeagent_workspace_root: str = "."
    codeagent_sandbox_backend: str = "local"
    codeagent_sandbox_container_runtime: str = "docker"
    codeagent_sandbox_image: str = "codeagent-sandbox:local"
    codeagent_sandbox_user: str = "65532:65532"
    codeagent_sandbox_timeout_seconds: int = Field(default=60, ge=1, le=1800)
    codeagent_sandbox_max_output_bytes: int = Field(default=65536, ge=256, le=1048576)
    codeagent_sandbox_max_file_bytes: int = Field(default=262144, ge=1024, le=4194304)
    codeagent_sandbox_max_patch_bytes: int = Field(default=131072, ge=1024, le=1048576)
    codeagent_sandbox_memory_limit: str = "512m"
    codeagent_sandbox_cpu_limit: str = "1.0"
    codeagent_sandbox_pids_limit: int = Field(default=64, ge=1, le=1024)
    codeagent_sandbox_idle_ttl_seconds: int = Field(default=300, ge=1, le=86400)
    codeagent_sandbox_transfer_chunk_bytes: int = Field(default=16384, ge=1024, le=49152)
    codeagent_sandbox_skills_root: str = ""
    codeagent_sandbox_workspace_pool_root: str = ".codeagent-sandboxes"
    codeagent_sandbox_write_enabled: bool = False
    codeagent_sandbox_execution_enabled: bool = False
    codeagent_sandbox_workspace_isolated: bool = False

    readonly_database_url: str = Field(
        default="",
        validation_alias=AliasChoices("READONLY_DATABASE_URL", "READONLY_DATABASE_URL_OVERRIDE"),
    )
    readonly_sql_timeout_seconds: int = 5
    readonly_sql_max_rows: int = 100
    sql_tool_policy_path: str = "config/sql_tool_policy.json"

    log_query_endpoint: str = ""
    log_query_api_key: str = ""
    ticket_query_endpoint: str = ""
    ticket_query_api_key: str = ""
    approval_base_url: str = ""
    approval_api_key: str = ""
    rbac_enforced: bool = False
    rbac_policy_path: str = "config/rbac_policy.json"

    rag_node_enabled: bool = False
    rag_node_base_url: str = ""
    rag_node_timeout_seconds: int = 30
    rag_node_top_k: int = 5
    rag_node_tenant_id: str = "default"
    rag_node_permission_tags: str = "public"
    rag_node_fail_open: bool = True

    jwt_secret_key: str = DEFAULT_JWT_SECRET_KEY
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 60
    auth_demo_username: str = DEFAULT_AUTH_DEMO_USERNAME
    auth_demo_password: str = DEFAULT_AUTH_DEMO_PASSWORD
    auth_demo_role: str = "admin"

    alert_webhook_token: str = DEFAULT_ALERT_WEBHOOK_TOKEN
    alert_delivery_stream: str = "alertmanager_deliveries"

    model_provider: str = ""
    model_api_key: str = ""
    model_base_url: str = ""
    model_chat_model: str = ""
    model_embedding_model: str = ""
    model_rerank_model: str = ""
    model_chat_path: str = "/chat/completions"
    model_embeddings_path: str = "/embeddings"
    model_rerank_path: str = "/rerank"
    model_timeout_seconds: int = 0
    model_max_retries: int = -1
    model_temperature: float = -1.0
    model_enable_embeddings: bool = False
    model_enable_rerank: bool = False
    model_prompt_redaction: str = "off"
    model_max_prompt_tokens: int = 0
    model_daily_token_budget: int = 0
    model_monthly_cost_budget: float = 0.0
    model_circuit_breaker_enabled: bool = False
    model_fallback_enabled: bool = True
    model_audit_enabled: bool = False

    qwen_api_key: str = ""
    qwen_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    qwen_model: str = "qwen-plus"
    qwen_embedding_model: str = "text-embedding-v3"
    qwen_rerank_model: str = "gte-rerank-v2"
    qwen_timeout_seconds: int = 30
    qwen_max_retries: int = 2
    qwen_temperature: float = 0.2
    qwen_enable_intent_router: bool = True
    qwen_enable_query_rewrite: bool = False
    qwen_enable_writer: bool = True
    qwen_enable_code_analyst: bool = False
    qwen_enable_reviewer: bool = False
    qwen_enable_text2sql: bool = False

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        populate_by_name=True,
    )

    @model_validator(mode="after")
    def validate_sandbox_timeout_order(self) -> Self:
        cleanup_margin_seconds = 15
        if (
            self.codeagent_mcp_call_timeout_seconds
            < self.codeagent_sandbox_timeout_seconds + cleanup_margin_seconds
        ):
            raise ValueError(
                "MCP call timeout must exceed the sandbox command timeout by at least "
                f"{cleanup_margin_seconds} seconds so provider cleanup can finish"
            )
        if self.codeagent_sandbox_backend.strip().casefold() == "docker":
            user, separator, group = self.codeagent_sandbox_user.strip().partition(":")
            if (
                not separator
                or not user.isdigit()
                or not group.isdigit()
                or int(user) == 0
                or int(group) == 0
            ):
                raise ValueError(
                    "Docker sandbox user must use a non-root numeric UID:GID"
                )
        return self

    @property
    def database_url(self) -> str:
        if self.database_url_override.strip():
            return self.database_url_override.strip()
        return (
            f"postgresql+psycopg://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    @property
    def should_auto_init_db(self) -> bool:
        return not self.is_production and self.database_url.startswith("sqlite")

    @property
    def redis_url(self) -> str:
        return f"redis://{self.redis_host}:{self.redis_port}/{self.redis_db}"

    @property
    def rag_node_permission_tag_list(self) -> tuple[str, ...]:
        return tuple(
            item.strip()
            for item in self.rag_node_permission_tags.replace("；", ",").replace(";", ",").split(",")
            if item.strip()
        )

    @property
    def is_production(self) -> bool:
        return self.app_env.strip().lower() in {"prod", "production"}

    @property
    def qwen_has_api_key(self) -> bool:
        return self.model_has_api_key

    @property
    def model_provider_name(self) -> str:
        return self.model_provider.strip() or "qwen"

    @property
    def active_model_api_key(self) -> str:
        return self.model_api_key.strip() or self.qwen_api_key.strip()

    @property
    def active_model_base_url(self) -> str:
        return self.model_base_url.strip() or self.qwen_base_url.strip()

    @property
    def active_model_chat_model(self) -> str:
        return self.model_chat_model.strip() or self.qwen_model.strip()

    @property
    def active_model_embedding_model(self) -> str:
        return self.model_embedding_model.strip() or self.qwen_embedding_model.strip()

    @property
    def active_model_rerank_model(self) -> str:
        return self.model_rerank_model.strip() or self.qwen_rerank_model.strip()

    @property
    def active_model_timeout_seconds(self) -> int:
        return self.model_timeout_seconds if self.model_timeout_seconds > 0 else self.qwen_timeout_seconds

    @property
    def active_model_max_retries(self) -> int:
        return self.model_max_retries if self.model_max_retries >= 0 else self.qwen_max_retries

    @property
    def active_model_temperature(self) -> float:
        return self.model_temperature if self.model_temperature >= 0 else self.qwen_temperature

    @property
    def model_has_api_key(self) -> bool:
        return bool(self.active_model_api_key)

    @property
    def qwen_any_generation_enabled(self) -> bool:
        return any(
            (
                self.qwen_enable_intent_router,
                self.qwen_enable_query_rewrite,
                self.qwen_enable_writer,
                self.qwen_enable_code_analyst,
                self.qwen_enable_reviewer,
                self.qwen_enable_text2sql,
            )
        )

    def validate_production_safety(self) -> None:
        if not self.is_production:
            return

        errors: list[str] = []
        if self.jwt_secret_key == DEFAULT_JWT_SECRET_KEY:
            errors.append("JWT_SECRET_KEY must be changed for production.")
        if len(self.jwt_secret_key) < MIN_PRODUCTION_SECRET_LENGTH:
            errors.append(
                f"JWT_SECRET_KEY must be at least {MIN_PRODUCTION_SECRET_LENGTH} characters."
            )
        if self.postgres_password == DEFAULT_POSTGRES_PASSWORD:
            errors.append("POSTGRES_PASSWORD must be changed for production.")
        if (
            self.auth_demo_username == DEFAULT_AUTH_DEMO_USERNAME
            and self.auth_demo_password == DEFAULT_AUTH_DEMO_PASSWORD
        ):
            errors.append("Default demo auth credentials are not allowed in production.")
        if self.alert_webhook_token == DEFAULT_ALERT_WEBHOOK_TOKEN:
            errors.append("ALERT_WEBHOOK_TOKEN must be changed for production.")
        if len(self.alert_webhook_token) < MIN_PRODUCTION_SECRET_LENGTH:
            errors.append(
                f"ALERT_WEBHOOK_TOKEN must be at least {MIN_PRODUCTION_SECRET_LENGTH} characters."
            )
        if self.codeagent_confirmation_secret == DEFAULT_CODEAGENT_CONFIRMATION_SECRET:
            errors.append("CODEAGENT_CONFIRMATION_SECRET must be changed for production.")
        if len(self.codeagent_confirmation_secret) < MIN_PRODUCTION_SECRET_LENGTH:
            errors.append(
                f"CODEAGENT_CONFIRMATION_SECRET must be at least {MIN_PRODUCTION_SECRET_LENGTH} characters."
            )
        readonly_database_url = self.readonly_database_url.strip()
        if not readonly_database_url:
            errors.append("READONLY_DATABASE_URL must be set for production readonly SQL execution.")
        else:
            try:
                readonly_identity = _database_role_identity(readonly_database_url)
                primary_identity = _database_role_identity(self.database_url)
            except ArgumentError:
                errors.append("DATABASE_URL and READONLY_DATABASE_URL must be valid database DSNs.")
            else:
                if readonly_identity.backend != "postgresql":
                    errors.append("READONLY_DATABASE_URL must use PostgreSQL in production.")
                if (
                    readonly_identity == primary_identity
                    or readonly_identity.username == primary_identity.username
                ):
                    errors.append(
                        "READONLY_DATABASE_URL must use a dedicated readonly database role, "
                        "not the primary application role."
                    )
        if self.qwen_any_generation_enabled and not self.model_has_api_key:
            errors.append("MODEL_API_KEY or QWEN_API_KEY must be set when model generation is enabled.")
        if not self.model_has_api_key:
            errors.append("MODEL_API_KEY or QWEN_API_KEY must be set for the dynamic Agent Runtime.")
        sandbox_mutation_enabled = (
            self.codeagent_sandbox_write_enabled or self.codeagent_sandbox_execution_enabled
        )
        if sandbox_mutation_enabled and self.codeagent_sandbox_backend.strip().lower() != "docker":
            errors.append("Production sandbox mutation and execution tools require the docker backend.")
        if sandbox_mutation_enabled and not self.codeagent_sandbox_workspace_isolated:
            errors.append("Production sandbox tools require an isolated task workspace.")

        if errors:
            raise RuntimeError("Unsafe production configuration: " + " ".join(errors))


@lru_cache
def get_settings() -> Settings:
    return Settings()
