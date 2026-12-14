#!/bin/bash
# Resume driver for the CodeAgent 10-run stability sequence (2026-12-10).
# Scope: Run 2 EXTENDED only (Run 2 CORE is already valid), then Runs 3-10
# (core + extended). Identical frozen config via runner/run_live_stability.py.
#
# Safety rules (learned from the two incidents documented in stability_report.md):
# - Deep PostgreSQL preflight (auth + create/drop probe on the frozen contract)
#   once at start; pg_isready + one cluster-start attempt before every set.
# - After EVERY set, a strict check: expected row count, every row pin-verified
#   with response_models == {glm-5.1}, zero model_bad_request rows, not all
#   harness_exception. Any violation -> the set directory is moved aside as
#   <set>_invalid_resume (rows preserved, excluded from statistics) and the
#   driver HALTS with exit 42. No retries of provider-rejected trials.
BASE=/home/hatch/workspace/codeagent-eval-rerun
PY=/home/hatch/workspace/vibe-code/.venv-eval/bin/python
LOG=$BASE/resume_driver.log
cd /home/hatch/workspace/vibe-code || exit 1

echo "=== RESUME DRIVER START $(date -Is) ===" >> "$LOG"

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

deep_pg_preflight() {
  "$PY" - >> "$LOG" 2>&1 <<'PYEOF'
from pathlib import Path
from urllib.parse import urlparse, urlunparse
import psycopg

admin_url = Path("/home/hatch/workspace/eval-phase2/.pg_admin_url").read_text(encoding="utf-8").strip()
maint_url = urlunparse(urlparse(admin_url)._replace(path="/postgres"))
probe_db = "preflight_probe_resume"
with psycopg.connect(maint_url, autocommit=True) as conn:
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_database WHERE datname = 'codeagent_test'")
        if cur.fetchone() is None:
            cur.execute('CREATE DATABASE "codeagent_test"')
            print("deep preflight: codeagent_test created")
with psycopg.connect(admin_url, autocommit=True) as conn:
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (probe_db,))
        if cur.fetchone() is not None:
            cur.execute(f'DROP DATABASE "{probe_db}"')
        cur.execute(f'CREATE DATABASE "{probe_db}"')
        cur.execute(f'DROP DATABASE "{probe_db}"')
print("deep preflight: PG frozen contract OK (auth + create/drop probe)")
PYEOF
}

# check_set <root> <set> <expected_rows>: 0 = OK; nonzero = poisoned/systemic/incomplete
check_set() {
  "$PY" - "$BASE/$1/$2" "$3" >> "$LOG" 2>&1 <<'PYEOF'
import json, sys
from pathlib import Path
d = Path(sys.argv[1]); expected = int(sys.argv[2])
rows = []
for f in sorted(d.glob("rows_*.jsonl")):
    for line in f.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
bad = [r for r in rows
       if r.get("stop_reason") == "model_bad_request"
       or not r.get("model_pin_verified")
       or set(r.get("response_models") or []) != {"glm-5.1"}]
he = sum(1 for r in rows if r.get("stop_reason") == "harness_exception")
mbr = sum(1 for r in rows if r.get("stop_reason") == "model_bad_request")
print(f"check {d}: rows={len(rows)}/{expected} model_bad_request={mbr} "
      f"pin_or_model_bad={len(bad)} harness_exception={he}")
if len(rows) != expected:
    print("VERDICT: INCOMPLETE"); sys.exit(3)
if bad:
    print("VERDICT: POISONED (provider-rejected or pin-unverifiable rows present)"); sys.exit(4)
if rows and he == len(rows):
    print("VERDICT: SYSTEMIC (all harness_exception)"); sys.exit(5)
print("VERDICT: OK")
PYEOF
}

halt_with_invalid() {
  # halt_with_invalid <root> <set> <reason>
  local src="$BASE/$1/$2" dst="$BASE/$1/${2}_invalid_resume"
  if [ -e "$dst" ]; then dst="${dst}_$(date +%s)"; fi
  if [ -e "$src" ]; then mv "$src" "$dst"; fi
  echo "HALT: set $1/$2 invalid ($3); preserved at $dst; sequence stopped $(date -Is)" >> "$LOG"
  echo "RESUME DRIVER HALTED: $1/$2 $3" >> "$LOG"
  exit 42
}

run_set() {
  # run_set <root> <set> <suite-file> <expected>
  local root="$1" set="$2" suite="$3" expected="$4"
  echo "=== $root $set start $(date -Is) ===" >> "$LOG"
  preflight_pg || halt_with_invalid "$root" "$set" "postgres-down"
  "$PY" "$BASE/runner/run_live_stability.py" "$suite" "$set" 3 "$root" >> "$LOG" 2>&1
  echo "$root $set parent exit: $?" >> "$LOG"
  check_set "$root" "$set" "$expected" || halt_with_invalid "$root" "$set" "check-failed"
  echo "=== $root $set OK $(date -Is) ===" >> "$LOG"
}

deep_pg_preflight || { echo "HALT: deep PG preflight failed $(date -Is)" >> "$LOG"; exit 43; }

# Run 2: EXTENDED only (CORE already valid in results_run2/core)
run_set results_run2 extended "$BASE/scenarios_extended.json" 60

for run in 3 4 5 6 7 8 9 10; do
  run_set "results_run${run}" core "$BASE/harness/agent_loop_eval_core_glm.json" 24
  run_set "results_run${run}" extended "$BASE/scenarios_extended.json" 60
  echo "=== RUN ${run} done $(date -Is) ===" >> "$LOG"
done
echo "ALL RESUMED RUNS DONE $(date -Is)" >> "$LOG"
