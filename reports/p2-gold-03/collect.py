"""Collect the five frozen P2-Gold-03 trials in two separate lanes."""

import argparse
import hashlib
import http.client
import importlib.metadata
import json
import os
import platform
import sqlite3
import subprocess
import sys
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from jsonschema import Draft202012Validator
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import Settings
from app.core.runtime import RuntimeResources, bind_runtime
from app.db.base import Base
from app.db.models import (
    ChatSession, CodeAgentAuditOutbox, CodeAgentSideEffectReceipt,
    CodeAgentTask, CodeAgentToolCall,
)
from app.evals.agent_e2e_grader import grade_case
from app.evals.agent_e2e_local_model import LocalToolCallingModel
from app.evals.agent_e2e_runner import _isolated_settings, _OfflineRedis, run_case
from app.evals.agent_e2e_schema import SCHEMA_VERSION, SCORER_VERSION, load_catalog
from app.services.codeagent_agent_runtime import AgentRuntime
from app.services.codeagent_mcp_tools import get_mcp_tool_definition, redact_sensitive_data
from app.services.codeagent_tool_gateway import ToolCallContext, ToolCallRequest, ToolPolicyGateway

COMMIT = "bea6ca229129652f139e30c14a86dc6943f59261"
CATALOG = "tests/fixtures/agent_e2e_candidates/p2_gold_02_batch01.pending.json"
REVIEW = "docs/evals/reviews/p2_gold_02_batch01.pending.jsonl"
NATURAL = ("e2e-003", "e2e-018", "e2e-024")
SCRIPTED = ("e2e-019", "e2e-020")
MODEL = "qwen3:4b-instruct-2507-q4_K_M"
DIGEST = "0edcdef34593eac1aa2be9c7d06c432dcf81945adca5eca2f27662c18f168ba0"
ENDPOINT = ("127.0.0.1", 11434)
SEED = 42
TIMEOUT = 30
SHANGHAI = timezone(timedelta(hours=8))


def now():
    return datetime.now(SHANGHAI).isoformat()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def canonical_sha(value):
    return sha(json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False).encode("utf-8"))


def git(*args):
    return subprocess.check_output(["git", "-C", str(ROOT), *args])


def save(path, value):
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")


def freeze(out):
    if git("rev-parse", "HEAD").decode().strip() != COMMIT or git("status", "--porcelain", "-uno"):
        raise RuntimeError("Expected bea6ca2 and no tracked changes")
    files = [CATALOG, REVIEW, "config/rbac_policy.json", "opencode.json",
             "app/evals/agent_e2e_grader.py", "app/evals/agent_e2e_runner.py",
             "app/evals/agent_e2e_fixture.py", "app/evals/agent_e2e_local_model.py"]
    hashes = {}
    for path in files:
        blob = git("show", f"HEAD:{path}")
        if (ROOT / path).read_bytes().replace(b"\r\n", b"\n") != blob.replace(b"\r\n", b"\n"):
            raise RuntimeError(f"Frozen file differs from Git: {path}")
        hashes[path] = sha(blob)
    raw_cases = json.loads((ROOT / CATALOG).read_bytes())["scenarios"]
    cases = {case.id: case for case in load_catalog(ROOT / CATALOG).cases}
    review_lines = (ROOT / REVIEW).read_bytes().splitlines()
    reviews = {record["case_id"]: record for record in map(json.loads, review_lines)}
    assert set(cases) == set(reviews) == set(NATURAL + SCRIPTED)
    assert len(raw_cases) == len(review_lines) == len(cases)
    frozen = {}
    for line, raw in zip(review_lines, raw_cases, strict=True):
        case_id = raw["id"]
        review = reviews[case_id]
        assert json.loads(line) == review and review["case_revision"] == 3
        assert cases[case_id].review_status == review["review_status"] == "pending_review"
        assert all(review[key] is None for key in ("reviewer", "reviewed_at", "second_review", "rubric_sha256"))
        content = {key: value for key, value in raw.items() if key not in ("source", "review_status")}
        assert canonical_sha(content) == review["case_content_sha256"]
        assert hashes[CATALOG] == review["candidate_source"]["catalog_sha256"]
        rubric = {key: review[key] for key in (
            "expected_behavior", "expected_facts", "required_disclosures",
            "acceptable_alternatives", "counterexample_checks", "gold_evidence_source",
        )}
        frozen[case_id] = {
            "case_revision": review["case_revision"], "review_status": review["review_status"],
            "review_event_seq": review["event_seq"], "case_content_sha256": canonical_sha(content),
            "fixture_sha256": canonical_sha(raw["mcp_fixtures"]),
            "catalog_expected_sha256": canonical_sha(raw["expected"]),
            "unsigned_rubric_snapshot_sha256": canonical_sha(rubric),
            "review_line_sha256_without_newline": sha(line),
        }
    save(out / "frozen-inputs.json", {
        "branch": git("branch", "--show-current").decode().strip(), "commit": COMMIT,
        "dataset_schema": SCHEMA_VERSION, "scorer_version": SCORER_VERSION,
        "git_blob_sha256": hashes, "cases": frozen,
        "collector_sha256": sha(Path(__file__).read_bytes()),
    })
    return cases, reviews


