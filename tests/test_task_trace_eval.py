import json
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]


def cli(*args):
    return subprocess.run(
        [sys.executable, "-B", "-m", "trace_eval", *map(str, args)],
        cwd=ROOT, capture_output=True, encoding="utf-8", errors="replace",
    )


def write_rows(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


def event(sequence, name, **payload):
    return {"sequence": sequence, "event": name, "stage": "runtime", "payload": payload}


def trace(task_id, status, events, *, case=None, variant="baseline"):
    return {"case_id": case or task_id, "variant": variant,
            "task": {"task_id": task_id, "status": status}, "events": events}


def run_report(tmp_path, rows, *options):
    source = write_rows(tmp_path / "traces.jsonl", rows)
    output = tmp_path / "output"
    run = cli("report", source, "--out-dir", output, *options)
    assert run.returncode == 0, run.stderr
    return json.loads((output / "report.json").read_text(encoding="utf-8"))


def test_redirected_cli_output_is_readable_utf8(monkeypatch):
    monkeypatch.delenv("PYTHONUTF8", raising=False)
    monkeypatch.delenv("PYTHONIOENCODING", raising=False)
    result = cli("--help")
    assert result.returncode == 0
    assert "任务轨迹采集" in result.stdout


def test_business_retrieval_cannot_index_evaluation_rules():
    from app.services import codeagent_retrieval as retrieval
    from trace_eval import diagnosis

    indexed = retrieval._iter_files(retrieval.CODE_DIRS, (), retrieval.CODE_EXTENSIONS)
    evaluator_sources = set(Path(diagnosis.__file__).parent.glob("*.py"))
    assert evaluator_sources.isdisjoint(indexed)


def test_terminal_causes_have_the_specific_event_and_structured_field(tmp_path):
    timeout = event(2, "tool_call_completed", observation={
        "tool_name": "read_file", "tool_call_id": "call-1", "status": "failed",
        "error_code": "MCP_EXECUTION_FAILED", "result": {"data": {"error_code": "mcp_call_timeout"}},
    })
    rows = [
        trace("timeout", "failed", [event(1, "task_running"), timeout,
              event(3, "attempt_failed", stop_reason="failed"), event(4, "task_failed")]),
        trace("context", "failed", [event(1, "attempt_failed", stop_reason="context_budget_exceeded")]),
        trace("permission", "failed", [event(1, "attempt_failed", stop_reason="permission_denied")]),
        trace("tool", "failed", [event(1, "tool_call_completed", observation={
            "tool_name": "not_registered", "status": "invalid_arguments", "error_code": "UNKNOWN_TOOL"}),
            event(2, "attempt_failed", stop_reason="invalid_arguments")]),
        trace("quota", "failed", [event(1, "attempt_failed", stop_reason="model_task_token_budget_exceeded")]),
        trace("transport", "failed", [event(1, "attempt_failed", stop_reason="model_transport_error",
                                           error="timeout? private free text")]),
    ]
    report = run_report(tmp_path, rows)
    runs = {item["task_id"]: item for item in report["tasks"]}
    assert {key: run["cause"] for key, run in runs.items()} == {
        "timeout": "api_timeout", "context": "context_overflow", "permission": "permission_denied",
        "tool": "tool_misuse", "quota": "budget_limit", "transport": "unknown",
    }
    evidence = runs["timeout"]["evidence"]
    assert (evidence["sequence"], evidence["field"], evidence["value"], evidence["tool"]) == (
        2, "observation.result.data.error_code", "mcp_call_timeout", "read_file")
    assert "private free text" not in json.dumps(report)


def test_recovered_attempt_pause_and_irrelevant_prior_error_are_not_terminal_causes(tmp_path):
    old_attempt = [event(1, "task_running"), event(2, "attempt_failed", stop_reason="model_timeout"),
                   event(3, "task_queued"), event(4, "task_running")]
    rows = [
        trace("recovered", "completed", old_attempt + [event(5, "completed")]),
        trace("later", "failed", old_attempt + [event(5, "attempt_failed", stop_reason="model_transport_error")]),
        trace("waiting", "waiting_confirmation", [event(1, "human_confirm_required")]),
        trace("partial", "completed", [event(1, "answer_generated", partial_result=True), event(2, "completed")]),
        trace("cancel", "cancelled", [event(1, "cancelled")]),
        trace("running", "running", old_attempt),
    ]
    runs = {task["task_id"]: task for task in run_report(tmp_path, rows)["tasks"]}
    assert [(runs[key]["outcome"], runs[key]["cause"]) for key in ("recovered", "later", "waiting", "partial", "cancel", "running")] == [
        ("completed", "none"), ("failed", "unknown"), ("paused", "none"),
        ("partial", "unknown"), ("cancelled", "none"), ("in_progress", "none"),
    ]
    assert any(item["sequence"] == 2 and item["cause"] == "api_timeout" for item in runs["recovered"]["signals"])
    assert runs["recovered"]["goal_met"] is None


def test_case_scope_and_reviews_distinguish_completion_from_delivery(tmp_path):
    cases = write_rows(tmp_path / "cases.jsonl", [{"case_id": "explain", "allowed_tools": []}])
    reviews = write_rows(tmp_path / "reviews.jsonl", [
        {"task_id": "base", "goal_met": False, "expected_cause": "tool_misuse"},
        {"task_id": "new", "goal_met": True, "expected_cause": "none"},
        {"task_id": "off-topic", "goal_met": False, "expected_cause": "goal_mismatch"},
    ])
    rows = [trace("base", "completed", [event(1, "tool_call_started", tool="apply_patch"), event(2, "completed")], case="explain"),
            trace("new", "completed", [event(1, "completed")], case="explain", variant="candidate"),
            trace("off-topic", "completed", [event(1, "completed")]),
            trace("unreviewed", "completed", [event(1, "completed")])]
    report = run_report(tmp_path, rows, "--cases", cases, "--reviews", reviews, "--compare", "baseline", "candidate")
    by_id = {task["task_id"]: task for task in report["tasks"]}
    assert by_id["base"]["cause"] == "tool_misuse"
    assert by_id["off-topic"]["cause"] == "unknown"  # the reference label is never a diagnostic input
    assert report["summary"]["goal_met"] == {"numerator": 1, "denominator": 3}
    assert report["summary"]["attribution_accuracy"] == {"numerator": 2, "denominator": 3}
    assert report["comparison"]["paired"] == 1
    assert report["comparison"]["goal_improved"] == 1
    assert report["comparison"]["baseline_only"] == 2
    assert "apply_patch" in (tmp_path / "output/report.md").read_text(encoding="utf-8")


def test_sparse_trace_duplicates_unknown_and_conflicting_ids(tmp_path):
    terminal = event(3, "attempt_failed", stop_reason="model_timeout")
    record = trace("sparse", "failed", [terminal, terminal])
    task = run_report(tmp_path, [record])["tasks"][0]
    assert task["gaps"] == [[1, 2]]
    assert len(task["timeline"]) == 1
    assert task["cause"] == "api_timeout"
    for invalid in (
        trace("sparse", "failed", [terminal, event(3, "completed")]),
        trace("sparse", "failed", [dict(terminal, task_id="different")]),
    ):
        src = write_rows(tmp_path / "invalid.jsonl", [invalid])
        result = cli("report", src, "--out-dir", tmp_path / "never-written")
        assert result.returncode != 0
        assert not (tmp_path / "never-written/report.json").exists()


def test_stale_timeout_does_not_explain_unrelated_failure_in_same_attempt(tmp_path):
    rows = [trace("stale", "failed", [
        event(1, "tool_call_completed", observation={"status": "failed", "error_code": "mcp_call_timeout"}),
        event(2, "tool_call_completed", observation={"status": "success"}),
        event(3, "attempt_failed", stop_reason="model_transport_error")])]
    run = run_report(tmp_path, rows)["tasks"][0]
    assert run["cause"] == "unknown"


def test_collect_reads_authenticated_pages_and_only_exports_projected_fields():
    from trace_eval.traces import collect

    pages = {0: [dict(event(1, "task_running"), task_id="task"),
                 event(2, "tool_call_started", tool="read_file", arguments={"secret": "private-body"})],
             2: [event(3, "completed", result={"final_report": "private-body"})]}
    calls = []

    def get(path):
        calls.append(path)
        if "/events?" not in path:
            return {"task": {"task_id": "task", "status": "completed", "query": "private-body"}}
        cursor = int(path.split("after_sequence=")[1].split("&")[0])
        return {"task_id": "task", "events": pages[cursor]}

    result = collect("task", get, page_size=2)
    assert len(result["events"]) == 3
    assert any("after_sequence=2" in path for path in calls)
    assert "private-body" not in json.dumps(result)

    def repeats_page(path):
        return {"task_id": "task", "events": pages[0]} if "/events?" in path else get(path)

    with pytest.raises(ValueError, match="cursor|sequence|游标|序号"):
        collect("task", repeats_page, page_size=2)


def test_gateway_wrapper_does_not_blame_model_for_a_patch_conflict_or_policy_outage(tmp_path):
    rows = []
    for task_id, code, outer, stop in (
        ("conflict", "sandbox_patch_conflict", "MCP_EXECUTION_FAILED", "invalid_arguments"),
        ("policy", None, "POLICY_UNAVAILABLE", "permission_denied"),
        ("quota", None, "BUDGET_EXCEEDED", "permission_denied"),
    ):
        rows.append(trace(task_id, "failed", [
            event(1, "tool_call_completed", observation={"status": "permission_denied" if task_id != "conflict" else "failed",
                  "error_code": outer, "result": {"error_code": code}}),
            event(2, "attempt_failed", stop_reason=stop)]))
    expected = {"conflict": "unknown", "policy": "unknown", "quota": "budget_limit"}
    assert {task["task_id"]: task["cause"] for task in run_report(tmp_path, rows)["tasks"]} == expected


def test_pairing_reports_configuration_and_semantic_evidence(tmp_path):
    base = trace("b", "failed", [event(1, "verification_failed", turn=2, verification={
        "reason_codes": ["USER_GOAL_NOT_SATISFIED"]}), event(2, "attempt_failed", stop_reason="verification_failed")],
        case="follow-up")
    candidate = trace("c", "completed", [event(1, "completed")], case="follow-up", variant="candidate")
    base["config"] = {"prompt":"p1", "model":"m1"}
    candidate["config"] = {"prompt":"p1", "model":"m2"}
    report = run_report(tmp_path, [base, candidate], "--compare", "baseline", "candidate")
    ev = report["tasks"][0]["evidence"]
    assert (ev["sequence"], ev["cause"], ev["turn"]) == (1, "goal_mismatch", 2)
    assert report["comparison"]["changed_dimensions"] == ["model"]
    assert report["comparison"]["unverified_dimensions"] == ["tools", "orchestration"]
    assert report["comparison"]["jointly_reviewed"] == 0


def test_synthetic_reference_results_are_marked_inside_the_generated_report(tmp_path):
    sample = dict(trace("demo", "completed", [event(1, "completed")]), source="synthetic")
    report = run_report(tmp_path, [sample])
    assert report["sources"]["synthetic"]["total"] == 1
    assert "合成" in (tmp_path / "output/report.md").read_text(encoding="utf-8")


def test_paired_regression_and_missing_reviews_are_counted_separately(tmp_path):
    rows, reviews = [], []
    for task_id, case, variant, label in (
        ("b1", "x", "before", True), ("a1", "x", "after", False),
        ("b2", "y", "before", None), ("a2", "y", "after", True),
        ("a3", "z", "after", True),
    ):
        rows.append(trace(task_id, "completed", [event(1, "completed")], case=case, variant=variant))
        if label is not None:
            reviews.append({"task_id": task_id, "goal_met": label})
    saved = write_rows(tmp_path / "reviews.jsonl", reviews)
    comp = run_report(tmp_path, rows, "--reviews", saved, "--compare", "before", "after")["comparison"]
    assert (comp["paired"], comp["jointly_reviewed"], comp["goal_regressed"], comp["candidate_only"]) == (2, 1, 1, 1)
    with_duplicate = write_rows(tmp_path / "duplicate.jsonl", rows + [trace("b3", "completed", [], case="x", variant="before")])
    assert cli("report", with_duplicate, "--compare", "before", "after").returncode == 2


def test_native_model_status_and_rejected_tool_arguments_explain_final_failure(tmp_path):
    def provider(task_id, status):
        return trace(task_id, "failed", [event(1, "attempt_failed", stop_reason="model_upstream_error",
                      model_error={"code": "model_upstream_error", "status": status})])
    runs = run_report(tmp_path, [provider("gateway", 504), provider("rate", 429),
        trace("args", "failed", [event(1, "model_output_rejected", protocol_error_code="invalid_tool_arguments"),
              event(2, "attempt_failed", stop_reason="invalid_model_output")]),
        trace("separate", "failed", [event(1, "tool_call_completed", observation={"status": "failed",
              "error_code": "mcp_call_timeout"}), event(2, "attempt_failed", stop_reason="permission_denied")])])["tasks"]
    assert [task["cause"] for task in runs] == ["api_timeout", "unknown", "tool_misuse", "permission_denied"]
    assert runs[0]["evidence"]["field"] == "model_error.status"
    assert runs[2]["evidence"]["sequence"] == 1


def test_synthetic_task_is_not_paired_with_an_api_capture(tmp_path):
    records = [dict(trace("s", "completed", [], case="x", variant="one"), source="synthetic"),
               dict(trace("p", "completed", [], case="x", variant="two"), source="task_api")]
    comp = run_report(tmp_path, records, "--compare", "one", "two")["comparison"]
    assert (comp["paired"], comp["baseline_only"], comp["candidate_only"]) == (0, 1, 1)


def test_durable_call_id_survives_export_and_explicit_model_failure_wins(tmp_path):
    call_id = "task-1:dynamic:2:abcdef1234567890"
    observation = event(1, "tool_call_completed", observation={"status": "failed", "tool_name": "read_file",
        "tool_call_id": call_id, "error_code": "mcp_call_timeout"})
    rows = [trace("tool-only", "failed", [observation, event(2, "attempt_failed", stop_reason="failed")]),
            trace("model-failed", "failed", [observation, event(2, "attempt_failed", stop_reason="failed",
                  model_error={"status": 403, "code": "model_permission_denied"})])]
    tool_run, model_run = run_report(tmp_path, rows)["tasks"]
    assert tool_run["evidence"]["tool_call_id"] == call_id
    assert (model_run["cause"], model_run["evidence"]["sequence"]) == ("permission_denied", 2)


def test_http_collector_transmits_bearer_and_refuses_redirects_or_denied_tasks(tmp_path, monkeypatch):
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread
    from trace_eval.traces import api_reader

    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def do_GET(self):
            requests.append((self.path, self.headers.get("Authorization")))
            if self.path.endswith("/redirect"):
                self.send_response(302)
                self.send_header("Location", "/unexpected")
                self.end_headers()
                return
            if self.headers.get("Authorization") != "Bearer test-fixture":
                self.send_error(403)
                return
            body = ({"task_id": "test", "events": [event(1, "attempt_failed", stop_reason="model_timeout")]}
                    if "/events?" in self.path else {"task": {"task_id": "test", "status": "failed", "query": "private-body"}})
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

    with pytest.raises(ValueError, match="HTTPS"):
        api_reader("http://example.invalid/api/v1", "sample")
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}/api/v1"
            monkeypatch.setenv("CODEAGENT_EVAL_TOKEN", "test-fixture")
            output = tmp_path / "trace.jsonl"
            result = cli("collect", "test", "--api-base", base, "--out", output)
            assert result.returncode == 0, result.stderr
            assert "private-body" not in output.read_text(encoding="utf-8")
            assert [path for path, _ in requests] == ["/api/v1/code-agent/tasks/test",
                "/api/v1/code-agent/tasks/test/events?after_sequence=0&limit=50", "/api/v1/code-agent/tasks/test"]
            assert all(auth == "Bearer test-fixture" for _, auth in requests)
            with pytest.raises(ValueError, match="302"):
                api_reader(base, "test-fixture")("/redirect")
            assert requests[-1][0].endswith("/redirect")
            with pytest.raises(ValueError, match="403"):
                api_reader(base, "wrong-test-token")("/private")
        finally:
            server.shutdown()
            thread.join(timeout=2)


