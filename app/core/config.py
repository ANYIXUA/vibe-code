from hashlib import sha256
from typing import NamedTuple, Self

from pydantic import AliasChoices, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

from app.core.codeagent_limits import MAX_AGENT_TURNS, MAX_TASK_TOKENS, MAX_AGENT_DEADLINE_SECONDS


MIN_RUNTIME_SECRET_LENGTH = 32
MIN_BOOTSTRAP_PASSWORD_LENGTH = 16
MIN_DATABASE_PASSWORD_LENGTH = 12
DEMO_ROLE = "demo"
# 保存历史弱凭证和常见占位值的稳定摘要，
# 避免在运行源码中留下可以直接复制使用的不安全明文。
KNOWN_UNSAFE_SECRET_DIGESTS = frozenset(
    {
        "8c6976e5b5410415bde908bd4dee15dfb167a9c873fc4bb8a81f6f2ab448a918",
        "ac0e7d037817094e9e0b4441f9bae3209d67b02fa484917065f71b16109a1a78",
        "92809ab604c9377285fbbcf82c4f30db65f107ecfd7217c7e62c17a2b3be7633",
        "057ba03d6c44104863dc7361fe4578965d1887360f90a0895882e58a6248fc86",
        "3de2d4236d01364753986e1be2bd96528d6dce6e699f13d6320d5ecafd5a089a",
        "8ad6813ebbd284b86034c13dbc80bf4bcb75dc02d08128e8755b02a7317494ea",
        "04c9e98f3e4b37933ee31f407494cb9bcd3e2e4e1896bc465da48d2eed2e9f32",
        "5e884898da28047151d0e56f8dc6292773603d0d6aabbdd62a11ef721d1542d8",
        "2bb80d537b1da3e38bd30361aa855686bde0eacd7162fef6a25fe97bf527a25b",
    }
)


# 用摘要识别历史弱凭证和占位值，避免在源码中保存其明文。
def _is_placeholder(value: str) -> bool:
    normalized = value.strip().casefold()
    return (
        sha256(normalized.encode("utf-8")).hexdigest() in KNOWN_UNSAFE_SECRET_DIGESTS
        or normalized.startswith("replace-with-")
        or normalized.startswith("your-")
    )


# 检查必填密钥是否缺失、过短或仍为占位值，并收集错误原因。
def _required_secret_errors(name: str, value: str) -> list[str]:
    normalized = value.strip()
    if not normalized:
        return [f"{name} must be set."]
    if _is_placeholder(normalized):
        return [f"{name} must not use a placeholder or known default value."]
    if len(normalized) < MIN_RUNTIME_SECRET_LENGTH:
        return [f"{name} must be at least {MIN_RUNTIME_SECRET_LENGTH} characters."]
    return []


# 解析数据库连接地址，检查其中的密码是否满足安全要求。
def _database_password_errors(name: str, database_url: str) -> list[str]:
    try:
        url = make_url(database_url)
        _ = url.port
    except (ArgumentError, ValueError):
        return [f"{name} must be a valid database DSN."]
    if url.get_backend_name() == "sqlite":
        return []

    password = (url.password or "").strip()
    if not password:
        return [f"{name} must provide a non-empty server database password."]
    if _is_placeholder(password):
        return [f"{name} must not use a placeholder or known default database password."]
    if len(password) < MIN_DATABASE_PASSWORD_LENGTH:
        return [
            f"{name} must provide a database password of at least "
            f"{MIN_DATABASE_PASSWORD_LENGTH} characters."
        ]
    return []


class _DatabaseRoleIdentity(NamedTuple):
    backend: str
    host: str
    port: int | None
    database: str
    username: str


