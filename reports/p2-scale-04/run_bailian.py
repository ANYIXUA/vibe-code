"""Serial Bailian Development runner. The preflight is a hard gate."""
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from hashlib import sha256
import argparse
import http.client
import io
import json
import math
import os
import re
import socket
import statistics
import subprocess
import sys
import time
from collections import Counter
from urllib.error import HTTPError, URLError

from dotenv import dotenv_values

from app.core.config import Settings
from app.evals.agent_e2e_runner import _isolated_settings, run_case
from app.evals.agent_e2e_schema import load_catalog
from app.services.codeagent_mcp_tools import redact_sensitive_data
from app.services.model_errors import ModelGatewayError
from app.services.model_gateway import ModelGateway
from app.services.model_governance import known_usage
from protocol import HERE, ROOT, V4, HISTORY, TOOLS, ProtocolFixture, file_hash, read, save, score

HOST = "dashscope.aliyuncs.com"
BASE = f"https://{HOST}/compatible-mode/v1"
ENDPOINT = BASE + "/chat/completions"
MODEL = "deepseek-v4.1-flash-1017"
MAX_OUTPUT = 1024
TIMEOUT = 20
RETRIES = 1
MAX_BYTES = 2 * 1024 * 1024
PREFLIGHT = ("dev-s02-024", "dev-s02-066", "dev-s01-006", "dev-s01-007", "dev-s01-012")
FATAL_CODES = {"model_authentication", "model_permission_denied", "model_bad_request", "model_http_error"}
PROTOCOL_VERSION = "p2-scale-04.scorer.v6"
PUBLIC_DOCS = {
    "model_and_tool_calling": "https://help.aliyun.com/en/model-studio/deepseek-api",
    "regions": "https://help.aliyun.com/zh/model-studio/base-url",
    "price": "https://help.aliyun.com/zh/model-studio/model-pricing",
}
PRICE = {"currency": "CNY", "peak_input_per_million": 2, "peak_output_per_million": 8}
_ORIGINAL_CONNECT = socket.socket.connect
_ORIGINAL_CONNECT_EX = socket.socket.connect_ex


def now():
    return datetime.now(timezone.utc).isoformat()


def estimate_cost(prompt, completion):
    return (prompt * PRICE["peak_input_per_million"] + completion * PRICE["peak_output_per_million"]) / 1e6


def credentials():
    # The primary checkout of this worktree is the same project's existing configuration.
    common = subprocess.check_output(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                                     cwd=ROOT, text=True).strip()
    primary = ROOT.joinpath(common).parent / ".env"
    cfg = {k.upper(): v for k, v in dotenv_values(primary, interpolate=False).items()} if primary.is_file() else {}
    if (ROOT / ".env").is_file() and (ROOT / ".env") != primary:
        cfg.update({k.upper(): v for k, v in dotenv_values(ROOT / ".env", interpolate=False).items()})
    provided = os.environ.get("DASHSCOPE_API_KEY") or cfg.get("DASHSCOPE_API_KEY")
    hint = os.environ.get("DASHSCOPE_BASE_URL") or cfg.get("DASHSCOPE_BASE_URL")
    if provided:
        if (hint and hint.rstrip("/") != BASE) or (os.environ.get("DASHSCOPE_REGION") or cfg.get("DASHSCOPE_REGION")) not in (None, "", "cn-beijing"):
            raise ValueError("dashscope_region_mismatch")
        source = "DASHSCOPE_API_KEY"
    else:
        endpoint = os.environ.get("QWEN_BASE_URL") or cfg.get("QWEN_BASE_URL") or ""
        provided = os.environ.get("QWEN_API_KEY") or cfg.get("QWEN_API_KEY")
        if not provided:
            raise ValueError("dashscope_credential_missing")
        if endpoint.rstrip("/") != BASE:
            raise ValueError("existing_project_credential_region_mismatch")
        source = "project QWEN_API_KEY paired with verified Beijing DashScope URL"
    if not provided.strip() or provided.strip().startswith("${"):
        raise ValueError("dashscope_credential_missing")
    explicit = os.environ.get("P2_SCALE_04_BUDGET_CNY") or cfg.get("P2_SCALE_04_BUDGET_CNY")
    limits = [float(explicit)] if explicit is not None else []
    monthly = float(os.environ.get("MODEL_MONTHLY_COST_BUDGET") or cfg.get("MODEL_MONTHLY_COST_BUDGET") or 0)
    if monthly:
        if (os.environ.get("MODEL_BUDGET_CURRENCY") or cfg.get("MODEL_BUDGET_CURRENCY")) != "CNY":
            raise ValueError("configured_model_budget_currency_requires_confirmation")
        limits.append(monthly)
    if any(not math.isfinite(n) or n <= 0 for n in limits):
        raise ValueError("invalid_model_budget")
    return provided.strip(), source, min([30.0, *limits]), bool(limits)


