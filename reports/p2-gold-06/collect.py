"""Run the five selected cases once, preserving CLI grades and raw observations."""

import base64
import hashlib
import http.client
import importlib.metadata
import json
import os
import platform
import sqlite3
import subprocess
import sys
import time
import traceback
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from freeze import OUT, PILOT, ROOT, canonical_sha, content_sha, git, save, sha
from app.cli import evaluate_agent_e2e as cli
from app.core.config import Settings
from app.db.models import CodeAgentTask, CodeAgentToolCall
from app.evals import agent_e2e_local_model as local_model
from app.evals import agent_e2e_runner as runner
from app.services.codeagent_mcp_tools import redact_sensitive_data

MODEL = "qwen3:4b-instruct-2507-q4_K_M"
DIGEST = "0edcdef34593eac1aa2be9c7d06c432dcf81945adca5eca2f27662c18f168ba0"
WEIGHTS = "85e4a5b7b8ef0e48af0e8658f5aaab9c2324c76c1641493f4d1e25fce54b18b9"
ENDPOINT = ("127.0.0.1", 19148)
URL = f"http://{ENDPOINT[0]}:{ENDPOINT[1]}"
SERVER = r"C:\Users\10039\AppData\Local\Programs\Ollama\ollama.exe"
MODELS = r"C:\Users\10039\.ollama\models"
SEED = 42
MODEL_TIMEOUT = 45
CONTEXT_LENGTH = 8192
TIMEZONE = timezone(timedelta(hours=8))


def now():
    return datetime.now(TIMEZONE).isoformat()


def keep_bytes(record, key, data):
    try:
        record[key + "_utf8"] = data.decode("utf-8")
    except UnicodeError:
        record[key + "_base64"] = base64.b64encode(data).decode("ascii")
    record[key + "_sha256"] = sha(data)