# 提取数据库连接中的角色身份，用于比较读写连接的权限边界。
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
    postgres_password: str = ""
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
    state_transition_max_attempts: int = Field(default=3, ge=1, le=20)
    state_transition_backoff_initial_seconds: float = Field(default=0.01, ge=0.0)
    state_transition_backoff_max_seconds: float = Field(default=0.25, ge=0.0)
    state_transition_backoff_multiplier: float = Field(default=2.0, ge=1.0)
    state_transition_backoff_jitter_ratio: float = Field(default=0.1, ge=0.0, le=1.0)
    worker_error_backoff_initial_seconds: float = Field(
        default=1.0,
        gt=0.0,
        allow_inf_nan=False,
    )
    worker_error_backoff_max_seconds: float = Field(
        default=30.0,
        gt=0.0,
        allow_inf_nan=False,
    )
    worker_error_backoff_multiplier: float = Field(
        default=2.0,
        ge=1.0,
        allow_inf_nan=False,
    )
    worker_error_backoff_jitter_ratio: float = Field(
        default=0.1,
        ge=0.0,
        le=1.0,
        allow_inf_nan=False,
    )
    websocket_poll_initial_seconds: float = Field(
        default=0.25,
        gt=0.0,
        allow_inf_nan=False,
        validation_alias=AliasChoices(
            "WEBSOCKET_POLL_INITIAL_SECONDS",
            "SSE_POLL_INITIAL_SECONDS",
        ),
    )
    websocket_poll_max_seconds: float = Field(
        default=2.0,
        gt=0.0,
        allow_inf_nan=False,
        validation_alias=AliasChoices(
            "WEBSOCKET_POLL_MAX_SECONDS",
            "SSE_POLL_MAX_SECONDS",
        ),
    )
    websocket_poll_multiplier: float = Field(
        default=2.0,
        ge=1.0,
        allow_inf_nan=False,
        validation_alias=AliasChoices(
            "WEBSOCKET_POLL_MULTIPLIER",
            "SSE_POLL_MULTIPLIER",
        ),
    )
    websocket_poll_jitter_ratio: float = Field(
        default=0.1,
        ge=0.0,
        le=1.0,
        allow_inf_nan=False,
        validation_alias=AliasChoices(
            "WEBSOCKET_POLL_JITTER_RATIO",
            "SSE_POLL_JITTER_RATIO",
        ),
    )
    websocket_auth_timeout_seconds: int = Field(default=5, ge=1, le=30)
    codeagent_confirmation_secret: str = ""
    codeagent_confirmation_ttl_seconds: int = Field(default=300, ge=30, le=3600)
    codeagent_max_agent_turns: int = Field(default=MAX_AGENT_TURNS, ge=1, le=MAX_AGENT_TURNS)
    codeagent_attachment_root: str = ".codeagent-attachments"
    codeagent_attachment_ttl_seconds: int = Field(default=86400, ge=60, le=604800)
    codeagent_attachment_max_per_owner: int = Field(default=8, ge=1)
    codeagent_attachment_max_total: int = Field(default=64, ge=1)
    codeagent_attachment_deadline_seconds: int = Field(default=120, ge=1, le=120)
    codeagent_agent_soft_turns: int = Field(default=8, ge=1, le=MAX_AGENT_TURNS)
    codeagent_agent_turn_extension: int = Field(default=4, ge=1, le=MAX_AGENT_TURNS)
    codeagent_agent_no_progress_turns: int = Field(default=3, ge=1, le=MAX_AGENT_TURNS)
    codeagent_agent_deadline_seconds: int = Field(default=60, ge=1, le=MAX_AGENT_DEADLINE_SECONDS)
    codeagent_agent_model_timeout_seconds: int = Field(default=20, ge=1, le=300)
    codeagent_agent_context_budget_tokens: int = Field(default=8000, ge=256, le=200000)
    codeagent_completion_envelope_v1: bool = False
    codeagent_response_guard: bool = False
    codeagent_max_observation_bytes: int = Field(default=32768, ge=1024, le=1048576)
    codeagent_context_trust_enabled: bool = False
    codeagent_budgets_enabled: bool = False
    trusted_data_policy_path: str = "config/trusted_data_policies.json"
    budget_policy_path: str = "config/budget_policies.json"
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

    web_research_enabled: bool = False
    bocha_api_key: str = Field(default="", repr=False)
    web_research_max_requests: int = Field(default=4, ge=1, le=8)
    web_research_max_sources: int = Field(default=3, ge=1, le=5)

    rag_node_enabled: bool = False
    rag_node_base_url: str = ""
    rag_node_timeout_seconds: int = 30
    rag_node_top_k: int = 5
    rag_node_tenant_id: str = "default"
    rag_node_permission_tags: str = "public"
    rag_node_fail_open: bool = True

    jwt_secret_key: str = ""
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 60
    auth_bootstrap_enabled: bool = False
    auth_bootstrap_username: str = ""
    auth_bootstrap_password: str = ""
    auth_bootstrap_role: str = "admin"
    auth_demo_enabled: bool = False
    auth_demo_username: str = "test"
    auth_demo_password: str = ""

    alert_webhook_token: str = ""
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
    model_task_token_budget: int = Field(default=250000, ge=1, le=MAX_TASK_TOKENS)
    model_task_cost_budget: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    model_circuit_breaker_enabled: bool = False
    model_fallback_enabled: bool = True
    model_audit_enabled: bool = False
    model_max_output_tokens: int = Field(default=1024, ge=1, le=131072)
    model_budget_currency: str = "USD"
    model_price_catalog: dict[str, dict[str, object]] = Field(default_factory=dict)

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
        hide_input_in_errors=True,
        populate_by_name=True,
    )

    # 校验退避上下限、MCP 与沙盒的清理余量，以及 Docker 的非 root 数字身份。
    @model_validator(mode="after")
    def validate_sandbox_timeout_order(self) -> Self:
        if (
            self.state_transition_backoff_max_seconds
            < self.state_transition_backoff_initial_seconds
        ):
            raise ValueError(
                "state transition backoff maximum must be at least the initial delay"
            )
        if (
            self.worker_error_backoff_max_seconds
            < self.worker_error_backoff_initial_seconds
        ):
            raise ValueError(
                "WORKER_ERROR_BACKOFF_MAX_SECONDS must be greater than or equal to "
                "WORKER_ERROR_BACKOFF_INITIAL_SECONDS."
            )
        if self.websocket_poll_max_seconds < self.websocket_poll_initial_seconds:
            raise ValueError(
                "WEBSOCKET_POLL_MAX_SECONDS must be greater than or equal to "
                "WEBSOCKET_POLL_INITIAL_SECONDS."
            )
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

    # 优先使用显式数据库地址，否则根据独立连接参数生成 DSN。
    @property
    def database_url(self) -> str:
        if self.database_url_override.strip():
            return self.database_url_override.strip()
        return URL.create(
            drivername="postgresql+psycopg",
            username=self.postgres_user,
            password=self.postgres_password,
            host=self.postgres_host,
            port=self.postgres_port,
            database=self.postgres_db,
        ).render_as_string(hide_password=False)

    # 判断当前连接是否为允许入口自动建表的本地 SQLite。
    @property
    def should_auto_init_db(self) -> bool:
        return not self.is_production and self.database_url.startswith("sqlite")

    # 根据 Redis 的主机、端口与数据库编号构造连接地址。
    @property
    def redis_url(self) -> str:
        return f"redis://{self.redis_host}:{self.redis_port}/{self.redis_db}"

    # 拆分并清理外部 RAG 权限标签，生成用于授权过滤的列表。
    @property
    def rag_node_permission_tag_list(self) -> tuple[str, ...]:
        return tuple(
            item.strip()
            for item in self.rag_node_permission_tags.replace("；", ",").replace(";", ",").split(",")
            if item.strip()
        )

    # 根据运行环境名称判断是否启用生产安全约束。
    @property
    def is_production(self) -> bool:
        return self.app_env.strip().lower() in {"prod", "production"}

    # 兼容旧属性名称，返回通用模型或 Qwen 密钥是否已配置。
    @property
    def qwen_has_api_key(self) -> bool:
        return self.model_has_api_key

    # 解析通用模型供应方配置，并兼容旧 Qwen 配置。
    @property
    def model_provider_name(self) -> str:
        return self.model_provider.strip() or "qwen"

    # 优先选择通用模型密钥，未配置时使用兼容的 Qwen 密钥。
    @property
    def active_model_api_key(self) -> str:
        return self.model_api_key.strip() or self.qwen_api_key.strip()

    # 解析实际使用的模型服务地址，兼容旧配置。
    @property
    def active_model_base_url(self) -> str:
        return self.model_base_url.strip() or self.qwen_base_url.strip()

    # 解析实际用于对话生成的模型名称。
    @property
    def active_model_chat_model(self) -> str:
        return self.model_chat_model.strip() or self.qwen_model.strip()

    # 解析向量嵌入模型配置，兼容通用与 Qwen 参数。
    @property
    def active_model_embedding_model(self) -> str:
        return self.model_embedding_model.strip() or self.qwen_embedding_model.strip()

    # 解析重排模型配置，兼容通用与 Qwen 参数。
    @property
    def active_model_rerank_model(self) -> str:
        return self.model_rerank_model.strip() or self.qwen_rerank_model.strip()

    # 选取实际模型请求使用的超时时间。
    @property
    def active_model_timeout_seconds(self) -> int:
        return self.model_timeout_seconds if self.model_timeout_seconds > 0 else self.qwen_timeout_seconds

    # 选取模型网关允许的请求重试次数。
    @property
    def active_model_max_retries(self) -> int:
        return self.model_max_retries if self.model_max_retries >= 0 else self.qwen_max_retries

    # 选取实际模型调用使用的采样温度。
    @property
    def active_model_temperature(self) -> float:
        return self.model_temperature if self.model_temperature >= 0 else self.qwen_temperature

    # 检查最终解析出的模型密钥是否已配置。
    @property
    def model_has_api_key(self) -> bool:
        return bool(self.active_model_api_key)

    # 检查兼容 Qwen 的任一文本生成能力是否启用。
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

    # 集中校验运行所需凭证、数据库与生产约束，发现问题时阻止启动。
    def validate_runtime_security(self) -> None:
        errors: list[str] = []
        errors.extend(_required_secret_errors("JWT_SECRET_KEY", self.jwt_secret_key))
        errors.extend(_required_secret_errors("ALERT_WEBHOOK_TOKEN", self.alert_webhook_token))
        errors.extend(
            _required_secret_errors(
                "CODEAGENT_CONFIRMATION_SECRET",
                self.codeagent_confirmation_secret,
            )
        )
        errors.extend(self._database_security_errors())
        if self.auth_bootstrap_enabled:
            if not self.auth_bootstrap_username.strip():
                errors.append("AUTH_BOOTSTRAP_USERNAME must be set when bootstrap is enabled.")
            password = self.auth_bootstrap_password.strip()
            if not password:
                errors.append("AUTH_BOOTSTRAP_PASSWORD must be set when bootstrap is enabled.")
            elif _is_placeholder(password) or len(password) < MIN_BOOTSTRAP_PASSWORD_LENGTH:
                errors.append(
                    "AUTH_BOOTSTRAP_PASSWORD must be a non-placeholder password of at least "
                    f"{MIN_BOOTSTRAP_PASSWORD_LENGTH} characters."
                )

        if self.auth_demo_enabled and self.auth_demo_password and not self.auth_demo_username.strip():
            errors.append("AUTH_DEMO_USERNAME must be set when AUTH_DEMO_PASSWORD is configured.")

        if self.is_production:
            errors.extend(self._production_safety_errors())

        if errors:
            raise RuntimeError("Unsafe runtime configuration: " + " ".join(errors))

    # 检查数据库凭证，并要求生产配置提供独立的只读连接地址。
    def _database_security_errors(self) -> list[str]:
        primary_name = "DATABASE_URL" if self.database_url_override.strip() else "POSTGRES_PASSWORD"
        errors = _database_password_errors(primary_name, self.database_url)
        readonly_database_url = self.readonly_database_url.strip()
        if readonly_database_url:
            errors.extend(
                _database_password_errors("READONLY_DATABASE_URL", readonly_database_url)
            )
        elif self.is_production:
            errors.append("READONLY_DATABASE_URL must be set for production readonly SQL execution.")
        return errors

    # 单独执行数据库安全校验，供仅依赖数据库的入口使用。
    def validate_database_security(self) -> None:
        errors = self._database_security_errors()
        if errors:
            raise RuntimeError("Unsafe database configuration: " + " ".join(errors))

    # 收集生产部署中的模型、只读模式及沙盒隔离配置错误。
    def _production_safety_errors(self) -> list[str]:
        errors: list[str] = []
        readonly_database_url = self.readonly_database_url.strip()
        if readonly_database_url:
            try:
                readonly_identity = _database_role_identity(readonly_database_url)
                primary_identity = _database_role_identity(self.database_url)
            except (ArgumentError, ValueError):
                pass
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

        return errors

    def validate_production_safety(self) -> None:
        """兼容现有运维命令和测试使用的安全校验入口。"""
        self.validate_runtime_security()


# 读取并解析应用配置；运行安全校验由进程入口显式执行。
def load_settings() -> Settings:
    return Settings()


# 读取配置并校验数据库边界，供迁移和数据库维护入口使用。
def load_database_settings() -> Settings:
    settings = load_settings()
    settings.validate_database_security()
    return settings