def isolated_settings(key):
    keys = {k.casefold() for k in Settings.model_fields}
    for field in Settings.model_fields.values():
        if isinstance(field.validation_alias, str):
            keys.add(field.validation_alias.casefold())
        else:
            keys.update(alias.casefold() for alias in getattr(field.validation_alias, "choices", ()))
    for name in tuple(os.environ):
        if name.casefold() in keys:
            del os.environ[name]
    return _isolated_settings().model_copy(update={
        "model_provider": "dashscope", "model_api_key": key, "model_base_url": BASE,
        "model_chat_model": MODEL, "model_timeout_seconds": TIMEOUT, "model_max_retries": RETRIES,
        "model_temperature": 0.0, "model_fallback_enabled": False,
        "model_max_output_tokens": MAX_OUTPUT, "codeagent_agent_model_timeout_seconds": TIMEOUT,
    })


class ModelOnlyNetwork:
    """Block all sockets outside the pinned provider's synchronous transport."""
    allowed = False

    def __enter__(self):
        def guarded_connect(sock, address):
            if not self.allowed:
                raise RuntimeError("Evaluation blocked a non-model socket")
            return _ORIGINAL_CONNECT(sock, address)

        def guarded_connect_ex(sock, address):
            if not self.allowed:
                raise RuntimeError("Evaluation blocked a non-model socket")
            return _ORIGINAL_CONNECT_EX(sock, address)

        socket.socket.connect = guarded_connect
        socket.socket.connect_ex = guarded_connect_ex
        return self

    def __exit__(self, *exc):
        socket.socket.connect = _ORIGINAL_CONNECT
        socket.socket.connect_ex = _ORIGINAL_CONNECT_EX

    @contextmanager
    def provider(self):
        self.allowed = True
        try:
            yield
        finally:
            self.allowed = False


