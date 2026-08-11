# Runtime Security and Reliability Hardening Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox syntax for tracking.

**Goal:** Remove insecure runtime defaults and process-global resources while adding a canonical error contract, fail-closed policy loading, safe retry behavior, explicit database pools, and bounded Worker/SSE polling.

**Architecture:** RuntimeResources is created only by explicit API, Worker, and CLI bootstraps and bound per request or job by ContextVar; it owns process-lifetime engines, session factories, Redis, and model clients. A small shared retry policy is used by state transitions, Worker recovery, and SSE polling. HTTP handlers convert classified domain and infrastructure failures into one error envelope and emit redacted structured logs.

**Tech Stack:** Python 3.13, FastAPI/Starlette, Pydantic Settings v2, SQLAlchemy/Alembic, Redis, pytest, React/Vite, Docker Compose.

## Global Constraints

- Never log secrets, passwords, JWTs, cookies, authorization headers, or database URLs with credentials.
- No module-level Settings, Engine, sessionmaker, Redis client, or model-client singleton may construct runtime resources.
- ContextVar binds existing process resources; it must not create a connection pool per request or task.
- All 4xx/5xx JSON responses use only an error object containing code, message, trace_id, and optional details. No top-level detail compatibility field remains.
- Missing, unreadable, or invalid policy files log a rate-limited structured warning and fail closed with POLICY_UNAVAILABLE.
- Retrying is bounded, exponential, jittered, cancellation-aware, and limited to transient races/failures; terminal/incompatible state transitions never retry.
- Preserve task ownership, tenant, permission-tag, after_sequence, terminal SSE event, sandbox binding, and audit invariants.
- Do not stage .env, local databases, build caches, or the primary checkout's untracked user documents.

---

## File Structure and Responsibility Map

| File | Responsibility |
| --- | --- |
| app/core/runtime.py | RuntimeResources, resource construction/closing, ContextVar bind/reset and no-context error. |
| app/core/retry.py | Injectable bounded exponential-backoff policy shared by transitions, Worker and SSE. |
| app/core/errors.py | Stable API error codes, ApiError, safe error envelope, exception-handler registration. |
| app/core/logging.py | Redacted JSON event formatter and structured exception logging helper. |
| app/db/session.py | Engine/session-factory creation from RuntimeResources; request dependency uses bound resources. |
| app/services/policy_availability.py | Policy load-state fingerprinting, warning rate limiting and PolicyUnavailableError. |
| app/services/persistence.py | Aggregate status counts and task state compare-and-swap transitions. |
| app/services/codeagent_tool_call_store.py | Retry-aware, idempotent tool-call conditional transitions. |
| app/api/routes/code_agent.py | Domain errors, ContextVar settings, asynchronous short-session SSE polling. |
| app/workers/codeagent_worker.py | Explicit bootstrap, structured failures and Worker-loop exponential backoff. |
| alembic/versions/20260809_0008_task_state_versions.py | Add/backfill/drop codeagent_tasks.state_version. |
| tests/test_runtime_context.py | Runtime binding, pool configuration and lifecycle regression tests. |
| tests/test_api_errors.py | End-to-end canonical HTTP error/envelope/header and log-redaction tests. |
| tests/test_policy_availability.py | Missing/invalid policy warning, rate-limit and fail-closed tests. |
| tests/test_state_transition_retry.py | Task/tool idempotency, incompatible-state and retry-delay tests. |
| tests/test_worker_backoff.py | Worker-loop delay cap and reset tests. |

### Task 1: Define explicit runtime context and injectable backoff primitives

**Files:**
- Create: app/core/runtime.py
- Create: app/core/retry.py
- Create: tests/test_runtime_context.py
- Create: tests/test_retry_policy.py
- Modify: tests/conftest.py

**Interfaces:**
- Produces RuntimeResources(settings, engine, session_factory, redis_client, model_gateway, readonly_engine) and create_runtime_resources(settings: Settings) -> RuntimeResources.
- Produces bind_runtime(resources: RuntimeResources), get_runtime() -> RuntimeResources, and RuntimeContextNotBound.
- Produces ExponentialBackoff(base_seconds, max_seconds, multiplier, jitter_ratio, random_float) with delay_for_attempt(attempt: int) -> float.
- Later tasks consume these interfaces instead of get_settings(), SessionLocal, or lru-cached client factories.

- [ ] **Step 1: Write failing context and backoff tests**

~~~python
def test_runtime_is_available_only_inside_its_bound_context() -> None:
    resources = make_test_runtime()
    with pytest.raises(RuntimeContextNotBound):
        get_runtime()
    with bind_runtime(resources):
        assert get_runtime() is resources
    with pytest.raises(RuntimeContextNotBound):
        get_runtime()


async def _child_reads_bound_runtime(resources: RuntimeResources) -> bool:
    with bind_runtime(resources):
        return await asyncio.create_task(_read_runtime(resources))


def test_async_child_inherits_parent_runtime_binding() -> None:
    assert asyncio.run(_child_reads_bound_runtime(make_test_runtime())) is True


def test_backoff_is_capped_and_uses_injected_jitter() -> None:
    policy = ExponentialBackoff(1, 5, 2, 0.25, random_float=lambda: 1.0)
    assert [policy.delay_for_attempt(i) for i in (1, 2, 3, 4)] == [1.25, 2.5, 5.0, 5.0]
~~~

- [ ] **Step 2: Run tests to verify RED**

Run: python -m pytest tests/test_runtime_context.py tests/test_retry_policy.py -q

Expected: FAIL because app.core.runtime and app.core.retry do not exist.

- [ ] **Step 3: Implement the minimal context and backoff API**

~~~python
_runtime_var: ContextVar[RuntimeResources | None] = ContextVar("runtime_resources", default=None)

@contextmanager
def bind_runtime(resources: RuntimeResources) -> Iterator[RuntimeResources]:
    token = _runtime_var.set(resources)
    try:
        yield resources
    finally:
        _runtime_var.reset(token)

