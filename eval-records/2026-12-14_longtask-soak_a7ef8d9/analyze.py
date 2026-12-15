"""Per-tier summary from samples.csv + state.json."""
import csv
import json
import sys
from pathlib import Path

RESULTS = Path(__file__).parent / "results"


def fnum(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def summarize(tier: str) -> dict:
    tier_dir = RESULTS / tier
    state = json.loads((tier_dir / "state.json").read_text())
    rows = list(csv.DictReader(open(tier_dir / "samples.csv")))
    running = [r for r in rows if r["status"] == "running"]
    leases = [fnum(r["lease_remaining"]) for r in running]
    leases = [x for x in leases if x is not None]
    cp = [(int(r["cp_checkpoint_version"]), int(r["cp_state_bytes"]))
          for r in rows if r.get("cp_checkpoint_version")]
    rss = [int(r["worker_rss_kb"]) for r in rows if r.get("worker_rss_kb")]
    counter = state.get("counter") or []
    attempts = {}
    completed = {}
    for c in counter:
        target = attempts if c["phase"] == "attempt" else completed
        target[c["step"]] = c["n"]
    dup_attempts = {s: n for s, n in attempts.items() if n > 1}
    dup_completed = {s: n for s, n in completed.items() if n > 1}
    summary = {
        "tier": tier,
        "final_status": state.get("final_status"),
        "wall_from_running_s": state.get("wall_from_running"),
        "retry_count": (state.get("task") or {}).get("retry_count"),
        "final_report": (state.get("task") or {}).get("final_report"),
        "last_error": (state.get("task") or {}).get("last_error"),
        "samples": len(rows),
        "lease_min_s": min(leases) if leases else None,
        "lease_max_s": max(leases) if leases else None,
        "checkpoint_versions": cp[-1][0] if cp else None,
        "checkpoint_bytes_first": cp[0][1] if cp else None,
        "checkpoint_bytes_max": max(b for _, b in cp) if cp else None,
        "checkpoint_bytes_last": cp[-1][1] if cp else None,
        "worker_rss_kb_first": rss[0] if rss else None,
        "worker_rss_kb_max": max(rss) if rss else None,
        "attempts_total": sum(attempts.values()),
        "completed_total": sum(completed.values()),
        "duplicate_attempt_steps": dup_attempts,
        "duplicate_completed_steps": dup_completed,
        "event_counts": state.get("event_counts"),
    }
    for key in ("killed_at", "cancel_requested_at", "waiting_since",
                "confirmed_at", "confirm_result", "cp_elapsed_at_wait"):
        if state.get(key) is not None:
            summary[key] = state[key]
    (tier_dir / "summary.json").write_text(json.dumps(summary, indent=2, default=str))
    lines = [f"# {tier} 小结", ""]
    for k, v in summary.items():
        lines.append(f"- {k}: {v}")
    (tier_dir / "summary.md").write_text("\n".join(lines) + "\n")
    return summary


if __name__ == "__main__":
    for tier in sys.argv[1:]:
        print(json.dumps(summarize(tier), ensure_ascii=False, default=str))
