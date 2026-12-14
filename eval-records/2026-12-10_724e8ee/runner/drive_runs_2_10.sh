#!/bin/bash
# Stability re-runs driver v2: Runs 2..10, sequential, identical frozen config.
# Each run = core suite (3 shards) + extended suite (3 shards) via
# run_live_stability.py. Before each set, a PostgreSQL preflight runs
# (pg_isready + one automatic cluster start attempt if down). After each set,
# a sanity line records row counts and harness_exception counts; a set whose
# rows are ALL harness_exception is flagged SYSTEMIC in the driver log.
# Failures never stop the sequence; they are recorded and the driver moves on.
BASE=/home/hatch/workspace/codeagent-eval-rerun
PY=/home/hatch/workspace/vibe-code/.venv-eval/bin/python
LOG=$BASE/driver_runs_2_10.log
cd /home/hatch/workspace/vibe-code || exit 1

preflight_pg() {
  if pg_isready -h 127.0.0.1 -p 5432 >/dev/null 2>&1; then
    echo "preflight: postgres accepting connections" >> "$LOG"
    return 0
  fi
  echo "preflight: postgres DOWN, attempting cluster start $(date -Is)" >> "$LOG"
  sudo -n pg_ctlcluster 16 main start >> "$LOG" 2>&1
  sleep 3
  if pg_isready -h 127.0.0.1 -p 5432 >/dev/null 2>&1; then
    echo "preflight: postgres recovered" >> "$LOG"
    return 0
  fi
  echo "preflight: postgres STILL DOWN" >> "$LOG"
  return 1
}

sanity() {
  "$PY" - "$BASE/$1/$2" <<'PYEOF' >> "$LOG" 2>&1
import json, sys
from pathlib import Path
d = Path(sys.argv[1])
rows = []
for f in sorted(d.glob("rows_*.jsonl")):
    for line in f.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
he = sum(1 for r in rows if r.get("stop_reason") == "harness_exception")
flag = " SYSTEMIC-FAILURE-SUSPECT" if rows and he == len(rows) else ""
print(f"sanity {d}: rows={len(rows)} harness_exception={he}{flag}")
PYEOF
}

for run in 2 3 4 5 6 7 8 9 10; do
  root="results_run${run}"
  echo "=== RUN ${run} core start $(date -Is) ===" >> "$LOG"
  preflight_pg
  "$PY" "$BASE/runner/run_live_stability.py" "$BASE/harness/agent_loop_eval_core_glm.json" core 3 "$root" >> "$LOG" 2>&1
  echo "RUN ${run} core parent exit: $?" >> "$LOG"
  sanity "$root" core
  echo "=== RUN ${run} extended start $(date -Is) ===" >> "$LOG"
  preflight_pg
  "$PY" "$BASE/runner/run_live_stability.py" "$BASE/scenarios_extended.json" extended 3 "$root" >> "$LOG" 2>&1
  echo "RUN ${run} extended parent exit: $?" >> "$LOG"
  sanity "$root" extended
  echo "=== RUN ${run} done $(date -Is) ===" >> "$LOG"
done
echo "ALL RUNS DONE $(date -Is)" >> "$LOG"