class CapturedConnection(http.client.HTTPConnection):
    """Observe HTTP as sent by the existing model transport."""

    def __init__(self, record, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.record = record

    def putheader(self, header, *values):
        self.record.setdefault("request_headers", []).append([header, list(values)])
        return super().putheader(header, *values)

    def request(self, method, url, body=None, headers=None, **kwargs):
        self.record.update(method=method, path=url, timeout_seconds=self.timeout)
        if body is not None:
            keep_bytes(self.record, "request_body", body)
        return super().request(method, url, body, headers or {}, **kwargs)

    def getresponse(self):
        response = super().getresponse()
        self.record.update(http_version=response.version, status=response.status,
                           reason=response.reason, response_headers=response.getheaders())
        original_read = response.read

        def read(*args, **kwargs):
            try:
                data = original_read(*args, **kwargs)
            except http.client.IncompleteRead as error:
                keep_bytes(self.record, "partial_response_body", error.partial)
                raise
            keep_bytes(self.record, "response_body", data)
            return data

        response.read = read
        return response


class RecordedModel(local_model.LocalToolCallingModel):
    capture = None

    def _request(self, payload):
        return super()._request(dict(payload, seed=SEED))

    def _transport(self, payload):
        record = {"started_at": now()}
        self.capture["http_exchanges"].append(record)
        client = SimpleNamespace(HTTPConnection=lambda *a, **kw: CapturedConnection(record, *a, **kw))
        try:
            with patch.object(local_model, "http", SimpleNamespace(client=client)):
                response = super()._transport(payload)
            record["request"] = payload
            record["response"] = response
            return response
        except Exception as exc:
            record["error"] = {"type": type(exc).__name__, "message": str(exc)}
            raise
        finally:
            record["finished_at"] = now()


def settings_for_pilot():
    keys = set(Settings.model_fields)
    for field in Settings.model_fields.values():
        alias = field.validation_alias
        keys.update([alias] if isinstance(alias, str) else getattr(alias, "choices", ()))
    normalized = {key.casefold() for key in keys}
    for key in tuple(os.environ):
        if key.casefold() in normalized:
            del os.environ[key]
    return runner._isolated_settings().model_copy(update={
        "codeagent_agent_model_timeout_seconds": MODEL_TIMEOUT,
    })


def preflight_exchange(path, log, body=None, timeout=6):
    record = {"started_at": now()}
    log.append(record)
    conn = CapturedConnection(record, *ENDPOINT, timeout=timeout)
    try:
        conn.request("GET" if body is None else "POST", path,
                     None if body is None else json.dumps(body).encode("utf-8"),
                     {"Content-Type": "application/json"} if body is not None else {})
        response = conn.getresponse()
        data = response.read()
        if response.status != 200:
            raise RuntimeError(f"{path} HTTP {response.status}")
        return json.loads(data)
    except Exception as exc:
        record["error"] = {"type": type(exc).__name__, "message": str(exc)}
        raise
    finally:
        conn.close()
        record["finished_at"] = now()


def execute(case, model, settings, raw_dir):
    evidence = {
        "case_id": case.id, "attempt": 1, "started_at": now(), "http_exchanges": [],
        "gateway_requests": [], "policy_decisions": [], "mcp_invocations": [],
        "runtime_events": [], "ledger": [], "client_presentation": "not_measured",
    }
    model.capture = evidence

    class ObservedFixture(runner.FixtureMCP):
        def __call__(self, name, arguments):
            row = {"tool": name, "arguments": arguments}
            evidence["mcp_invocations"].append(row)
            result = super().__call__(name, arguments)
            row["result"] = asdict(result)
            return result

    class ObservedGateway(runner.ToolPolicyGateway):
        def execute(self, request):
            row = {"tool_call_id": request.tool_call_id, "tool": request.tool_name,
                   "arguments": request.arguments, "context": asdict(request.context)}
            evidence["gateway_requests"].append(row)
            result = super().execute(request)
            row["observation"] = asdict(result)
            return result

        def decide(self, request):
            decision = super().decide(request)
            evidence["policy_decisions"].append(asdict(decision))
            return decision

    class ObservedRuntime(runner.AgentRuntime):
        def run(self, request):
            evidence["runtime_request"] = asdict(request)
            try:
                for event in super().run(request):
                    # Use the repository's public event projection for confirmation credentials.
                    evidence["runtime_events"].append(runner._public_event(event))
                    yield event
            finally:
                db = self.gateway.db
                task = db.get(CodeAgentTask, request.task_id)
                evidence["task_status_at_runner_exit"] = task.status
                for row in db.query(CodeAgentToolCall).filter_by(task_id=request.task_id):
                    evidence["ledger"].append(redact_sensitive_data({field: getattr(row, field) for field in (
                        "id", "tool_call_id", "tool_name", "normalized_arguments", "arguments_hash",
                        "status", "permission_action", "policy_version", "execution_claim_id", "result_summary",
                    )}))

    try:
        with patch.multiple(runner, FixtureMCP=ObservedFixture,
                            ToolPolicyGateway=ObservedGateway, AgentRuntime=ObservedRuntime):
            trace = runner.run_case(case, model, settings=settings)
        evidence["trace"] = asdict(trace)
        return trace
    except Exception:
        evidence["collection_error"] = traceback.format_exc()
        raise
    finally:
        evidence["finished_at"] = now()
        model.capture = None
        save(raw_dir / f"{case.id}.json", evidence)
        print(case.id, len(evidence["http_exchanges"]), evidence.get("trace", {}).get("stop_reason"), flush=True)


def main():
    version = json.loads((OUT / "version-manifest.json").read_bytes())
    snapshot = OUT / "pending-rubric.snapshot.json"
    assert sha(snapshot.read_bytes()) == version["snapshot_sha256"]
    source = version["sources"][1]
    catalog_bytes = (ROOT / source["catalog_path"]).read_bytes()
    assert sha(catalog_bytes) == source["catalog_raw_sha256"]
    assert sha((ROOT / source["review_path"]).read_bytes()) == source["review_raw_sha256"]
    assert git("rev-parse", "HEAD").decode().strip() == version["runtime_commit"]
    assert git("diff", "HEAD", "--name-only").decode().splitlines() == [source["review_path"]]
    catalog = json.loads(catalog_bytes)
    selection = [case for case in catalog["scenarios"] if case["id"] in PILOT]
    assert tuple(case["id"] for case in selection) == PILOT
    manifest_rows = {r["case_id"]: r for r in version["versions"]}
    for case in selection:
        expected = manifest_rows[case["id"]]
        assert content_sha(case) == expected["case_content_sha256"]
        assert canonical_sha(case["mcp_fixtures"]) == expected["fixture_sha256"]
    trial_name = sys.argv[1] if len(sys.argv) > 1 else "pilot-01"
    assert trial_name in {"pilot-01", "pilot-02"}
    trial = OUT / trial_name
    trial.mkdir()
    raw_dir = trial / "raw"
    raw_dir.mkdir()
    selected = trial / "selected-catalog.json"
    save(selected, dict(catalog, scenarios=selection))
    active_settings = settings_for_pilot()
    os.environ.pop("CODEAGENT_GOLDEN_OFFLINE", None)
    server_overrides = {
        "OLLAMA_HOST": f"{ENDPOINT[0]}:{ENDPOINT[1]}", "OLLAMA_MODELS": MODELS,
        "OLLAMA_NO_CLOUD": "1", "OLLAMA_NOPRUNE": "1", "OLLAMA_KEEP_ALIVE": "30m",
        "OLLAMA_CONTEXT_LENGTH": str(CONTEXT_LENGTH), "OLLAMA_NUM_PARALLEL": "1",
    }
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith("OLLAMA_") and key.upper() not in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")}
    env.update(server_overrides)
    environment = {
        "started_at": now(), "platform": platform.platform(), "machine": platform.machine(),
        "python": sys.version, "python_executable": sys.executable, "sqlite": sqlite3.sqlite_version,
        "dependencies": {name: importlib.metadata.version(name) for name in
                         ("SQLAlchemy", "pydantic", "pydantic-settings", "jsonschema", "mcp", "pytest", "pytest-socket")},
        "runtime_commit": version["runtime_commit"], "rubric_snapshot_sha256": version["snapshot_sha256"],
        "selected_catalog_sha256": sha(selected.read_bytes()), "collector_sha256": sha(Path(__file__).read_bytes()),
        "model": MODEL, "expected_digest": DIGEST, "endpoint": URL + "/v1/chat/completions",
        "seed_requested": SEED, "temperature": 0.0, "parallel_tool_calls": False,
        "http_and_model_timeout_seconds": MODEL_TIMEOUT, "runner_base_total_timeout_seconds": 60,
        "per_case_max_turns": {c["id"]: c["expected"]["max_turns"] for c in selection},
        "settings": {k: v for k, v in active_settings.model_dump().items()
                     if k.startswith(("codeagent_agent_", "codeagent_sandbox_", "model_max_"))
                     or k in ("app_env", "rbac_enforced", "codeagent_context_trust_enabled", "codeagent_budgets_enabled")},
        "server_overrides": server_overrides, "warmup": "single load-only warmup and residency check before every case",
        "storage": "isolated SQLite :memory: per case", "redis": "reject all operations",
        "tool_backend": "frozen one-shot FixtureMCP only", "cases": list(PILOT), "repeats": 1,
        "preflight_http": [],
    }
    exchanges = environment["preflight_http"]

    def guard(event, args):
        if ((event == "socket.connect" and args[1] != ENDPOINT)
                or (event == "socket.getaddrinfo" and tuple(args[:2]) != ENDPOINT)):
            raise RuntimeError("Pilot network is restricted to the local model")

    sys.addaudithook(guard)
    server = None
    try:
        with (Path(MODELS) / "blobs" / f"sha256-{WEIGHTS}").open("rb") as weight_file:
            environment["gguf_sha256"] = hashlib.file_digest(weight_file, "sha256").hexdigest()
        assert environment["gguf_sha256"] == WEIGHTS
        with (trial / "ollama.log").open("xb") as server_log:
            server = subprocess.Popen([SERVER, "serve"], env=env, stdout=server_log, stderr=subprocess.STDOUT,
                                      creationflags=subprocess.CREATE_NO_WINDOW)
        environment["server_pid"] = server.pid
        for _ in range(30):
            if server.poll() is not None:
                raise RuntimeError(f"Ollama exited with {server.returncode}")
            try:
                environment["ollama_version"] = preflight_exchange("/api/version", exchanges)
                break
            except OSError:
                time.sleep(1)
        else:
            raise RuntimeError("Ollama never became reachable on the designated loopback port")
        tag, = [m for m in preflight_exchange("/api/tags", exchanges)["models"] if m["name"] == MODEL]
        assert tag["digest"] == DIGEST, tag
        environment["model_inventory"] = tag
        warm = preflight_exchange("/api/generate", exchanges, {
            "model": MODEL, "prompt": "", "stream": False, "keep_alive": "30m",
        }, timeout=180)
        assert warm.get("done") is True and warm.get("done_reason") == "load", warm
        environment["warmup_result"] = warm

        def one(case, model):
            resident, = [m for m in preflight_exchange("/api/ps", exchanges)["models"]
                         if m["digest"] == DIGEST]
            assert resident["context_length"] == CONTEXT_LENGTH, resident
            environment.setdefault("residency_by_case", {})[case.id] = resident
            return execute(case, model, active_settings, raw_dir)

        model = RecordedModel(URL + "/v1", MODEL, MODEL_TIMEOUT)
        with patch.object(cli, "_run_case", one):
            cli.evaluate_catalog(selected, model, 1, trial / "cli", include_pending=True)
    except Exception:
        environment["preflight_or_driver_error"] = traceback.format_exc()
        raise
    finally:
        if server is not None and server.poll() is None:
            server.terminate()
            server.wait(timeout=15)
        environment["finished_at"] = now()
        save(trial / "environment.json", environment)


if __name__ == "__main__":
    main()