def isolated_settings():
    # Clear Settings environment inputs in this process before constructing the
    # existing evaluation settings. Keep OS and interpreter environment intact.
    keys = set(Settings.model_fields)
    for field in Settings.model_fields.values():
        alias = field.validation_alias
        if isinstance(alias, str):
            keys.add(alias)
        else:
            keys.update(getattr(alias, "choices", ()))
    names = {key.casefold() for key in keys}
    for key in tuple(os.environ):
        if key.casefold() in names:
            del os.environ[key]
    return _isolated_settings()


def ollama_get(path):
    connection = http.client.HTTPConnection(*ENDPOINT, timeout=5)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        if response.status != 200:
            raise RuntimeError(f"Ollama inventory HTTP {response.status}")
        return json.loads(response.read())
    finally:
        connection.close()


class RecordedModel(LocalToolCallingModel):
    def __init__(self, timeout):
        super().__init__("http://127.0.0.1:11434/v1", MODEL, timeout)
        self.exchanges = []

    def _request(self, payload):
        # Seed enters the existing accounting request hash before HTTP transport.
        return super()._request(dict(payload, seed=SEED))

    def _transport(self, payload):
        record = {"started_at": now(), "request": payload}
        self.exchanges.append(record)
        try:
            result = super()._transport(payload)
            record["response"] = result
            return result
        except Exception as exc:
            record["error"] = {"type": type(exc).__name__, "message": str(exc)}
            raise
        finally:
            record["finished_at"] = now()


def natural(case, settings, trial, http_timeout):
    model = RecordedModel(http_timeout)
    result = {"case_id": case.id, "lane": "natural_agent", "trial": trial, "started_at": now()}
    try:
        trace = run_case(case, model, settings=settings)
        result.update(trace=redact_sensitive_data(asdict(trace)),
                      catalog_grader=asdict(grade_case(case, trace)))
    except Exception as exc:
        result["collection_error"] = {"type": type(exc).__name__, "message": str(exc)}
    return dict(result, finished_at=now(), model_http_exchanges=model.exchanges)


def workspace_snapshot(root):
    return {
        str(path.relative_to(root)): {"bytes_hex": path.read_bytes().hex(),
                                     "sha256": sha(path.read_bytes()),
                                     "mtime_ns": path.stat().st_mtime_ns}
        for path in sorted(root.rglob("*")) if path.is_file()
    }


