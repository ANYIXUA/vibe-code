"""Execute the unstarted e2e-016 arms after the localized batch-03 writer failure."""
from pathlib import Path
import sys
import traceback

from run import OUT, PRIOR, pilot, read, save, sha, verify_inputs
from controls import controlled
from app.evals.agent_e2e_schema import load_catalog


def reject_network(event, args):
    if event in {"socket.connect", "socket.getaddrinfo"}:
        raise RuntimeError("No network in the e2e-016 controlled lane")


def main():
    meta = {"started_at": pilot.now(), "case_id": "e2e-016", "network": "blocked",
            "actual_verifier_model": None, "continuation_of": "environment.json",
            "attempt": 1}
    try:
        version, _, _, _ = verify_inputs()
        original = read(OUT / "environment.json")
        assert "FixtureUnmatchedRecord" in original["preflight_or_driver_error"]
        assert sha((OUT / "controls.py").read_bytes()) == read(OUT / "execution-plan.json")["controls_source_sha256"]
        sys.addaudithook(reject_network)
        settings = pilot.settings_for_pilot()
        assert {k: getattr(settings, k) for k in original["settings"]} == original["settings"]
        batch = OUT / "batch-03"
        case, = [c for c in load_catalog(batch / "selected-catalog.json").cases if c.id == "e2e-016"]
        identity, = [p for p in read(OUT / "execution-plan.json")["cases"] if p["case_id"] == case.id]
        meta["runtime_commit"] = version["runtime_commit"]
        meta["python_executable"] = sys.executable
        meta["pairs"] = 2
        controlled(case, settings, batch / "controls",
                   {**identity, "git_commit": version["runtime_commit"],
                    "environment": "../../../environment-controls-016.json"})
    except Exception:
        meta["error"] = traceback.format_exc()
        raise
    finally:
        meta["finished_at"] = pilot.now()
        save(OUT / "environment-controls-016.json", meta)


if __name__ == "__main__":
    main()