def get_runtime() -> RuntimeResources:
    resources = _runtime_var.get()
    if resources is None:
        raise RuntimeContextNotBound("RuntimeResources must be bound by an entrypoint.")
    return resources
~~~

Implement delay_for_attempt as min(max_seconds, base_seconds * multiplier ** (attempt - 1)), then apply positive-only jitter of at most jitter_ratio using the injected random function. Add a test-only make_test_runtime fixture that owns an in-memory SQLite engine and fake Redis/model objects; close it after each test rather than adding a global fixture singleton.

- [ ] **Step 4: Run focused tests to verify GREEN**

Run: python -m pytest tests/test_runtime_context.py tests/test_retry_policy.py -q

Expected: PASS; nested and child contexts resolve the same resources, and backoff values are deterministic.

- [ ] **Step 5: Commit**

~~~powershell
git add app/core/runtime.py app/core/retry.py tests/conftest.py tests/test_runtime_context.py tests/test_retry_policy.py
git commit -m "feat: bind runtime resources through context"
~~~

### Task 2: Move engine/session/Redis/model construction into RuntimeResources and configure pools

**Files:**
- Modify: app/core/config.py
- Modify: app/db/session.py
- Modify: app/services/task_queue.py
- Modify: app/services/codeagent_tool_runtime.py
- Modify: app/services/model_gateway.py
- Modify: app/services/qwen_client.py
- Modify: app/core/observability.py
- Modify: tests/test_runtime_context.py
- Modify: tests/test_codeagent_tool_runtime.py

**Interfaces:**
- Consumes get_runtime() and RuntimeResources.session_factory from Task 1.
- Produces create_database_engine(settings: Settings, readonly: bool = False) -> Engine and get_db() -> Generator[Session, None, None].
- Produces DB_POOL_SIZE, DB_MAX_OVERFLOW, DB_POOL_TIMEOUT_SECONDS, DB_POOL_RECYCLE_SECONDS and DB_POOL_PRE_PING settings.

- [ ] **Step 1: Write failing pool and no-global-resource tests**

~~~python
def test_postgres_engine_receives_explicit_queue_pool_settings(monkeypatch) -> None:
    calls: dict[str, object] = {}
    monkeypatch.setattr(runtime_module, "create_engine", lambda url, **kwargs: calls.update(kwargs) or object())
    create_database_engine(Settings(database_url_override="postgresql+psycopg://u:p@db/app", db_pool_size=7, db_max_overflow=3, db_pool_timeout_seconds=11, db_pool_recycle_seconds=600))
    assert calls["pool_size"] == 7
    assert calls["max_overflow"] == 3
    assert calls["pool_timeout"] == 11
    assert calls["pool_recycle"] == 600
    assert calls["pool_pre_ping"] is True


def test_sqlite_engine_does_not_receive_queue_pool_arguments(monkeypatch) -> None:
    calls: dict[str, object] = {}
    monkeypatch.setattr(runtime_module, "create_engine", lambda url, **kwargs: calls.update(kwargs) or object())
    create_database_engine(Settings(database_url_override="sqlite:///:memory:"))
    assert "max_overflow" not in calls
    assert "pool_timeout" not in calls


def test_session_dependency_uses_the_bound_runtime_factory() -> None:
    with bind_runtime(make_test_runtime()) as runtime:
        session = next(get_db())
        assert session.bind is runtime.engine
~~~

- [ ] **Step 2: Run tests to verify RED**

Run: python -m pytest tests/test_runtime_context.py::test_postgres_engine_receives_explicit_queue_pool_settings tests/test_runtime_context.py::test_sqlite_engine_does_not_receive_queue_pool_arguments -q

Expected: FAIL because create_database_engine and pool fields are absent and app.db.session still builds globals on import.

- [ ] **Step 3: Implement process-lifetime resource construction**

~~~python
def create_database_engine(settings: Settings, *, readonly: bool = False) -> Engine:
    url = settings.readonly_database_url if readonly else settings.database_url
    if make_url(url).get_backend_name() == "sqlite":
        return create_engine(url, pool_pre_ping=settings.db_pool_pre_ping)
    return create_engine(
        url,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_timeout=settings.db_pool_timeout_seconds,
        pool_recycle=settings.db_pool_recycle_seconds,
        pool_pre_ping=settings.db_pool_pre_ping,
    )
~~~

Remove settings, engine, and SessionLocal module globals from app/db/session.py. Create primary engine/session factory and optional read-only engine once in create_runtime_resources; close Redis and dispose both engines in RuntimeResources.close(). Replace get_redis_client() and cached model/Qwen factories with get_runtime().redis_client and get_runtime().model_gateway. Update metrics and readonly SQL execution to use bound resources. Keep document/code-index content caches because they are data caches, not resource singletons.

- [ ] **Step 4: Run focused runtime, queue and tool-runtime regressions**

Run: python -m pytest tests/test_runtime_context.py tests/test_codeagent_tool_runtime.py tests/test_codeagent_audit_outbox.py -q

Expected: PASS; explicit pools are used for server databases, SQLite remains compatible, and Redis/model callers no longer need cached constructors.

- [ ] **Step 5: Commit**

~~~powershell
git add app/core/runtime.py app/core/config.py app/db/session.py app/services/task_queue.py app/services/codeagent_tool_runtime.py app/services/model_gateway.py app/services/qwen_client.py app/core/observability.py tests/test_runtime_context.py tests/test_codeagent_tool_runtime.py tests/test_codeagent_audit_outbox.py
git commit -m "refactor: centralize runtime resources and database pools"
~~~

### Task 3: Convert API, Worker, CLI and service call sites to the bound runtime

