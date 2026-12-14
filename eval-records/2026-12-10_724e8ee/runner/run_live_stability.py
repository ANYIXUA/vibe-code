"""Stability re-run parent runner.

Identical to run_live.py (same credential handling: the Bailian surrogate is
fetched via the custom-connector dynamic credential helper and passed to
trial worker child processes ONLY as the QWEN_API_KEY environment variable;
never printed, logged or written to disk) except the results root directory
is a parameter, so Run 2 / Run 3 outputs land in results_run2/ / results_run3/
instead of overwriting Run 1's results/.

Usage: run_live_stability.py <suite.json> <set-name> <num-shards> <results-root> [only-spec]
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
from dynamic_credentials import dynamic_credential_entry  # noqa: E402

REPO = "/home/hatch/workspace/vibe-code"
BASE = Path("/home/hatch/workspace/codeagent-eval-rerun")


def main() -> int:
    suite, set_name, num_shards = sys.argv[1], sys.argv[2], int(sys.argv[3])
    results_root = sys.argv[4]
    only = sys.argv[5] if len(sys.argv) > 5 else ""
    entry = dynamic_credential_entry("custom.aliyun-bailian-dashscope", "access_token")
    surrogate = str(entry.get("surrogate", ""))
    if not surrogate.startswith("hsurr:"):
        print("ERROR: credential helper did not return an hsurr: surrogate", flush=True)
        return 2
    env = dict(os.environ)
    env["QWEN_API_KEY"] = surrogate
    env["EVAL_PG_ADMIN_URL"] = (Path("/home/hatch/workspace/eval-phase2/.pg_admin_url")
                                 .read_text(encoding="utf-8").strip())
    env["PYTHONUNBUFFERED"] = "1"
    env.pop("EVAL_TRIAL_DSN", None)
    env.pop("GOLDEN_OFFLINE", None)
    outdir = BASE / results_root / set_name
    outdir.mkdir(parents=True, exist_ok=True)
    procs = []
    for shard in range(num_shards):
        log = (outdir / f"worker_shard{shard}.log").open("w", encoding="utf-8")
        cmd = [f"{REPO}/.venv-eval/bin/python", str(BASE / "runner" / "trial_worker.py"),
               "--suite", suite, "--set-name", set_name, "--shard", str(shard),
               "--num-shards", str(num_shards), "--outdir", str(outdir)]
        if only:
            cmd += ["--only", only]
        procs.append(subprocess.Popen(cmd, cwd=REPO, env=env, stdout=log, stderr=subprocess.STDOUT, text=True))
    codes = [p.wait() for p in procs]
    print(f"set={set_name} root={results_root} worker exit codes: {codes}", flush=True)
    return 0 if all(c == 0 for c in codes) else 1


if __name__ == "__main__":
    raise SystemExit(main())