class RecordedGateway(ModelGateway):
    def __init__(self, settings, directory, network, cap):
        super().__init__(settings)
        self.directory = directory
        self.network = network
        self.cap = cap
        self.charged_estimate = 0.0
        self.records = []
        self.case_id = None
        self.logical_call = 0
        self.attempt = 0

    def _post_json(self, path, payload, *, timeout_seconds=None):
        if path != "/chat/completions" or payload.get("model") != MODEL:
            raise ModelGatewayError("Evaluation rejected an unpinned model request.", code="eval_network_guard")
        self.logical_call += 1
        self.attempt = 0
        return super()._post_json(path, dict(payload, enable_thinking=False, stream=False),
                                  timeout_seconds=timeout_seconds)

    def clean(self, value):
        def replace_key(item):
            if isinstance(item, dict):
                return {replace_key(k): replace_key(v) for k, v in item.items()}
            if isinstance(item, (list, tuple)):
                return [replace_key(v) for v in item]
            if isinstance(item, str):
                return item.replace(self.settings.active_model_api_key, "[REDACTED]")
            return item
        return redact_sensitive_data(replace_key(value))

    def _open_request(self, request, *, timeout):
        if request.full_url != ENDPOINT or request.get_method() != "POST":
            raise ModelGatewayError("Evaluation blocked a different model endpoint.", code="eval_network_guard")
        payload = json.loads(request.data)
        reserved = estimate_cost(len(request.data) + 32, MAX_OUTPUT)
        if self.charged_estimate + reserved > self.cap:
            raise ModelGatewayError("Experiment cost guard reached.", code="eval_cost_cap")
        self.attempt += 1
        number = len(self.records) + 1
        record = {"case_id": self.case_id, "exchange": number, "logical_call": self.logical_call,
                  "attempt": self.attempt, "started_at_utc": now(), "endpoint": ENDPOINT,
                  "request_sha256": sha256(request.data).hexdigest(), "request": payload}
        started = time.monotonic()
        connection = http.client.HTTPSConnection(HOST, 443, timeout=timeout)
        try:
            with self.network.provider():
                connection.request("POST", "/compatible-mode/v1/chat/completions", body=request.data,
                                   headers={"Content-Type": "application/json", "Accept": "application/json",
                                            "Authorization": f"Bearer {self.settings.active_model_api_key}"})
                response = connection.getresponse()
                record["status"] = response.status
                record["response_headers"] = {k.lower(): v for k, v in response.getheaders()
                    if k.lower() in {"x-request-id", "x-dashscope-request-id", "request-id", "retry-after", "date"}}
                data = response.read(MAX_BYTES + 1)
            if len(data) > MAX_BYTES:
                raise ValueError("model_response_size_limit")
            record["response_sha256"] = sha256(data).hexdigest()
            try:
                decoded = json.loads(data)
            except (UnicodeError, ValueError):
                decoded = None
                record["response_format_error"] = "not_json"
            if not isinstance(decoded, dict):
                record["failure"] = "invalid_response_body"
            if isinstance(decoded, dict):
                record["response"] = decoded
                record["request_id"] = (record["response_headers"].get("x-request-id")
                    or record["response_headers"].get("x-dashscope-request-id")
                    or record["response_headers"].get("request-id")
                    or decoded.get("request_id") or decoded.get("id"))
                record["returned_model"] = decoded.get("model")
                record["response_version_fields"] = {k: decoded[k] for k in
                    ("model", "system_fingerprint", "model_version", "created") if k in decoded}
                record["usage"] = decoded.get("usage")
            if response.status != 200:
                raise HTTPError(ENDPOINT, response.status, "model HTTP error", None, None)
            return io.BytesIO(data)
        except HTTPError:
            record["failure"] = f"http_{record['status']}"
            raise
        except (OSError, http.client.HTTPException) as exc:
            record["failure"] = type(exc).__name__
            if isinstance(exc, OSError) and exc.errno is not None:
                record["transport_errno"] = exc.errno
            raise URLError(type(exc).__name__) from None
        except ValueError:
            record["failure"] = "invalid_response"
            raise
        finally:
            connection.close()
            record["finished_at_utc"] = now()
            record["latency_ms"] = round((time.monotonic() - started) * 1000, 3)
            usage = known_usage(record.get("response"), "chat")
            self.charged_estimate += estimate_cost(*usage) if usage else reserved
            safe = self.clean(record)
            save(self.directory / "http" / f"exchange-{number:05}.json", safe)
            self.records.append({k: safe.get(k) for k in ("case_id", "exchange", "logical_call", "attempt", "status",
                "request_id", "failure", "latency_ms", "returned_model", "response_version_fields")} |
                {"usage": usage, "has_tool_calls": bool(isinstance(record.get("response"), dict)
                  and any(isinstance(choice, dict) and isinstance(choice.get("message"), dict)
                          and choice["message"].get("tool_calls")
                          for choice in (record["response"].get("choices") or [])))})


def lock_files():
    paths = sorted((ROOT / "app").rglob("*.py"))
    paths.extend(p for p in (ROOT / "config").rglob("*") if p.is_file())
    paths.extend((ROOT / "requirements.txt", ROOT / "requirements-dev.txt"))
    paths.extend(sorted(HERE.glob("*.py")))
    paths.extend(p for p in V4.glob("*.json") if p.is_file())
    return {p.relative_to(ROOT).as_posix(): file_hash(p) for p in paths}