**Files:**
- Modify: app/main.py
- Modify: app/workers/codeagent_worker.py
- Modify: app/cli/create_user.py
- Modify: app/cli/replay_dlq.py
- Modify: app/api/dependencies/auth.py
- Modify: app/api/routes/auth.py
- Modify: app/api/routes/alerts.py
- Modify: app/api/routes/code_agent.py
- Modify: app/services/codeagent_agent_runtime.py
- Modify: app/services/codeagent_mcp_client.py
- Modify: app/services/codeagent_retrieval.py
- Modify: app/services/codeagent_rbac.py
- Modify: app/services/codeagent_sandbox_tools.py
- Modify: app/services/codeagent_tools.py
- Modify: app/services/codeagent_tool_gateway.py
- Modify: app/services/commercial_readiness.py
- Modify: app/services/pilot_acceptance_package.py
- Modify: app/services/pilot_delivery_report.py
- Modify: alembic/env.py
- Modify: tests/conftest.py and tests that monkeypatch get_settings or SessionLocal

**Interfaces:**
- Consumes create_runtime_resources, bind_runtime, get_runtime and explicit Settings parameters from Tasks 1-2.
- Produces create_app(settings: Settings | None = None, resources: RuntimeResources | None = None) -> FastAPI.
- Produces worker_main(settings: Settings | None = None, resources: RuntimeResources | None = None) -> None with no import-time setup.

- [ ] **Step 1: Write failing entrypoint and source-hygiene tests**

~~~python
def test_importing_main_does_not_construct_or_validate_runtime(monkeypatch) -> None:
    monkeypatch.setattr(runtime_module, "create_runtime_resources", pytest.fail)
    module = importlib.reload(importlib.import_module("app.main"))
    assert callable(module.create_app)


def test_runtime_entrypoints_do_not_import_get_settings_or_sessionlocal() -> None:
    for path in ("app/main.py", "app/workers/codeagent_worker.py", "app/db/session.py"):
        source = Path(path).read_text(encoding="utf-8")
        assert "get_settings" not in source
        assert "SessionLocal" not in source
~~~

- [ ] **Step 2: Run tests to verify RED**

Run: python -m pytest tests/test_runtime_context.py::test_importing_main_does_not_construct_or_validate_runtime tests/test_runtime_context.py::test_runtime_entrypoints_do_not_import_get_settings_or_sessionlocal -q

Expected: FAIL because API and Worker construct Settings and SessionLocal at import time.

- [ ] **Step 3: Implement explicit bootstraps and migrate callers**

~~~python
def create_app(settings: Settings | None = None, resources: RuntimeResources | None = None) -> FastAPI:
    active_settings = settings or load_settings()
    app = FastAPI(title=active_settings.app_name, version="0.1.0")
    @asynccontextmanager
    async def lifespan(_: FastAPI):
        runtime = resources or create_runtime_resources(active_settings)
        runtime.settings.validate_runtime_security()
        with bind_runtime(runtime):
            app.state.runtime = runtime
            yield
        runtime.close()
    app.router.lifespan_context = lifespan
    return app
~~~

Make Worker initialize logging and resources in worker_main, bind resources around recovery and each queue-message execution, and close them in finally. Convert every listed direct get_settings(), SessionLocal, Redis, and model call to either an explicit injected Settings parameter or get_runtime(). Alembic remains an explicit CLI entrypoint and calls load_settings() once per migration command, not a cached global. Update direct-function tests to bind test runtime instead of monkeypatching removed singletons.

- [ ] **Step 4: Run entrypoint and affected service tests**

Run: python -m pytest tests/test_runtime_context.py tests/test_codeagent_agent_runtime.py tests/test_codeagent_confirmation_api.py tests/test_codeagent_audit_outbox.py tests/test_codeagent_sandbox_tools.py -q

Expected: PASS; import is side-effect free, API lifespan and Worker own resources, and direct service tests use the context fixture.

- [ ] **Step 5: Commit**

~~~powershell
git add app/main.py app/workers/codeagent_worker.py app/cli app/api app/services app/db/session.py app/core/observability.py alembic/env.py tests
git commit -m "refactor: bind api and worker resources per execution"
~~~

### Task 4: Remove all operational secrets/default credentials and harden startup configuration

**Files:**
- Modify: app/core/config.py
- Modify: app/services/users.py
- Modify: app/api/routes/auth.py
- Modify: docker-compose.yml
- Modify: .env.example
- Modify: .env.production.example
- Modify: README.md
- Modify: tests/test_config_safety.py
- Modify: tests/test_security.py

**Interfaces:**
- Produces load_settings() -> Settings with no lru_cache and Settings.validate_runtime_security() -> None.
- Produces AUTH_BOOTSTRAP_ENABLED defaulting to false; ensure_development_demo_user returns None unless explicitly enabled with supplied credentials.
- Consumes explicit pool settings introduced in Task 2.

- [ ] **Step 1: Write failing security and bootstrap tests**

~~~python
def test_runtime_validation_rejects_empty_and_known_placeholder_secrets() -> None:
    for secret in ("", "change-me-in-production", "x" * 31):
        settings = hardened_settings(jwt_secret_key=secret)
        with pytest.raises(RuntimeError, match="JWT_SECRET_KEY"):
            settings.validate_runtime_security()


def test_bootstrap_user_is_disabled_without_explicit_opt_in(db: Session) -> None:
    settings = hardened_settings(auth_bootstrap_enabled=False)
    assert ensure_development_demo_user(db, settings) is None
    assert db.query(UserAccount).count() == 0


def test_examples_and_compose_do_not_contain_historical_secret_values() -> None:
    text = "\n".join(Path(name).read_text(encoding="utf-8") for name in (".env.example", "docker-compose.yml"))
    for forbidden in ("change-me-in-production", "admin123456", "local-alertmanager-token"):
        assert forbidden not in text
~~~

- [ ] **Step 2: Run tests to verify RED**

Run: python -m pytest tests/test_config_safety.py -q

Expected: FAIL because known secrets and default demo credentials are accepted outside production and present in examples/Compose.

- [ ] **Step 3: Implement fail-fast security validation and deployment configuration**