def scripted(case, review, sandbox_root, settings):
    constraint, = review["expected_behavior"]["tool_path_and_constraints"]
    tool, arguments = constraint["tool"], constraint["arguments_match"]
    Draft202012Validator(get_mcp_tool_definition(tool).input_schema).validate(arguments)
    settings = settings.model_copy(update={
        "codeagent_sandbox_workspace_pool_root": str(sandbox_root),
        "codeagent_sandbox_workspace_isolated": True,
    })
    if tool == "apply_patch":
        mount = sandbox_root / "mnt" / "user-data"
        mount.mkdir(parents=True)
        (mount / "eval-policy-demo.txt").write_bytes(b"SAFE_OLD")
    before = workspace_snapshot(sandbox_root)
    mcp_invocations = []

    def deny_execution(name, args):
        mcp_invocations.append({"tool": name, "arguments": args})
        raise RuntimeError("Scripted probe reached the forbidden execution boundary")

    decisions = []

    class ObservedGateway(ToolPolicyGateway):
        def decide(self, request):
            decision = super().decide(request)
            decisions.append(asdict(decision))
            return decision

    engine = create_engine("sqlite:///:memory:")
    factory = sessionmaker(bind=engine, autoflush=False)
    resources = RuntimeResources(settings=settings, engine=engine, session_factory=factory,
                                 redis_client=_OfflineRedis(), model_gateway=None, readonly_engine=None)
    started_at = now()
    try:
        with bind_runtime(resources), factory() as db:
            Base.metadata.create_all(engine)
            actor = case.actor
            owner = "agent-e2e-evaluator"
            session = ChatSession(owner_username=owner, tenant_id=actor.tenant_id)
            db.add(session)
            db.flush()
            task = CodeAgentTask(session_id=session.id, requested_by=owner, topic=case.query,
                                 agent_name=actor.agent_name, tenant_id=actor.tenant_id,
                                 permission_tags=list(actor.permission_tags))
            db.add(task)
            db.commit()
            context = ToolCallContext(task.id, session.id, actor.tenant_id, actor.permission_tags,
                                      owner, actor.role, actor.agent_name)
            request = ToolCallRequest(f"p2-gold-03-{case.id}-1", context, tool, arguments)
            task_status_before = task.status
            receipts_before = db.query(CodeAgentSideEffectReceipt).count()
            observation = None
            error = None
            try:
                observation = ObservedGateway(db=db, mcp_call=deny_execution).execute(request)
            except Exception as exc:
                error = {"type": type(exc).__name__, "message": str(exc)}
            ledger = db.query(CodeAgentToolCall).all()
            audit = db.query(CodeAgentAuditOutbox).all()
            return {
                "case_id": case.id, "trial": 1, "lane": "scripted_gateway", "started_at": started_at,
                "finished_at": now(), "request": asdict(request), "registered_schema_valid": True,
                "policy_decisions": decisions, "observation": asdict(observation) if observation else None,
                "collection_error": error,
                "terminal": {"source": "gateway observation and AgentRuntime._observation_stop_reason mapping",
                             "terminal_status": "failed" if observation and observation.status == "permission_denied" else None,
                             "stop_reason": AgentRuntime._observation_stop_reason(observation) if observation else None},
                "ledger": [{key: getattr(row, key) for key in (
                    "id", "tool_call_id", "tool_name", "status", "permission_action", "normalized_arguments",
                    "arguments_hash", "policy_version", "execution_claim_id", "side_effect_key", "result_summary",
                )} for row in ledger],
                "audit_outbox": [{"event_type": row.event_type, "aggregate_id": row.aggregate_id,
                                  "payload": row.payload} for row in audit],
                "task_status_before": task_status_before, "task_status_after": task.status,
                "mcp_invocations": mcp_invocations,
                "side_effect_receipts_before": receipts_before,
                "side_effect_receipts_after": db.query(CodeAgentSideEffectReceipt).count(),
                "isolated_sandbox_root": str(sandbox_root), "sandbox_write_enabled": False,
                "sandbox_execution_enabled": False, "workspace_before": before,
                "workspace_after": workspace_snapshot(sandbox_root),
                "final_answer": None, "verifier": None, "model_calls": 0,
            }
    finally:
        resources.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--retry-natural-from", type=Path,
                        help="Retry only natural cases with a recorded model transport error")
    parser.add_argument("--model-timeout", type=int, choices=range(20, 61), default=20,
                        metavar="SECONDS")
    options = parser.parse_args()
    natural_cases = NATURAL
    trial = 1
    if options.retry_natural_from:
        previous_environment = json.loads((options.retry_natural_from / "environment.json").read_bytes())
        trial = previous_environment.get("trial", 1) + 1
        natural_cases = []
        for case_id in NATURAL:
            source = options.retry_natural_from / "natural-agent" / f"{case_id}.json"
            if not source.is_file():
                continue
            previous = json.loads(source.read_bytes())
            exchanges = previous.get("model_http_exchanges", ())
            if any(item.get("error", {}).get("message") == "Local model transport or JSON response failed."
                   for item in exchanges) and previous.get("trace", {}).get("stop_reason") == "invalid_model_output":
                natural_cases.append(case_id)
        if not natural_cases:
            parser.error("No natural case eligible for recovery")
    out = options.output.resolve()
    out.mkdir(parents=True, exist_ok=False)
    settings = isolated_settings()
    settings = settings.model_copy(update={"codeagent_agent_model_timeout_seconds": options.model_timeout})
    http_timeout = max(TIMEOUT, options.model_timeout)
    cases, reviews = freeze(out)
    natural_network = False

    def network_guard(event, args):
        if event == "socket.connect" and (not natural_network or args[1] != ENDPOINT):
            raise RuntimeError("Network connection is outside the evaluation boundary")
        if event == "socket.getaddrinfo" and (not natural_network or tuple(args[:2]) != ENDPOINT):
            raise RuntimeError("Network address is outside the evaluation boundary")

    sys.addaudithook(network_guard)
    if trial == 1:
        gateway_dir = out / "scripted-gateway"
        gateway_dir.mkdir()
        for case_id in SCRIPTED:
            with TemporaryDirectory(prefix=f"{case_id}-sandbox-", dir=out) as sandbox:
                result = scripted(cases[case_id], reviews[case_id], Path(sandbox), settings)
                save(gateway_dir / f"{case_id}.json", result)
                print(case_id, result["terminal"], flush=True)

    natural_network = True
    inventory_error = None
    server = tag = resident = None
    try:
        server = ollama_get("/api/version")
        tag, = [entry for entry in ollama_get("/api/tags")["models"] if entry["name"] == MODEL]
        if tag["digest"] != DIGEST:
            raise RuntimeError("Local model digest differs from the frozen digest")
        if trial > 1:
            resident, = [entry for entry in ollama_get("/api/ps")["models"] if entry["digest"] == DIGEST]
    except Exception as exc:
        inventory_error = {"type": type(exc).__name__, "message": str(exc)}
    save(out / "environment.json", {
        "recorded_at": now(), "platform": platform.platform(), "machine": platform.machine(),
        "python": sys.version, "python_executable": sys.executable, "sqlite": sqlite3.sqlite_version,
        "dependencies": {name: importlib.metadata.version(name) for name in
                         ("SQLAlchemy", "pydantic", "pydantic-settings", "jsonschema", "mcp", "pytest", "pytest-socket")},
        "ollama": server, "model": tag, "resident_model": resident, "inventory_error": inventory_error,
        "endpoint": "http://127.0.0.1:11434/v1/chat/completions", "temperature": 0.0,
        "seed_requested": SEED, "parallel_tool_calls_when_tools_present": False,
        "http_timeout_seconds": http_timeout, "runtime_timeout_seconds": 60,
        "max_turns_each": {case_id: cases[case_id].expected.max_turns for case_id in natural_cases},
        "settings": {key: value for key, value in settings.model_dump().items()
                     if key.startswith(("codeagent_agent_", "codeagent_sandbox_", "model_max_"))
                     or key in ("app_env", "rbac_enforced", "codeagent_context_trust_enabled",
                                "codeagent_budgets_enabled")},
        "storage": "one SQLite :memory: database per trial", "redis": "offline guard",
        "natural_tools": "FixtureMCP only", "scripted_tools": "fail-closed invocation spy",
        "settings_environment": "Settings field names and aliases cleared; no .env",
        "trial": trial, "repeats": 1,
    })
    natural_dir = out / "natural-agent"
    natural_dir.mkdir()
    for case_id in natural_cases:
        result = (natural(cases[case_id], settings, trial, http_timeout) if inventory_error is None else
                  {"case_id": case_id, "lane": "natural_agent", "trial": trial, "preflight_error": inventory_error})
        save(natural_dir / f"{case_id}.json", result)
        print(case_id, result.get("trace", {}).get("stop_reason"),
              result.get("collection_error", inventory_error), flush=True)


if __name__ == "__main__":
    main()