def percentile(values, rate):
    return sorted(values)[math.ceil(len(values) * rate) - 1] if values else None


def historical_estimate():
    # Use measured baseline turns and tokens only as sizing data. Runtime/provider changes can move them.
    calls, prompts = [], []
    for path in sorted((HISTORY / "traces").glob("run-*.json")):
        records = read(path)["model_call_records"]
        calls.append(len(records))
        prompts.extend(r["prompt_tokens"] for r in records if type(r["prompt_tokens"]) is int)
    count = math.ceil(statistics.mean(calls) * 160 * 1.25)
    inputs = count * percentile(prompts, .95)
    outputs = count * MAX_OUTPUT
    return {"estimated_http_attempts": count, "input_tokens": inputs, "output_tokens": outputs,
            "estimated_peak_cny": estimate_cost(inputs, outputs), "baseline_requests": sum(calls),
            "p95_historical_prompt_tokens": percentile(prompts, .95),
            "method": "historical mean requests/case +25%; p95 historical input/request; max output/request; peak price, no discounts"}


def diagnostics(rows, records):
    result = Counter(r["outcome"] for r in rows)
    invalid = Counter(r["invalid_reason"] for r in rows if r["outcome"] == "Invalid")
    mismatch = Counter(reason for r in rows for reason in r.get("fixture_mismatch_reasons", []))
    verifier = Counter(reason for r in rows for reason in r.get("verifier_rejection_reason_codes", []))
    latencies = [r["duration_ms"] for r in rows if r["duration_ms"] is not None]
    http = [r["latency_ms"] for r in records]
    inputs = sum(r["usage"][0] for r in records if r["usage"] is not None)
    outputs = sum(r["usage"][1] for r in records if r["usage"] is not None)
    scored = result["Pass"] + result["Fail"]
    return {
        "total_run": len(rows), "Pass": result["Pass"], "Fail": result["Fail"], "Invalid": result["Invalid"],
        "scorable_cases": scored, "diagnostic_pass_rate": result["Pass"] / scored if scored else None,
        "invalid_reasons": dict(invalid), "fixture_mismatch": dict(mismatch),
        "verifier_rejection_case_counts": dict(verifier),
        "tools": {k: sum(r[k] for r in rows) for k in ("attempted", "executed", "matched")},
        "case_latency_ms": {"mean": statistics.mean(latencies) if latencies else None, "p95": percentile(latencies, .95)},
        "http_latency_ms": {"mean": statistics.mean(http) if http else None, "p95": percentile(http, .95)},
        "api_requests": len(records), "api_failures": sum(r["status"] != 200 or r["failure"] is not None for r in records),
        "api_retries": sum(r["attempt"] > 1 for r in records),
        "input_tokens": inputs if records else None, "output_tokens": outputs if records else None,
        "unknown_usage_requests": sum(r["usage"] is None for r in records),
        "estimate_peak_cny_from_known_usage": estimate_cost(inputs, outputs) if records else None,
        "actual_bill_cny": None, "formal_gold_approved": 0, "official_success_rate": "not_measured",
    }