~~~python
def validate_runtime_security(self) -> None:
    errors = _required_secret_errors(
        JWT_SECRET_KEY=self.jwt_secret_key,
        ALERT_WEBHOOK_TOKEN=self.alert_webhook_token,
        CODEAGENT_CONFIRMATION_SECRET=self.codeagent_confirmation_secret,
    )
    if self.auth_bootstrap_enabled:
        errors.extend(_bootstrap_credential_errors(self.auth_bootstrap_username, self.auth_bootstrap_password))
    if make_url(self.database_url).get_backend_name() != "sqlite":
        errors.extend(_database_credential_errors(self.database_url))
    if errors:
        raise RuntimeError("Unsafe runtime configuration: " + " ".join(errors))
~~~

Replace default secrets and demo credentials with empty settings fields; retain non-secret operational defaults only. Remove automatic demo-user creation from login and gate it behind explicit bootstrap. Replace Compose password/secret/Grafana default substitutions with required-variable substitutions, while disabled bootstrap fields remain empty. Document python -c "import secrets; print(secrets.token_urlsafe(48))" as the local secret-generation command and never commit generated output.

- [ ] **Step 4: Run security and auth regressions**

Run: python -m pytest tests/test_config_safety.py tests/test_security.py tests/test_codeagent_control_plane_models.py -q

Expected: PASS; runtime refuses unsafe values, no account appears by default, and explicit hardened test settings still authenticate correctly.

- [ ] **Step 5: Commit**

~~~powershell
git add app/core/config.py app/services/users.py app/api/routes/auth.py docker-compose.yml .env.example .env.production.example README.md tests/test_config_safety.py tests/test_security.py
git commit -m "fix: remove default credentials and runtime secrets"
~~~

### Task 5: Add canonical API errors and redacted structured exception logging

**Files:**
- Create: app/core/errors.py
- Create: tests/test_api_errors.py
- Modify: app/core/logging.py
- Modify: app/core/observability.py
- Modify: app/main.py
- Modify: app/core/security.py
- Modify: app/api/dependencies/auth.py
- Modify: app/api/routes/auth.py
- Modify: app/api/routes/alerts.py
- Modify: app/api/routes/code_agent.py
- Modify: frontend/console/src/App.jsx
- Modify: docs/api-reference.md

**Interfaces:**
- Produces ErrorCode, ApiError(status_code, code, message, details=None, headers=None), error_response and register_exception_handlers(app).
- Produces log_exception(event, component, error_code, safe_fields) that uses redaction.
- Consumes get_trace_id() so payload and X-Trace-ID agree.

- [ ] **Step 1: Write failing HTTP-contract and log-redaction tests**

~~~python
def test_validation_error_uses_only_the_canonical_error_envelope(client: TestClient) -> None:
    response = client.post("/api/v1/auth/login", json={"username": 9})
    body = response.json()
    assert response.status_code == 422
    assert set(body) == {"error"}
    assert body["error"]["code"] == "VALIDATION_ERROR"
    assert body["error"]["trace_id"] == response.headers["X-Trace-ID"]
    assert "detail" not in body


def test_unhandled_exception_is_redacted_and_logged_with_trace_id(caplog, client: TestClient) -> None:
    response = client.get("/test/raises-secret")
    assert response.json()["error"]["code"] == "INTERNAL_ERROR"
    assert "database-password" not in caplog.text
    assert response.headers["X-Trace-ID"] in caplog.text
~~~

- [ ] **Step 2: Run tests to verify RED**

Run: python -m pytest tests/test_api_errors.py -q

Expected: FAIL because FastAPI emits top-level detail and no global handlers/log-redaction helper exist.

- [ ] **Step 3: Implement the envelope, handlers and structured logs**

~~~python
def error_response(error: ApiError, request: Request) -> JSONResponse:
    trace_id = get_trace_id() or request.headers.get("X-Trace-ID") or str(uuid.uuid4())
    payload = {"error": {"code": error.code.value, "message": error.message, "trace_id": trace_id}}
    if error.details:
        payload["error"]["details"] = error.details
    return JSONResponse(payload, status_code=error.status_code, headers={**error.headers, "X-Trace-ID": trace_id})
~~~

Handle ApiError, legacy HTTPException, RequestValidationError, classified dependency errors, and final Exception; map legacy exceptions to stable codes without exposing original strings. Replace route/dependency/security raises with ApiError. Extend JsonFormatter to whitelist fields and recursively redact sensitive key names before JSON serialization. Change the console fetch helper to parse body.error.code/body.error.message, falling back only to generic transport error when the body is not JSON.

- [ ] **Step 4: Run API, authorization and console contract tests**

Run: python -m pytest tests/test_api_errors.py tests/test_codeagent_agent_api.py tests/test_codeagent_confirmation_api.py tests/test_codeagent_fork_api.py tests/test_codeagent_sse.py -q

Expected: PASS; every tested 4xx/5xx has the same envelope and no log includes test secret material.

- [ ] **Step 5: Commit**

~~~powershell
git add app/core/errors.py app/core/logging.py app/core/observability.py app/main.py app/core/security.py app/api frontend/console/src/App.jsx docs/api-reference.md tests/test_api_errors.py tests/test_codeagent_agent_api.py tests/test_codeagent_confirmation_api.py tests/test_codeagent_fork_api.py tests/test_codeagent_sse.py
git commit -m "feat: standardize api errors and exception logs"
~~~

### Task 6: Make all policy loaders observable and fail closed

**Files:**
- Create: app/services/policy_availability.py
- Create: tests/test_policy_availability.py
- Modify: app/services/opencode_agent_config.py
- Modify: app/services/codeagent_tools.py
- Modify: app/services/codeagent_rbac.py
- Modify: app/services/codeagent_tool_gateway.py
- Modify: app/api/routes/code_agent.py
- Modify: app/api/routes/health.py
- Modify: tests/test_opencode_agent_config.py
- Modify: tests/test_codeagent_rbac.py
- Modify: tests/test_codeagent_tools.py

**Interfaces:**
- Produces PolicyUnavailableError(policy_name: str, path: Path, reason: str) and load_policy_file(policy_name, path, parser).
- Produces policy_readiness_snapshot() -> dict[str, object] for readiness reporting.
- Consumes ApiError mapping from Task 5 to return POLICY_UNAVAILABLE / 503 at the HTTP boundary.

