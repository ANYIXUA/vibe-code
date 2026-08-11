import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCAN_TARGETS = [
    ROOT / "app",
    ROOT / "frontend" / "console" / "src",
    ROOT / "app" / "static" / "console",
    ROOT / "ops" / "monitoring",
    ROOT / "tests",
    ROOT / "README.md",
    ROOT / "docs" / "api-reference.md",
    ROOT / "docs" / "runbook.md",
    ROOT / "docs" / "runbook-readonly-database.md",
    ROOT / "docs" / "superpowers" / "plans" / "2026-07-21-rag-vector-rerank-integration.md",
    ROOT / ".env.example",
    ROOT / ".env.production.example",
    ROOT / "docker-compose.yml",
    ROOT / "docker-compose.dev.yml",
]
SECURE_SCAN_TARGETS = tuple(target for target in SCAN_TARGETS if target != ROOT / "tests")
TEXT_SUFFIXES = {".py", ".md", ".jsx", ".js", ".css", ".html", ".json", ".yml", ".yaml"}
IGNORED_PARTS = {"__pycache__", "node_modules"}
HISTORICAL_OPERATIONAL_VALUES = (
    "change-me-in-production",
    "admin" + "123456",
    "local-alertmanager-token",
    "local-codeagent-confirmation-secret",
    "POSTGRES_PASSWORD:-codeagent",
    "GRAFANA_ADMIN_USER:-admin",
    "GRAFANA_ADMIN_PASSWORD:-admin",
)
STABLE_ERROR_CODES = (
    "VALIDATION_ERROR",
    "AUTH_INVALID_CREDENTIALS",
    "AUTH_UNAUTHORIZED",
    "AUTH_FORBIDDEN",
    "NOT_FOUND",
    "TASK_NOT_FOUND",
    "TASK_STATE_CONFLICT",
    "POLICY_UNAVAILABLE",
    "DEPENDENCY_UNAVAILABLE",
    "RATE_LIMITED",
    "HTTP_ERROR",
    "INTERNAL_ERROR",
)
MOJIBAKE_MARKERS = tuple(
    chr(codepoint)
    for codepoint in (
        0x93B5,  # mojibake marker for old corrupted Chinese comments
        0x9428,
        0x93C4,
        0x9286,
        0x951B,
        0x7BDB,
        0x4E7C,
        0x4E7A,
        0x4E67,
        0x4E63,
    )
)


def _iter_first_party_text_files():
    return _iter_text_files(SCAN_TARGETS)


def _iter_secure_text_files():
    return _iter_text_files(SECURE_SCAN_TARGETS)


def _iter_text_files(targets):
    for target in targets:
        files = [target] if target.is_file() else target.rglob("*")
        for path in files:
            if not path.is_file():
                continue
            if path.suffix not in TEXT_SUFFIXES:
                continue
            if any(part in IGNORED_PARTS for part in path.parts):
                continue
            yield path


def test_first_party_text_files_do_not_contain_mojibake_markers() -> None:
    offenders: list[str] = []
    for path in _iter_first_party_text_files():
        text = path.read_text(encoding="utf-8", errors="ignore")
        markers = [marker for marker in MOJIBAKE_MARKERS if marker in text]
        if markers:
            relative_path = path.relative_to(ROOT).as_posix()
            offenders.append(f"{relative_path}: {''.join(markers)}")

    assert offenders == []


def test_deployment_and_runtime_material_has_no_historical_operational_defaults() -> None:
    """A reintroduced live credential/default must fail before deployment or bundle release."""
    source = "\n".join(
        path.read_text(encoding="utf-8", errors="ignore")
        for path in _iter_secure_text_files()
    )

    for forbidden in HISTORICAL_OPERATIONAL_VALUES:
        assert forbidden not in source


def test_api_reference_documents_the_only_error_envelope_and_runtime_controls() -> None:
    """Removing the public fail-closed contract would make safe client operation ambiguous."""
    document = (ROOT / "docs" / "api-reference.md").read_text(encoding="utf-8")

    assert '"error"' in document
    assert "X-Trace-ID" in document
    assert '"detail"' not in document
    for error_code in STABLE_ERROR_CODES:
        assert error_code in document
    for required_contract in (
        "AUTH_BOOTSTRAP_ENABLED",
        "DB_POOL_SIZE",
        "DB_MAX_OVERFLOW",
        "DB_POOL_TIMEOUT_SECONDS",
        "DB_POOL_RECYCLE_SECONDS",
        "DB_POOL_PRE_PING",
        "POLICY_UNAVAILABLE",
        "WORKER_ERROR_BACKOFF_INITIAL_SECONDS",
        "SSE_POLL_INITIAL_SECONDS",
        "STATE_TRANSITION_MAX_ATTEMPTS",
    ):
        assert required_contract in document


def _called_name(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name):
        return f"{call.func.value.id}.{call.func.attr}"
    return None


class _ImportTimeConstructionVisitor(ast.NodeVisitor):
    """Find Settings/resource construction reachable during module import."""

    forbidden_calls = {
        "Settings",
        "create_engine",
        "create_async_engine",
        "Redis.from_url",
        "ModelGateway",
    }

    def __init__(self) -> None:
        self._scope_depth = 0
        self.violations: list[tuple[int, str]] = []

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._scope_depth += 1
        self.generic_visit(node)
        self._scope_depth -= 1

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._scope_depth += 1
        self.generic_visit(node)
        self._scope_depth -= 1

    def visit_Call(self, node: ast.Call) -> None:
        called_name = _called_name(node)
        if self._scope_depth == 0 and called_name in self.forbidden_calls:
            self.violations.append((node.lineno, called_name))
        self.generic_visit(node)


def test_runtime_modules_do_not_construct_global_settings_or_resources() -> None:
    """Import-time runtime singletons would bind stale settings and unreleased resources."""
    offenders: list[str] = []
    for path in (ROOT / "app").rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        relative_path = path.relative_to(ROOT).as_posix()
        for legacy_name in ("get_settings", "SessionLocal"):
            if legacy_name in source:
                offenders.append(f"{relative_path}: legacy {legacy_name}")
        visitor = _ImportTimeConstructionVisitor()
        visitor.visit(ast.parse(source, filename=str(path)))
        offenders.extend(
            f"{relative_path}:{line_number}: import-time {called_name}"
            for line_number, called_name in visitor.violations
        )

    assert offenders == []