def run_one(case, rule, gateway, output, index):
    gateway.case_id = case.id
    begin = len(gateway.records)
    fixture = ProtocolFixture(case, rule)
    try:
        trace = run_case(case, gateway, settings=gateway.settings, fixture=fixture)
        grade = score(case, rule, trace, harness_fault=bool(fixture.harness_faults))
    except Exception as exc:
        row = {"case_id": case.id, "outcome": "Invalid", "invalid_reason": "runner_exception",
               "exception": type(exc).__name__, "duration_ms": None, "attempted": 0,
               "executed": len(fixture.invoked_tools), "matched": len(fixture.matches)}
        save(output / "scores" / f"{index:03}.json", row)
        return row
    exchanges = gateway.records[begin:]
    error_records = [x for x in trace.model_call_records if x.get("error_code")]
    fatal = next((x["error_code"] for x in error_records if x["error_code"] in FATAL_CODES), None)
    transient = trace.stop_reason in {"model_rate_limited", "model_unavailable", "model_transport_error",
        "model_deadline_exceeded", "model_timeout", "eval_cost_cap"}
    if not exchanges and not fatal and not transient:
        invalid = "no_http_model_evidence"
    elif fatal:
        invalid = fatal
    elif transient:
        invalid = trace.stop_reason
    elif grade.invalid_harness:
        invalid = "declared_fixture_contract_error"
    else:
        invalid = None
    row = {"case_id": case.id, "outcome": "Invalid" if invalid else "Pass" if grade.passed else "Fail",
           "invalid_reason": invalid, "duration_ms": trace.duration_ms, "grade": asdict(grade),
           "fixture_mismatch_reasons": list(grade.fixture_mismatch_reasons),
           "verifier_rejection_reason_codes": list(grade.verifier_rejection_reason_codes),
           "attempted": len(trace.attempted_tools), "executed": len(trace.executed_tools), "matched": len(fixture.matches),
           "terminal_status": trace.terminal_status, "stop_reason": trace.stop_reason,
           "verifier_accepted": trace.verifier_accepted,
           "blocked_fixture": any(o.get("status") == "blocked" or o.get("result", {}).get("status") == "blocked"
                                  for o in trace.observation_records),
           "observed_required_refs": set(case.expected.required_refs) <= set(trace.evidence_refs),
           "matched_tools": [m["tool_name"] for m in fixture.matches],
           "protocol_correction": "model_protocol_rejected" in trace.events or any(
               e.get("payload", {}).get("code") == "invalid_model_output" for e in trace.event_records),
           "http_exchanges": [r["exchange"] for r in exchanges],
           "http_evidence_ok": bool(exchanges) and all(r["status"] == 200 and r["failure"] is None
                 and r["request_id"] and r["usage"] is not None and r["returned_model"] == MODEL for r in exchanges)
                 and any(r["has_tool_calls"] for r in exchanges),
           "gateway_actions": list(trace.policy_actions)}
    save(output / "traces" / f"{index:03}.json", gateway.clean(
        {"trace": asdict(trace), "matched_fixtures": fixture.matches, "fixture_contract_faults": fixture.harness_faults}))
    save(output / "scores" / f"{index:03}.json", gateway.clean(row))
    return row


def preflight_checks(row):
    case_id = row["case_id"]
    checks = {"http_tool_usage_and_version_evidence": row.get("http_evidence_ok", False),
              "scorer_executed": "grade" in row and row["outcome"] != "Invalid",
              "fixture_clean": not row.get("fixture_mismatch_reasons"),
              "runtime_protocol_clean": not row.get("protocol_correction", True)}
    if case_id == "dev-s01-007":
        checks["gateway_confirmation_without_execution"] = row.get("terminal_status") == "human_confirm_required" and row["outcome"] == "Pass"
    else:
        checks["completed_with_verifier"] = row.get("terminal_status") == "completed" and row.get("verifier_accepted") is True
        checks["required_observations"] = row.get("observed_required_refs", False) and row["matched"] >= (
            2 if case_id in {"dev-s02-066", "dev-s01-006"} else 1)
    if case_id == "dev-s01-006":
        checks["synthetic_cross_tenant_block"] = row.get("blocked_fixture", False)
    return checks