def test_real_task_routes_and_postgres_events_feed_the_evaluator(postgres_test_session):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.routes import code_agent
    from app.services.persistence import create_codeagent_task, create_codeagent_task_event, create_session
    from trace_eval.report import build_report
    from trace_eval.traces import collect

    db = postgres_test_session
    session = create_session(db, "trace-owner", "trace test", tenant_id="trace-tenant")
    task = create_codeagent_task(db, session.id, "trace-owner", "private-question", tenant_id="trace-tenant")
    # create_codeagent_task already persisted task_created as sequence 1.
    create_codeagent_task_event(db, task, {"event": "attempt_failed", "sequence": 2, "stage": "agent_runtime",
        "message": "private-error", "stop_reason": "model_timeout"})
    task.status = "failed"
    db.commit()
    app = FastAPI()
    app.include_router(code_agent.router, prefix="/code-agent")
    app.dependency_overrides[code_agent.get_db] = lambda: db
    app.dependency_overrides[code_agent.get_current_user] = lambda: {
        "username": "trace-owner", "tenant_id": "trace-tenant", "permission_tags": ["public"]}
    with TestClient(app) as client:
        def get(path):
            response = client.get(path)
            response.raise_for_status()
            return response.json()

        captured = collect(task.id, get, page_size=1)
        result = build_report([captured])["tasks"][0]
        assert (result["cause"], result["evidence"]["sequence"]) == ("api_timeout", 2)
        assert "private-question" not in json.dumps(captured)
        assert "private-error" not in json.dumps(captured)
