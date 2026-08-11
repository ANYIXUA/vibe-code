import ast
from configparser import ConfigParser
import json
from pathlib import Path
import re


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
    ROOT / "alembic.ini",
    ROOT / "docker-compose.yml",
    ROOT / "docker-compose.dev.yml",
]
SECURE_SCAN_TARGETS = tuple(target for target in SCAN_TARGETS if target != ROOT / "tests")
TEXT_SUFFIXES = {".ini", ".py", ".md", ".jsx", ".js", ".css", ".html", ".json", ".yml", ".yaml"}
IGNORED_PARTS = {"__pycache__", "node_modules"}
HISTORICAL_OPERATIONAL_VALUES = (
    "change-me-in-production",
    "admin" + "123456",
    "local-alertmanager-token",
    "local-codeagent-confirmation-secret",
    "POSTGRES_PASSWORD:-codeagent",
    "GRAFANA_ADMIN_USER:-admin",
    "GRAFANA_ADMIN_PASSWORD:-admin",
    "codeagent" + ":" + "codeagent" + "@postgres",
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


def test_alembic_config_has_no_executable_database_default() -> None:
    """Alembic must obtain the validated DSN from env.py, never a tracked fallback."""
    config = ConfigParser()
    config.read(ROOT / "alembic.ini", encoding="utf-8")

    assert config.get("alembic", "sqlalchemy.url") == ""
    assert "codeagent" + ":" + "codeagent" not in (ROOT / "alembic.ini").read_text(
        encoding="utf-8"
    )


def test_api_reference_documents_the_only_error_envelope_and_runtime_controls() -> None:
    """Removing the public fail-closed contract would make safe client operation ambiguous."""
    document = (ROOT / "docs" / "api-reference.md").read_text(encoding="utf-8")

    assert "X-Trace-ID" in document
    canonical_payload = _documented_canonical_error_payload(document)
    assert set(canonical_payload) == {"error"}
    assert "detail" not in canonical_payload
    assert set(canonical_payload["error"]) == {"code", "message", "trace_id"}
    assert "details" in document
    for error_code in _error_codes_from_source():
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
        "ContextVar",
        "bind_runtime",
        "reset",
    ):
        assert required_contract in document


def test_readme_documents_context_bound_runtime_ownership() -> None:
    """Removing request/Worker context cleanup would make connection ownership unsafe."""
    document = (ROOT / "README.md").read_text(encoding="utf-8")

    for required_contract in ("ContextVar", "bind_runtime", "reset", "Worker", "入口"):
        assert required_contract in document


def _documented_canonical_error_payload(document: str) -> dict[str, object]:
    for source in re.findall(r"```json\s*(\{.*?\})\s*```", document, flags=re.DOTALL):
        payload = json.loads(source)
        if "error" in payload:
            return payload
    raise AssertionError("API reference has no canonical error JSON example")


def _error_codes_from_source() -> tuple[str, ...]:
    source = ast.parse((ROOT / "app" / "core" / "errors.py").read_text(encoding="utf-8"))
    for node in source.body:
        if isinstance(node, ast.ClassDef) and node.name == "ErrorCode":
            return tuple(
                str(ast.literal_eval(member.value))
                for member in node.body
                if isinstance(member, ast.Assign)
                and len(member.targets) == 1
                and isinstance(member.targets[0], ast.Name)
            )
    raise AssertionError("ErrorCode enum not found")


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
        self._aliases: dict[str, str] = {}
        self.violations: list[tuple[int, str]] = []

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = node.module or ""
        for imported in node.names:
            local_name = imported.asname or imported.name
            resolved_name = f"{module}.{imported.name}".strip(".")
            if imported.name in self.forbidden_calls:
                self._aliases[local_name] = imported.name
            elif resolved_name.endswith(".Redis"):
                self._aliases[local_name] = "Redis"

    def visit_Import(self, node: ast.Import) -> None:
        for imported in node.names:
            self._aliases[imported.asname or imported.name] = imported.name

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function_signature(node)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for decorator in node.decorator_list:
            self.visit(decorator)
        for base in node.bases:
            self.visit(base)
        for keyword in node.keywords:
            self.visit(keyword.value)
        for statement in node.body:
            self.visit(statement)

    def visit_Call(self, node: ast.Call) -> None:
        called_name = self._called_name(node)
        if called_name in self.forbidden_calls:
            self.violations.append((node.lineno, called_name))
        self.generic_visit(node)

    def _visit_function_signature(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for decorator in node.decorator_list:
            self.visit(decorator)
        for argument in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
            if argument.annotation is not None:
                self.visit(argument.annotation)
        for argument in (node.args.vararg, node.args.kwarg):
            if argument is not None and argument.annotation is not None:
                self.visit(argument.annotation)
        for default in (*node.args.defaults, *node.args.kw_defaults):
            if default is not None:
                self.visit(default)
        if node.returns is not None:
            self.visit(node.returns)

    def _called_name(self, call: ast.Call) -> str | None:
        return self._reference_name(call.func)

    def _reference_name(self, expression: ast.expr) -> str | None:
        if isinstance(expression, ast.Name):
            return self._aliases.get(expression.id, expression.id)
        if isinstance(expression, ast.Attribute):
            parent = self._reference_name(expression.value)
            if parent is None:
                return None
            name = f"{parent}.{expression.attr}"
            if name.endswith(".Redis.from_url"):
                return "Redis.from_url"
            for forbidden_call in self.forbidden_calls:
                if name.endswith(f".{forbidden_call}"):
                    return forbidden_call
            return name
        return None


def _import_time_violations(source: str) -> list[tuple[int, str]]:
    visitor = _ImportTimeConstructionVisitor()
    visitor.visit(ast.parse(source))
    return visitor.violations


def test_import_time_construction_guard_resolves_aliases_and_signature_expressions() -> None:
    """Aliases, decorators, signatures, and class expressions execute before a function body."""
    source = """
from app.core.config import Settings as Config
from app.services.model_gateway import ModelGateway as Gateway
from redis import Redis as RedisClient
from sqlalchemy import create_engine as build_engine

@Config()
def decorated(value: Config(), *items: Config(), option: Config() = build_engine("sqlite://"), **kwargs: Config()) -> Gateway():
    return RedisClient.from_url("redis://inside-a-function")

class Registered(Gateway(), metaclass=Config()):
    resource = RedisClient.from_url("redis://at-import")

    def method(default=Config()):
        return build_engine("sqlite://inside-method")

async def asynchronous(default=Config()):
    return Gateway(Config())

def safe_nested_body():
    return Config()
"""

    violations = _import_time_violations(source)
    names = [name for _, name in violations]

    assert names.count("Settings") >= 7
    assert "create_engine" in names
    assert "ModelGateway" in names
    assert "Redis.from_url" in names
    assert len(violations) == 12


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