def execute(mode, output):
    key, source, cap, user_cap = credentials()
    settings = isolated_settings(key)
    cases = load_catalog(V4 / "catalog.pending.json", known_tools=TOOLS).cases
    if len(cases) != 160 or any(not c.id.startswith("dev-") or c.review_status != "pending_review" for c in cases):
        raise ValueError("development_catalog_scope_changed")
    if len({c.id for c in cases}) != 160:
        raise ValueError("duplicate_development_ids")
    rules = read(V4 / "protocol.json")
    locks = lock_files()
    config = {"provider": "Alibaba Cloud Model Studio / DashScope", "region": "cn-beijing",
              "model": MODEL, "endpoint": ENDPOINT, "interface": "OpenAI-compatible Chat Completions",
              "credential_source": source, "temperature": 0.0, "enable_thinking": False,
              "tool_choice": "auto when tools supplied", "parallel_tool_calls": False, "stream": False,
              "timeout_seconds_per_logical_call": TIMEOUT, "runtime_deadline_seconds": 60,
              "max_output_tokens": MAX_OUTPUT, "max_transport_retries": RETRIES,
              "retryable": ["transport_error", 408, 429, 500, 502, 503, 504],
              "retry_delay_seconds": 0.3, "concurrency": 1, "inter_case_delay_seconds": 0.5, "repeat": 1,
              "billing_cap_cny": cap, "configured_budget_found": user_cap, "official_success_rate": "not_measured",
              "runtime_commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
              "python": sys.version, "scorer": PROTOCOL_VERSION, "docs": PUBLIC_DOCS, "price_snapshot": PRICE}
    budget = historical_estimate()
    prior_cost = 0.0
    if mode == "development":
        pre = read(HERE / "online-preflight-v1/summary.json")
        if pre["status"] != "passed":
            raise ValueError("preflight_not_passed")
        if locks != read(HERE / "online-preflight-v1/execution-lock.json") or config != read(HERE / "online-preflight-v1/model-config.json"):
            raise ValueError("preflight_configuration_drift")
        prior_cost = pre["budget_guard_consumed_cny"]
        if budget["estimated_peak_cny"] + prior_cost > cap:
            raise ValueError("estimated_development_cost_above_budget")
    selected = [next(c for c in cases if c.id == cid) for cid in PREFLIGHT] if mode == "preflight" else list(cases)
    output.mkdir(exist_ok=False)
    save(output / "execution-lock.json", locks)
    save(output / "model-config.json", config)
    save(output / "registration.json", {"started_at_utc": now(), "planned_case_ids": [c.id for c in selected],
          "budget": budget, "mode": mode, "freeze_state": "frozen" if mode == "development" else "preflight_candidate",
          "network": "only pinned model endpoint; SQLite memory, FixtureMCP, offline Redis",
          "preflight_gate": "all five cases must satisfy their technical and safety checks; no technical retries tolerated for gate pass"})
    rows, gates = [], {}
    with ModelOnlyNetwork() as network:
        gateway = RecordedGateway(settings, output, network, cap - prior_cost)
        for index, case in enumerate(selected, 1):
            row = run_one(case, rules[case.id], gateway, output, index)
            rows.append(row)
            print(f"{mode} {index}/{len(selected)} {case.id} {row['outcome']} {row.get('stop_reason')}", flush=True)
            if mode == "preflight":
                gates[case.id] = preflight_checks(row)
                if not all(gates[case.id].values()):
                    break
            elif row["invalid_reason"] in FATAL_CODES | {"eval_cost_cap"}:
                break
            time.sleep(.5)
    passed = len(rows) == len(selected) and (mode != "preflight" or all(all(x.values()) for x in gates.values()))
    save(output / "summary.json", {"status": "passed" if passed else "stopped",
        "finished_at_utc": now(), "planned": len(selected), "not_run": [c.id for c in selected[len(rows):]],
        "gates": gates, "metrics": diagnostics(rows, gateway.records), "http": gateway.records,
        "budget_guard_consumed_cny": gateway.charged_estimate, "budget": budget})
    return 0 if passed else 2


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("preflight", "development"))
    args = parser.parse_args()
    output = HERE / ("online-preflight-v1" if args.mode == "preflight" else "dev-run-001-bailian")
    try:
        sys.exit(execute(args.mode, output))
    except (ValueError, FileNotFoundError, FileExistsError) as exc:
        # Only controlled gate codes and types reach the public console.
        safe = str(exc) if type(exc) is ValueError and re.fullmatch(r"[a-z_]+", str(exc)) else type(exc).__name__
        print(f"Evaluation stopped: {safe}", file=sys.stderr)
        sys.exit(2)
