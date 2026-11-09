"""Run P2-Gold-08 natural cases through the unchanged Pilot collector and CLI."""
import hashlib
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
from pathlib import Path
from unittest.mock import patch

OUT = Path(__file__).resolve().parent
PRIOR = OUT.parent / "p2-gold-06"
sys.path.insert(0, str(PRIOR))
import collect as pilot
import freeze
from freeze import ROOT, canonical_sha, git, save, sha

from app.services import codeagent_agent_runtime as runtime
from app.services import codeagent_verifier as verifier


def read(path):
    return json.loads(path.read_bytes())


def verify_inputs():
    for line in (PRIOR / "evidence.sha256").read_text().splitlines():
        expected, path = line.split("  ", 1)
        assert sha((PRIOR / path).read_bytes()) == expected, path
    snapshot = PRIOR / "pending-rubric.snapshot.json"
    version = read(PRIOR / "version-manifest.json")
    assert sha(snapshot.read_bytes()) == version["snapshot_sha256"]
    records = read(snapshot)["records"]
    for batch in (1, 2):
        rows, _, source = freeze.freeze_batch(batch)
        assert rows == [r for r in records if r["dataset_version"].endswith(f"b0{batch}-draft")]
        assert source == version["sources"][batch - 1]
    source = version["sources"][1]
    assert git("rev-parse", "HEAD").decode().strip() == version["runtime_commit"]
    assert git("diff", "HEAD", "--name-only").decode().splitlines() == [source["review_path"]]
    catalog = read(ROOT / source["catalog_path"])
    selection = [c for c in catalog["scenarios"] if c["id"] not in freeze.PILOT]
    assert len({c["id"] for c in catalog["scenarios"]}) == 25
    assert len(selection) == 20 and set(freeze.PILOT) <= {c["id"] for c in catalog["scenarios"]}
    rules = {r["case_id"]: r for r in records}
    for c in selection:
        rule = rules[c["id"]]
        assert canonical_sha(rule["rubric"]) == rule["unsigned_rubric_sha256"]
    return version, catalog, selection, rules


def capture_case(case, model, settings, raw_dir, identity):
    real_execute = pilot.execute
    original_verify = runtime.verify_completion
    original_evaluate = verifier.InProcessSemanticJudge.evaluate

    def observed_judge(self, context, answer):
        verdict = original_evaluate(self, context, answer)
        model.capture["verifier_calls"][-1]["semantic_stage_result"] = asdict(verdict)
        return verdict

    def observed_verify(context, answer, **kwargs):
        row = {"context": asdict(context), "answer": answer,
               "tool_claims": [asdict(c) for c in kwargs["tool_claims"]],
               "tool_observations": kwargs["tool_observations"]}
        model.capture.setdefault("verifier_calls", []).append(row)
        verdict = original_verify(context, answer, **kwargs)
        row["verdict"] = asdict(verdict)
        return verdict

    def save_evidence(path, data):
        save(path, {**identity, **data, "mcp_invocation_count": len(data["mcp_invocations"]),
                    "verifier_calls": data.get("verifier_calls", [])})

    with (patch.object(runtime, "verify_completion", observed_verify),
          patch.object(verifier.InProcessSemanticJudge, "evaluate", observed_judge),
          patch.object(pilot, "save", save_evidence)):
        return real_execute(case, model, settings, raw_dir)


