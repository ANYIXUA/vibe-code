"""Offline regression for retaining real Runtime events on an interrupted iterator."""
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT / "reports/p2-scale-06")]
from inspect_history import TOOLS, V4, load_catalog
from app.evals import agent_e2e_runner


def test_interruption_retains_preceding_runtime_event(monkeypatch):
    case = load_catalog(V4 / "catalog.pending.json", known_tools=TOOLS).cases[0]
    real_run = agent_e2e_runner.AgentRuntime.run

    def interrupted(runtime, request):
        events = real_run(runtime, request)
        try:
            yield next(events)
            raise InterruptedError("simulated interruption after the first event")
        finally:
            events.close()

    monkeypatch.setattr(agent_e2e_runner.AgentRuntime, "run", interrupted)
    saved = []
    with pytest.raises(InterruptedError):
        agent_e2e_runner.run_case(case, object(), event_sink=saved.append)
    assert len(saved) == 1
    assert saved[0]["event"] == "workflow_started"
