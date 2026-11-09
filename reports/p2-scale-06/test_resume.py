"""An interrupted case is retained once and resume starts at the next ordinal."""
import resume_scale06 as recovery

from inspect_history import read, save


def test_reconciliation_preserves_completed_and_interrupted_prefix(tmp_path, monkeypatch):
    monkeypatch.setattr(recovery, "RUN", tmp_path)
    monkeypatch.setattr(recovery, "STARTS", tmp_path / "resume-starts")
    save(tmp_path / "registration.json", {"planned_case_ids": ["dev-1", "dev-2", "dev-3"]})
    completed = {"case_id": "dev-1", "http_exchanges": [1]}
    save(tmp_path / "scores/001.json", completed)
    save(tmp_path / "traces/001.json", {"trace": {"case_id": "dev-1"}})
    for index in (1, 2):
        save(tmp_path / "http" / f"exchange-{index:05}.json", {
            "exchange": index, "case_id": f"dev-{index}", "endpoint": recovery.prior.ENDPOINT,
            "request": {"model": recovery.prior.MODEL},
            "response": {"usage": {"prompt_tokens": 1000, "completion_tokens": 50, "total_tokens": 1050}},
        })
    plan = recovery.reconcile()
    assert plan[-1] == "dev-2"
    recovery.recover(250000, plan)
    after = recovery.reconcile()
    assert [r["case_id"] for r in after[1]] == ["dev-1", "dev-2"]
    assert after[1][-1]["invalid_reason"] == "harness_interrupted"
    assert after[1][-1]["http_exchanges"] == [2]
    assert after[-1] is None
    assert recovery.charge_interruptions(after[1]) == .508192
    recovery.recover(250000, after)
    assert read(tmp_path / "scores/001.json") == completed
    assert not (tmp_path / "scores/003.json").exists()