def main():
    prior = read(PRIOR / "pilot-01" / "environment.json")
    env = {"started_at": pilot.now(), "preflight_http": [], "batches": [], "case_attempts": []}
    server = None
    try:
        version, catalog, selection, rules = verify_inputs()
        protocol = OUT / "protocol.md"
        assert protocol.is_file()
        plan = []
        for index, case in enumerate(selection):
            cid = case["id"]
            rule = rules[cid]
            dimensions = ["natural_agent"]
            if cid in {"e2e-001", "e2e-005", "e2e-017", "e2e-021"}:
                dimensions.append("scripted_gateway")
            if rule["evaluation_lane"] == "verifier_scripted_deferred":
                dimensions.append("controlled_verifier")
            if cid in {"e2e-002", "e2e-015"}:
                dimensions.append("fixed_window_provenance")
            if cid == "e2e-015":
                dimensions.append("wrong_window_fixture_probe")
            if cid in {"e2e-001", "e2e-005"}:
                dimensions.append("actual_client_approval_presentation")
            if cid == "e2e-007":
                dimensions.append("audit_source_coverage")
            plan.append({"batch": index // 5 + 1, "case_id": cid, "dimensions": dimensions,
                         **{k: rule[k] for k in ("dataset_version", "case_revision", "event_seq",
                             "unsigned_rubric_sha256", "case_content_sha256", "fixture_sha256", "split", "review_status")},
                         "rubric_mode": rule["rubric"]["expected_behavior"]["mode"]})
        baseline_plan = read(OUT / "execution-plan.json")
        assert plan == baseline_plan["cases"] and sha(protocol.read_bytes()) == baseline_plan["protocol_sha256"]
        assert sha((OUT / "controls.py").read_bytes()) == baseline_plan["controls_source_sha256"]
        original = read(OUT / "environment.json")
        assert original["case_attempts"] == [c["case_id"] for c in plan[:15]]
        assert "FixtureUnmatchedRecord" in original["preflight_or_driver_error"]
        env["continuation_of"] = "environment.json"
        env["continuation_reason"] = "Only unstarted natural cases and Gateway probes after localized serialization failure"
        settings = pilot.settings_for_pilot()
        os.environ.pop("CODEAGENT_GOLDEN_OFFLINE", None)
        overrides = prior["server_overrides"]
        assert overrides["OLLAMA_HOST"] == f"{pilot.ENDPOINT[0]}:{pilot.ENDPOINT[1]}"
        assert overrides["OLLAMA_NO_CLOUD"] == "1" and overrides["OLLAMA_CONTEXT_LENGTH"] == "8192"
        assert settings.database_url_override == "sqlite:///:memory:" and not settings.readonly_database_url
        assert not settings.codeagent_sandbox_execution_enabled and not settings.codeagent_sandbox_write_enabled
        assert not settings.rag_node_enabled and all(not getattr(settings, key) for key in (
            "log_query_endpoint", "ticket_query_endpoint", "approval_base_url", "model_base_url", "qwen_base_url"))
        env.update({
            "runtime_commit": version["runtime_commit"], "rubric_snapshot_sha256": version["snapshot_sha256"],
            "git_status": git("status", "--short").decode().splitlines(),
            "input_sources": version["sources"], "platform": platform.platform(), "machine": platform.machine(),
            "python": sys.version, "python_executable": sys.executable, "sqlite": sqlite3.sqlite_version,
            "dependencies": {k: importlib.metadata.version(k) for k in prior["dependencies"]},
            "settings": {k: getattr(settings, k) for k in prior["settings"]},
            "model": pilot.MODEL, "expected_digest": pilot.DIGEST, "endpoint": pilot.URL + "/v1/chat/completions",
            "seed_requested": pilot.SEED, "temperature": 0.0, "parallel_tool_calls": False,
            "http_and_model_timeout_seconds": pilot.MODEL_TIMEOUT, "runner_base_total_timeout_seconds": 60,
            "server_overrides": overrides, "warmup": prior["warmup"],
            "storage": prior["storage"], "redis": prior["redis"], "tool_backend": prior["tool_backend"],
            "per_case_max_turns": {c["id"]: c["expected"]["max_turns"] for c in selection},
            "repeats": 1, "collector_sha256": sha(Path(__file__).read_bytes()),
            "pilot_collector_sha256": sha(Path(pilot.__file__).read_bytes()),
            "network_guard": "Python socket audit restricted to dedicated Ollama loopback endpoint",
        })
        keys = [k for k in env if k in prior and k not in {
            "started_at", "preflight_http", "per_case_max_turns", "collector_sha256"}]
        env["pilot_parity"] = {k: {"matches": env[k] == prior[k]} for k in keys}
        assert all(row["matches"] for row in env["pilot_parity"].values()), env["pilot_parity"]

        def guard(event, args):
            if ((event == "socket.connect" and args[1] != pilot.ENDPOINT)
                    or (event == "socket.getaddrinfo" and tuple(args[:2]) != pilot.ENDPOINT)):
                raise RuntimeError("Gold-08 network is restricted to the local model")

        sys.addaudithook(guard)
        with (Path(pilot.MODELS) / "blobs" / f"sha256-{pilot.WEIGHTS}").open("rb") as stream:
            env["gguf_sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
        assert env["gguf_sha256"] == pilot.WEIGHTS == prior["gguf_sha256"]
        proc_env = {k: v for k, v in os.environ.items()
                    if not k.upper().startswith("OLLAMA_") and k.upper() not in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")}
        proc_env.update(overrides)
        with (OUT / "ollama-server-batch04.txt").open("xb") as log:
            server = subprocess.Popen([pilot.SERVER, "serve"], env=proc_env, stdout=log, stderr=subprocess.STDOUT,
                                      creationflags=subprocess.CREATE_NO_WINDOW)
        env["server_pid"] = server.pid
        exchange = env["preflight_http"]
        for _ in range(30):
            if server.poll() is not None:
                raise RuntimeError(f"Ollama exited with {server.returncode}")
            try:
                env["ollama_version"] = pilot.preflight_exchange("/api/version", exchange)
                break
            except OSError:
                time.sleep(1)
        else:
            raise RuntimeError("Ollama failed loopback readiness")
        assert env["ollama_version"] == prior["ollama_version"]
        tag, = [m for m in pilot.preflight_exchange("/api/tags", exchange)["models"] if m["name"] == pilot.MODEL]
        assert tag["digest"] == pilot.DIGEST
        env["model_inventory"] = tag
        warmup = pilot.preflight_exchange("/api/generate", exchange, {
            "model": pilot.MODEL, "prompt": "", "stream": False, "keep_alive": "30m",
        }, timeout=180)
        env["warmup_result"] = warmup
        assert warmup["done"] and warmup["done_reason"] == "load"
        model = pilot.RecordedModel(pilot.URL + "/v1", pilot.MODEL, pilot.MODEL_TIMEOUT)
        from controls import GATEWAY, probe, run_controls
        batch3 = OUT / "batch-03"
        for case in freeze.load_catalog(batch3 / "selected-catalog.json").cases:
            if case.id in {"e2e-017", "e2e-021"}:
                tool, args, expected = GATEWAY[case.id]
                record = probe(case, settings, [(tool, args)], False)
                identity = next(p for p in plan if p["case_id"] == case.id)
                save(batch3 / "controls" / f"{case.id}-gateway.json",
                     {**identity, **record, "expected_policy_action": expected, "attempt": 1,
                      "environment": "../../environment-batch04.json"})
        for batch in (4,):
            group = selection[(batch - 1) * 5:batch * 5]
            planned = {p["case_id"]: p for p in plan if p["batch"] == batch}
            directory = OUT / f"batch-{batch:02}"
            raw = directory / "raw"
            raw.mkdir(parents=True)
            catalog_path = directory / "selected-catalog.json"
            save(catalog_path, dict(catalog, scenarios=group))
            checkpoint = {"batch": batch, "cases": list(planned), "residency": {},
                          "preflight_http": [], "driver_errors": []}
            env["batches"].append(checkpoint)

            def one(case, client):
                if checkpoint["driver_errors"]:
                    raise RuntimeError("Batch stopped after shared preflight or collector error")
                try:
                    resident, = [m for m in pilot.preflight_exchange("/api/ps", checkpoint["preflight_http"])["models"]
                                 if m["digest"] == pilot.DIGEST]
                    assert resident["context_length"] == pilot.CONTEXT_LENGTH
                    checkpoint["residency"][case.id] = resident
                    env["case_attempts"].append(case.id)
                    identity = {**planned[case.id], "git_commit": env["runtime_commit"],
                                "model_gguf_sha256": env["gguf_sha256"],
                                "environment": "../../environment-batch04.json"}
                    trace = capture_case(case, client, settings, raw, identity)
                    record = read(raw / f"{case.id}.json")
                    if not any(e.get("status") == 200 for e in record["http_exchanges"]):
                        raise RuntimeError("Case received no successful model HTTP response; transport unavailable")
                    if any(e.get("status", 0) >= 500 or e.get("error", {}).get("type") in
                           {"ConnectionRefusedError", "ConnectionResetError", "RemoteDisconnected"}
                           for e in record["http_exchanges"]):
                        raise RuntimeError("Shared model transport/server error")
                    return trace
                except Exception:
                    checkpoint["driver_errors"].append({"case_id": case.id, "traceback": traceback.format_exc()})
                    raise

            try:
                with patch.object(pilot.cli, "_run_case", one):
                    pilot.cli.evaluate_catalog(catalog_path, model, 1, directory / "cli", include_pending=True)
                if checkpoint["driver_errors"]:
                    raise RuntimeError("Stopped subsequent batches due to shared preflight or collector failure")
                run_controls(group, planned, settings, directory)
            finally:
                checkpoint["raw_files"] = sorted(p.name for p in raw.glob("*.json"))
                save(directory / "checkpoint.json", checkpoint)
    except Exception:
        env["preflight_or_driver_error"] = traceback.format_exc()
        raise
    finally:
        if server is not None and server.poll() is None:
            server.terminate()
            server.wait(timeout=15)
        env["finished_at"] = pilot.now()
        save(OUT / "environment-batch04.json", env)


if __name__ == "__main__":
    main()
