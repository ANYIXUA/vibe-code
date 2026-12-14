"""WS3 live trial worker (child process).

Runs live trials from one suite file with the WS2-adapted harness against the
current repo code. The Bailian API key arrives ONLY via the QWEN_API_KEY
environment variable set by the parent runner; never printed or stored.

Storage: per-trial SQLite (the harness default when EVAL_TRIAL_DSN is unset).
Retry policy (same as the phase-2 worker): a trial failing through a
network/model-timeout path gets at most ONE retry with a fresh trial DB.
Every attempt is recorded; the shard rows file holds the official
(final-attempt) row per trial. Resumable: (case_id, profile) pairs already in
the rows file are skipped.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
import traceback
from pathlib import Path

from sqlalchemy import create_engine, text

REPO = Path("/home/hatch/workspace/vibe-code-a7ef8d9")
HARNESS = Path("/home/hatch/workspace/codeagent-eval-20261214/harness")
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(HARNESS))

from app.core.config import Settings  # noqa: E402
from codeagent_loop_eval import load_suite, run_trial  # noqa: E402

NETWORK_STOP_REASONS = {"model_timeout", "model_deadline_exceeded"}
NETWORK_EXC_HINTS = ("timeout", "timed out", "urlerror", "connection", "socket", "network", "deadline")


def is_network_failure(row, exc) -> bool:
    if exc is not None:
        text = f"{type(exc).__name__}: {exc}".lower()
        return any(hint in text for hint in NETWORK_EXC_HINTS)
    if row is not None:
        return row.get("stop_reason") in NETWORK_STOP_REASONS
    return False


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--suite", type=Path, required=True)
    parser.add_argument("--set-name", required=True)
    parser.add_argument("--shard", type=int, default=0)
    parser.add_argument("--num-shards", type=int, default=1)
    parser.add_argument("--outdir", type=Path, required=True)
    parser.add_argument("--only", default="")  # comma list of case_id:profile for smoke runs
    args = parser.parse_args()
    args.outdir.mkdir(parents=True, exist_ok=True)
    (args.outdir / "dbs").mkdir(exist_ok=True)

    suite = load_suite(args.suite)
    admin_url = os.environ.get("EVAL_PG_ADMIN_URL", "")
    if not admin_url:
        print("ERROR: EVAL_PG_ADMIN_URL not set (per-trial PostgreSQL storage unavailable)", flush=True)
        return 2
    admin_engine = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    dsn_base = admin_url.rsplit("/", 1)[0]
    base = Settings()
    if not base.model_has_api_key:
        print("ERROR: no model API key in environment (QWEN_API_KEY not picked up by Settings)", flush=True)
        return 2
    print(f"host={base.active_model_base_url} model={suite.model} seed={suite.seed} set={args.set_name} shard={args.shard}/{args.num_shards}", flush=True)

    jobs = [(case, profile) for case in suite.cases for profile in suite.profiles]
    random.Random(suite.seed).shuffle(jobs)
    if args.only:
        wanted = {tuple(p.split(":")) for p in args.only.split(",") if p}
        jobs = [(c, p) for c, p in jobs if (c.id, p.name) in wanted]
    jobs = [job for i, job in enumerate(jobs) if i % args.num_shards == args.shard]
    print(f"trials={len(jobs)}", flush=True)

    rows_path = args.outdir / f"rows_{args.set_name}_shard{args.shard}.jsonl"
    attempts_path = args.outdir / f"attempts_{args.set_name}_shard{args.shard}.jsonl"
    done = set()
    if rows_path.exists():
        for line in rows_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                done.add((r["case_id"], r["profile"]))
    rows_out = rows_path.open("a", encoding="utf-8")
    att_out = attempts_path.open("a", encoding="utf-8")

    for i, (case, profile) in enumerate(jobs, 1):
        if (case.id, profile.name) in done:
            print(f"[{i}/{len(jobs)}] {case.id}/{profile.name}: already recorded, skip", flush=True)
            continue
        official = None
        retried = False
        for attempt in (1, 2):
            db_path = args.outdir / "dbs" / f"{args.set_name}-{case.id}-{profile.name}-s{args.shard}-a{attempt}.db"
            if db_path.exists():
                db_path.unlink()
            db_name = f"eval1214_{args.set_name}_s{args.shard}_{i:02d}_a{attempt}".lower()
            started = time.time()
            row, exc = None, None
            try:
                with admin_engine.connect() as conn:
                    conn.execute(text(f'CREATE DATABASE "{db_name}"'))
                os.environ["EVAL_TRIAL_DSN"] = f"{dsn_base}/{db_name}"
                try:
                    row = run_trial(suite, case, profile, base, db_path, live=True)
                finally:
                    os.environ.pop("EVAL_TRIAL_DSN", None)
                    with admin_engine.connect() as conn:
                        conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)'))
            except Exception as err:
                exc = err
            elapsed = round(time.time() - started, 2)
            att = {"set": args.set_name, "case_id": case.id, "profile": profile.name, "attempt": attempt,
                   "wall_seconds": elapsed,
                   "exception": (f"{type(exc).__name__}: {str(exc)[:300]}" if exc else None),
                   "traceback_tail": ("".join(traceback.format_exception(exc))[-1500:] if exc else None),
                   "stop_reason": (row or {}).get("stop_reason"),
                   "success": (row or {}).get("success"),
                   "network_failure": is_network_failure(row, exc)}
            att_out.write(json.dumps(att, ensure_ascii=False) + "\n"); att_out.flush()
            if row is not None:
                official = row
            if att["network_failure"] and attempt == 1:
                retried = True
                print(f"[{i}/{len(jobs)}] {case.id}/{profile.name} attempt1 network failure (stop={att['stop_reason']}, exc={att['exception']}); retrying once", flush=True)
                continue
            break
        if official is None:
            official = {"case_id": case.id, "category": case.category, "profile": profile.name,
                        "mode": "live", "success": False, "verifier_accepted": False,
                        "verifier_reasons": [], "stop_reason": "harness_exception",
                        "turns": 0, "latency_seconds": None, "input_tokens": None,
                        "output_tokens": None, "total_tokens": None, "provider_attempts": 0,
                        "unknown_usage_calls": 0, "hard_limit_hit": False, "response_models": [],
                        "cached_tokens": [], "model_pin_verified": False, "restarted": False,
                        "tool_calls": [], "answer": ""}
        official["set"] = args.set_name
        official["retried"] = retried
        rows_out.write(json.dumps(official, ensure_ascii=False) + "\n"); rows_out.flush()
        print(f"[{i}/{len(jobs)}] {case.id}/{profile.name}: success={official['success']} turns={official['turns']} stop={official['stop_reason']} tokens={official['total_tokens']} retried={retried}", flush=True)
    rows_out.close(); att_out.close()
    print("DONE", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