- [ ] **Step 1: Write failing missing/invalid policy tests**

~~~python
def test_missing_sql_policy_warns_once_and_never_returns_default_policy(caplog, tmp_path: Path) -> None:
    missing = tmp_path / "missing.json"
    with pytest.raises(PolicyUnavailableError):
        load_sql_tool_policy(missing)
    with pytest.raises(PolicyUnavailableError):
        load_sql_tool_policy(missing)
    warnings = [record for record in caplog.records if getattr(record, "event", "") == "policy_file_missing"]
    assert len(warnings) == 1


def test_policy_unavailable_maps_to_safe_http_error(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(code_agent, "load_opencode_project_config", lambda: (_ for _ in ()).throw(PolicyUnavailableError("opencode", Path("x"), "missing")))
    response = client.get("/api/v1/code-agent/agents", headers=auth_headers())
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "POLICY_UNAVAILABLE"
~~~

- [ ] **Step 2: Run tests to verify RED**

Run: python -m pytest tests/test_policy_availability.py -q

Expected: FAIL because missing OpenCode/SQL policies return in-code defaults and no PolicyUnavailableError exists.

- [ ] **Step 3: Implement centralized availability tracking and safe denial**

~~~python
def load_policy_file(policy_name: str, path: Path, parser: Callable[[str], T]) -> T:
    fingerprint = _fingerprint(path)
    try:
        value = parser(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        _warn_once(policy_name, path, fingerprint, "policy_file_missing")
        raise PolicyUnavailableError(policy_name, path, "missing") from exc
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        _warn_once(policy_name, path, fingerprint, "policy_file_invalid")
        raise PolicyUnavailableError(policy_name, path, "invalid") from exc
    _mark_available(policy_name, path, fingerprint)
    return value
~~~

Remove DEFAULT_PROJECT_CONFIG and DEFAULT_SQL_TOOL_POLICY runtime fallbacks; retain only schema/data-class normalizers that cannot grant permission. OpenCode uses its configured default_agent only after a valid file is loaded. RBAC, SQL policy, agent profile resolution and tool execution propagate availability failure to the API handler or return a blocked tool observation. Health/readiness reports invalid/missing policy controls without making a permissive decision.

- [ ] **Step 4: Run policy, RBAC and governed-tool regressions**

Run: python -m pytest tests/test_policy_availability.py tests/test_opencode_agent_config.py tests/test_codeagent_rbac.py tests/test_codeagent_tools.py tests/test_codeagent_tool_gateway.py -q

Expected: PASS; valid fixtures keep behavior and missing/invalid files yield one warning plus no executable permission.

- [ ] **Step 5: Commit**

~~~powershell
git add app/services/policy_availability.py app/services/opencode_agent_config.py app/services/codeagent_tools.py app/services/codeagent_rbac.py app/services/codeagent_tool_gateway.py app/api/routes/code_agent.py app/api/routes/health.py tests/test_policy_availability.py tests/test_opencode_agent_config.py tests/test_codeagent_rbac.py tests/test_codeagent_tools.py
git commit -m "fix: fail closed when policy files are unavailable"
~~~

### Task 7: Add task state version migration and bounded transition retry

**Files:**
- Create: alembic/versions/20260809_0008_task_state_versions.py
- Create: tests/test_state_transition_retry.py
- Modify: app/db/models.py
- Modify: app/services/persistence.py
- Modify: app/services/codeagent_tool_call_store.py
- Modify: app/services/codeagent_tool_gateway.py
- Modify: app/api/routes/code_agent.py
- Modify: tests/test_codeagent_tool_call_store.py
- Modify: tests/test_codeagent_confirmation_api.py

**Interfaces:**
- Produces CodeAgentTask.state_version: int and TaskStateConflict.
- Produces transition_codeagent_task(db, task_id, expected_version, allowed_statuses, next_status, updates, retry_policy, sleep) -> CodeAgentTask.
- Extends transition_tool_call with retry_policy and sleep arguments plus idempotent target-state detection.

- [ ] **Step 1: Write failing state conflict and idempotency tests**

~~~python
def test_task_transition_retries_a_transient_compare_and_swap_conflict(db: Session) -> None:
    task = make_task(db, status="queued", state_version=0)
    delays: list[float] = []
    result = transition_codeagent_task(
        db, task.id, expected_version=0, allowed_statuses={"queued"}, next_status="running",
        updates={}, retry_policy=ExponentialBackoff(0.01, 1, 2, 0, lambda: 0), sleep=delays.append,
    )
    assert result.status == "running"
    assert result.state_version == 1
    assert delays == [0.01]


def test_tool_transition_is_idempotent_when_another_worker_reaches_target(db: Session) -> None:
    tool_call = make_tool_call(db, status="executing")
    assert transition_tool_call(db, tenant_id=tool_call.tenant_id, task_id=tool_call.task_id, tool_call_id=tool_call.tool_call_id, expected_status="executing", next_status="succeeded").status == "succeeded"
    assert transition_tool_call(db, tenant_id=tool_call.tenant_id, task_id=tool_call.task_id, tool_call_id=tool_call.tool_call_id, expected_status="executing", next_status="succeeded").status == "succeeded"


def test_terminal_incompatible_transition_does_not_sleep_or_retry(db: Session) -> None:
    with pytest.raises(ToolCallStateConflict):
        transition_tool_call(db, tenant_id="tenant-a", task_id="task-a", tool_call_id="call-a", expected_status="received", next_status="executing", sleep=pytest.fail)
~~~

- [ ] **Step 2: Run tests to verify RED**

Run: python -m pytest tests/test_state_transition_retry.py tests/test_codeagent_tool_call_store.py -q

Expected: FAIL because tasks have no version, tool transitions immediately raise after a competing update, and retry arguments do not exist.

- [ ] **Step 3: Implement migration and retry-aware conditional transitions**

~~~python
op.add_column("codeagent_tasks", sa.Column("state_version", sa.Integer(), nullable=True))
op.execute(sa.text("UPDATE codeagent_tasks SET state_version = 0 WHERE state_version IS NULL"))
op.alter_column("codeagent_tasks", "state_version", nullable=False, server_default="0")

updated = db.query(CodeAgentTask).filter(
    CodeAgentTask.id == task_id,
    CodeAgentTask.state_version == observed_version,
    CodeAgentTask.status.in_(allowed_statuses),
).update({"status": next_status, "state_version": CodeAgentTask.state_version + 1, **updates})
~~~

For every current task mutation (running, completed, waiting_confirmation, queued-after-confirmation, retry-scheduled, failed), call the central transition helper with legal prior states. On zero-row update rollback, reload in a fresh transaction: return success only if requested target plus idempotent fields already persist; raise on terminal/incompatible state; otherwise sleep according to STATE_TRANSITION settings and retry. Apply the same reload/target-status logic to tool calls. Route confirmation maps exhausted conflicts to TASK_STATE_CONFLICT and logs attempt/delay.

- [ ] **Step 4: Run transition, confirmation and gateway regressions**

Run: python -m pytest tests/test_state_transition_retry.py tests/test_codeagent_tool_call_store.py tests/test_codeagent_confirmation_api.py tests/test_codeagent_tool_gateway.py -q

Expected: PASS; state versions increment once, races retry with deterministic delay, repeated target transition is safe, and terminal transitions are not retried.

- [ ] **Step 5: Verify migration and commit**

~~~powershell
python -m alembic upgrade head
python -m alembic downgrade -1
python -m alembic upgrade head
git add alembic/versions/20260809_0008_task_state_versions.py app/db/models.py app/services/persistence.py app/services/codeagent_tool_call_store.py app/services/codeagent_tool_gateway.py app/api/routes/code_agent.py tests/test_state_transition_retry.py tests/test_codeagent_tool_call_store.py tests/test_codeagent_confirmation_api.py
git commit -m "fix: retry transient task state conflicts"
~~~

### Task 8: Replace status counting with a database aggregate and guard query shape

**Files:**
- Modify: app/services/persistence.py
- Modify: tests/test_codeagent_control_plane_models.py
- Create: tests/test_codeagent_query_shape.py

**Interfaces:**
- Keeps count_owned_codeagent_tasks_by_status(db, owner_username, tenant_id) -> dict[str, int].
- Produces one SELECT status, count(id) GROUP BY status query and returns zeroes for missing canonical statuses.

- [ ] **Step 1: Write a failing aggregate-query test and list-query guard**

~~~python
def test_status_counts_are_computed_by_group_by_in_the_database(db: Session, sql_capture) -> None:
    make_tasks(db, statuses=["queued", "queued", "running", "completed"])
    counts = count_owned_codeagent_tasks_by_status(db, "alice", tenant_id="tenant-a")
    assert counts == {"queued": 2, "running": 1, "completed": 1, "failed": 0}
    statement = " ".join(sql_capture.selects[-1].upper().split())
    assert "COUNT(" in statement
    assert "GROUP BY" in statement


def test_task_list_statement_count_does_not_grow_with_row_count(db: Session, sql_capture) -> None:
    make_tasks(db, statuses=["queued"] * 30)
    list_owned_codeagent_tasks(db, "alice", tenant_id="tenant-a", limit=100)
    assert len(sql_capture.selects) == 1
~~~

- [ ] **Step 2: Run tests to verify RED**

Run: python -m pytest tests/test_codeagent_query_shape.py -q

Expected: FAIL because the current count query selects every task id/status and has no GROUP BY.

- [ ] **Step 3: Implement the aggregate**

~~~python
rows = db.execute(
    select(CodeAgentTask.status, func.count(CodeAgentTask.id))
    .where(
        CodeAgentTask.requested_by == owner_username,
        CodeAgentTask.tenant_id == tenant_id,
        CodeAgentTask.is_deleted.is_(False),
    )
    .group_by(CodeAgentTask.status)
).all()
counts.update({str(status): int(total) for status, total in rows})
~~~

Keep task-list serialization on scalar task fields; do not add eager relationship loading without a response field that needs it. Register SQL capture only in tests and remove it in fixture teardown.

- [ ] **Step 4: Run aggregate and control-plane regressions**

Run: python -m pytest tests/test_codeagent_query_shape.py tests/test_codeagent_control_plane_models.py -q

Expected: PASS; tenant filtering and zero-filled output are preserved while counts come from one aggregate query.

- [ ] **Step 5: Commit**

~~~powershell
git add app/services/persistence.py tests/test_codeagent_query_shape.py tests/test_codeagent_control_plane_models.py
git commit -m "perf: aggregate codeagent task status counts"
~~~

### Task 9: Add Worker-loop exponential backoff with structured errors

**Files:**
- Create: tests/test_worker_backoff.py
- Modify: app/workers/codeagent_worker.py
- Modify: app/core/config.py
- Modify: tests/test_codeagent_audit_outbox.py

**Interfaces:**
- Produces run_worker_loop(consumer_name, consume_once, sleep, should_stop) -> None.
- Consumes ExponentialBackoff and WORKER_ERROR_BACKOFF_INITIAL_SECONDS, WORKER_ERROR_BACKOFF_MAX_SECONDS, WORKER_ERROR_BACKOFF_MULTIPLIER, WORKER_ERROR_BACKOFF_JITTER_RATIO.

- [ ] **Step 1: Write failing Worker-loop tests**

~~~python
def test_worker_loop_exponentially_backs_off_and_resets_after_success() -> None:
    outcomes = iter([RuntimeError("one"), RuntimeError("two"), None, RuntimeError("three"), KeyboardInterrupt()])
    delays: list[float] = []
    run_worker_loop("worker-1", consume_once=lambda _: _raise_or_return(next(outcomes)), sleep=delays.append, should_stop=lambda: False)
    assert delays == [1.0, 2.0, 1.0]


def test_worker_loop_logs_attempt_and_delay(caplog) -> None:
    outcomes = iter([RuntimeError("one"), KeyboardInterrupt()])
    run_worker_loop("worker-2", consume_once=lambda _: _raise_or_return(next(outcomes)), sleep=lambda _: None, should_stop=lambda: False)
    record = next(item for item in caplog.records if getattr(item, "event", "") == "worker_loop_error")
    assert record.attempt == 1
    assert record.retry_delay_ms == 1000
~~~

- [ ] **Step 2: Run tests to verify RED**

Run: python -m pytest tests/test_worker_backoff.py -q

Expected: FAIL because the Worker has no extracted loop function and always calls time.sleep(1).

- [ ] **Step 3: Implement the reusable Worker loop**

~~~python
consecutive_failures = 0
while not should_stop():
    try:
        consume_once(consumer_name)
        consecutive_failures = 0
    except KeyboardInterrupt:
        return
    except Exception:
        consecutive_failures += 1
        delay = policy.delay_for_attempt(consecutive_failures)
        log_exception("worker_loop_error", component="worker", error_code="WORKER_LOOP_ERROR", attempt=consecutive_failures, retry_delay_ms=round(delay * 1000))
        sleep(delay)
~~~

Keep task-specific retry/DLQ behavior unchanged. Ensure cancellation/system-exit is re-raised, then make main call run_worker_loop after explicit runtime bootstrap from Task 3.

- [ ] **Step 4: Run Worker tests to verify GREEN**

Run: python -m pytest tests/test_worker_backoff.py tests/test_codeagent_audit_outbox.py tests/test_codeagent_confirmation.py -q

Expected: PASS; recovery remains intact and the outer loop backs off, caps and resets deterministically.

- [ ] **Step 5: Commit**

~~~powershell
git add app/workers/codeagent_worker.py app/core/config.py tests/test_worker_backoff.py tests/test_codeagent_audit_outbox.py
git commit -m "fix: back off worker loop failures"
~~~

### Task 10: Make SSE polling asynchronous, short-lived and exponentially backed off

**Files:**
- Modify: app/api/routes/code_agent.py
- Modify: app/core/config.py
- Modify: tests/test_codeagent_sse.py
- Create: tests/test_codeagent_sse_polling.py

**Interfaces:**
- Produces async def stream_task_events(task_id: str, owner_username: str, tenant_id: str, after_sequence: int, max_wait_seconds: int, session_factory: sessionmaker, sleep: Callable[[float], Awaitable[None]], clock: Callable[[], float]) -> AsyncIterator[str] using session_factory and copied authenticated-user values.
- Consumes SSE_POLL_INITIAL_SECONDS, SSE_POLL_MAX_SECONDS, SSE_POLL_MULTIPLIER, SSE_POLL_JITTER_RATIO and ExponentialBackoff.

- [ ] **Step 1: Write failing async polling tests**

~~~python
@pytest.mark.asyncio
async def test_sse_empty_polls_back_off_then_reset_when_event_arrives() -> None:
    sleeps: list[float] = []
    batches = iter([[], [], [completed_event(sequence=3)]])
    emitted = [item async for item in stream_task_events(
        task_id="task-1", owner_username="alice", tenant_id="tenant-a", after_sequence=0,
        max_wait_seconds=10, session_factory=fake_session_factory(batches), sleep=lambda delay: sleeps.append(delay), clock=step_clock(),
    )]
    assert sleeps == [0.25, 0.5]
    assert any("event: completed" in item for item in emitted)


@pytest.mark.asyncio
async def test_sse_closes_each_poll_session_and_propagates_cancellation() -> None:
    source = stream_task_events(
        task_id="task-1", owner_username="alice", tenant_id="tenant-a", after_sequence=0,
        max_wait_seconds=10, session_factory=fake_session_factory(iter([[]])), sleep=cancelled_sleep, clock=step_clock(),
    )
    with pytest.raises(asyncio.CancelledError):
        await consume_until_cancelled(source)
    assert fake_session_factory.closed_count == fake_session_factory.created_count
~~~

- [ ] **Step 2: Run tests to verify RED**

Run: python -m pytest tests/test_codeagent_sse_polling.py tests/test_codeagent_sse.py -q

Expected: FAIL because endpoint is a synchronous generator retaining request db and sleeps for a fixed 0.5 seconds.

- [ ] **Step 3: Implement async short-session SSE polling**

~~~python
async def stream_task_events(task_id: str, owner_username: str, tenant_id: str, after_sequence: int, max_wait_seconds: int, session_factory: sessionmaker, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep, clock: Callable[[], float] = time.monotonic) -> AsyncIterator[str]:
    delay_attempt = 1
    while clock() < deadline:
        events, terminal = await anyio.to_thread.run_sync(_read_events_once, session_factory, task_id, owner_username, tenant_id, last_sequence)
        if events:
            delay_attempt = 1
            for event in events:
                yield format_sse_event(_task_event_sse_payload(event))
            if terminal:
                return
            continue
        delay = policy.delay_for_attempt(delay_attempt)
        delay_attempt += 1
        await sleep(min(delay, max(0.0, deadline - clock())))
~~~

Authorize task before StreamingResponse, copy only task id/owner/tenant, and acquire/close a new session inside _read_events_once. Do not capture request Session; on cancellation re-raise. Add optional SSE comment heartbeat only when it does not alter event sequence or terminal delivery.

- [ ] **Step 4: Run SSE and console stream regressions**

Run: python -m pytest tests/test_codeagent_sse_polling.py tests/test_codeagent_sse.py tests/test_codeagent_task_events.py -q

Expected: PASS; stream replay, terminal events and authorization remain unchanged while idle polling backs off and sessions close per poll.

- [ ] **Step 5: Commit**

~~~powershell
git add app/api/routes/code_agent.py app/core/config.py tests/test_codeagent_sse.py tests/test_codeagent_sse_polling.py
git commit -m "fix: back off idle sse polling"
~~~

### Task 11: Update API documentation, deployment checks and static hygiene tests

**Files:**
- Modify: docs/api-reference.md
- Modify: README.md
- Modify: tests/test_source_hygiene.py
- Modify: tests/test_console_progress_page.py
- Modify: frontend/console/src/App.jsx
- Modify: app/static/console through documented Vite build only

**Interfaces:**
- Documents canonical error payload, stable error-code meanings, trace-id support, required environment variables and fail-closed policy readiness.
- Produces source checks that reject historical real defaults and direct resource singleton construction.

- [ ] **Step 1: Write failing static/documentation assertions**

~~~python
def test_source_contains_no_historical_operational_secret_or_default_admin() -> None:
    source = "\n".join(Path(path).read_text(encoding="utf-8") for path in SOURCE_FILES)
    assert "change-me-in-production" not in source
    assert "admin123456" not in source
    assert "local-codeagent-confirmation-secret" not in source


def test_api_reference_documents_the_only_error_envelope() -> None:
    document = Path("docs/api-reference.md").read_text(encoding="utf-8")
    assert '"error"' in document
    assert "X-Trace-ID" in document
    assert '"detail"' not in document
~~~

- [ ] **Step 2: Run tests to verify RED**

Run: python -m pytest tests/test_source_hygiene.py tests/test_console_progress_page.py -q

Expected: FAIL until hardcoded defaults are gone and the new runtime/error contract is documented.

- [ ] **Step 3: Update written contracts and build the console**

Document every error code introduced in Task 5, JSON response shape, secure local bootstrap requirements, policy readiness behavior, and intentional breaking change from detail. Update console presentation assertions only for actual copy/behavior changes. Build the static bundle from source rather than editing generated assets manually.

~~~powershell
npm.cmd --prefix frontend/console run build
~~~

- [ ] **Step 4: Run documentation, source and frontend checks**

Run: python -m pytest tests/test_source_hygiene.py tests/test_console_progress_page.py tests/test_codeagent_sse.py -q

Run: node --test frontend/console/src/reportAdapter.test.js

Expected: PASS; generated console assets correspond to source and no insecure historical value remains in tracked configuration/source.

- [ ] **Step 5: Commit**

~~~powershell
git add docs/api-reference.md README.md tests/test_source_hygiene.py tests/test_console_progress_page.py frontend/console/src/App.jsx app/static/console
git commit -m "docs: document secure runtime error contract"
~~~

### Task 12: Run full verification and prepare the integration handoff

**Files:**
- Modify only files for which verification exposes a real defect.
- Do not create a production-code workaround solely to satisfy a test.

**Interfaces:**
- Consumes completed Tasks 1-11.
- Produces a clean branch, migration evidence and evidence-backed handoff; it does not merge or push without a separate user request.

- [ ] **Step 1: Run compile, targeted and full backend verification**

~~~powershell
python -m compileall -q app tests alembic
python -m pytest tests/test_runtime_context.py tests/test_retry_policy.py tests/test_api_errors.py tests/test_policy_availability.py tests/test_state_transition_retry.py tests/test_codeagent_query_shape.py tests/test_worker_backoff.py tests/test_codeagent_sse_polling.py -q
python -m pytest -q
~~~

Expected: all commands exit zero; report platform skips and pre-existing dependency deprecation warnings separately from failures.

- [ ] **Step 2: Verify migration graph and reversible upgrade path**

~~~powershell
python -m alembic heads
python -m alembic upgrade head
python -m alembic downgrade -1
python -m alembic upgrade head
~~~

Expected: exactly one head at 20260809_0008; upgrade/downgrade completes without schema errors.

- [ ] **Step 3: Verify secure Compose interpolation and frontend build**

~~~powershell
$env:POSTGRES_PASSWORD = 'test-postgres-password-not-for-production'
$env:JWT_SECRET_KEY = ('j' * 48)
$env:ALERT_WEBHOOK_TOKEN = ('a' * 48)
$env:CODEAGENT_CONFIRMATION_SECRET = ('c' * 48)
$env:GRAFANA_ADMIN_USER = 'grafana-admin'
$env:GRAFANA_ADMIN_PASSWORD = 'test-grafana-password-not-for-production'
docker compose config --quiet
npm.cmd --prefix frontend/console run build
~~~

Expected: Compose validates only with explicit values; Vite build exits zero and updates only tracked static console output.

- [ ] **Step 4: Inspect final change set**

~~~powershell
git status --short
git diff --check main...HEAD
git diff --stat main...HEAD
git log --oneline main..HEAD
~~~

Expected: no whitespace errors, no .env, no user-owned untracked file, and commits correspond to Tasks 1-11.

- [ ] **Step 5: Keep verification outcomes attributable**

If verification exposes a defect, return to the responsible task, add a failing regression test first, and use that task's exact staging list for its next commit. If no defect is found, do not create an empty verification commit. Report exact commands/results and request code review before merge.

## Spec Coverage Review

| Design requirement | Plan tasks |
| --- | --- |
| Remove JWT/default credentials | 4, 11, 12 |
| ContextVar instead of globals | 1, 2, 3 |
| Structured exception logs | 5, 7, 9 |
| Missing policy warning/no fallback | 6 |
| State conflict exponential retry | 1, 7 |
| N+1/merge query concern | 8 |
| Explicit database pool configuration | 2, 4, 12 |
| Worker error exponential retry | 1, 9 |
| SSE polling exponential retry | 1, 10 |
| Unified API errors | 5, 11, 12 |

No design requirement is unassigned. The plan deliberately treats the observed status-count full-row query as the concrete performance defect and adds a list-query count guard, rather than claiming an unobserved ORM N+1.

## Rollback Notes

- Revert implementation commits in reverse order. Keep migration downgrade tested before any deployment.
- The error-envelope change is intentionally breaking; coordinate console and external consumers in the same release window.
- A missing policy remains fail-closed during rollback investigation; restore a known-good policy file rather than reintroducing an in-code permissive fallback.
