"""T3 concurrency tier: 1 long task (30 steps x 30s) + 20 short tasks
(2 steps x 12s, ~30s each) on one queue, 2 workers.

Per-task spec travels in the task topic (SOAKSPEC ...) and in slow_probe
arguments (label/sleep). Worker env defaults equal the long-task spec so a
context-compressed long task still falls back to its own spec.
"""
from __future__ import annotations

import csv
import json
import os
import signal
import statistics
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

SOAK_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SOAK_DIR))
import run_tier as rt  # noqa: E402

TIER = "T3"
CFG = dict(deadline=1800, sleep=30, steps=30, fault=None)
RUN_ID = int(time.time())
LONG_LABEL = f"T3-long-{RUN_ID}"
SHORT_LABELS = [f"T3-short-{RUN_ID}-{i:02d}" for i in range(1, 21)]
RESULTS = SOAK_DIR / "results" / TIER


def ensure_infra():
    import redis as redis_lib

    try:
        if redis_lib.Redis(port=rt.REDIS_PORT, socket_timeout=3).ping():
            print("redis already up", flush=True)
            return None
    except Exception:
        pass
    log = open(RESULTS / "infra.log", "ab")
    proc = subprocess.Popen(
        [str(rt.PYTHON), str(SOAK_DIR / "infra_daemon.py")],
        cwd=SOAK_DIR, stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
    )
    (RESULTS / "infra.pid").write_text(str(proc.pid))
    for _ in range(120):
        try:
            if redis_lib.Redis(port=rt.REDIS_PORT, socket_timeout=3).ping():
                print(f"infra up pid={proc.pid}", flush=True)
                return proc
        except Exception:
            pass
        if proc.poll() is not None:
            raise RuntimeError(f"infra daemon exited rc={proc.returncode}")
        time.sleep(1)
    raise RuntimeError("infra did not come up")


def create_tasks(specs):
    """specs: list of (label, steps, sleep). Returns {label: task_id}."""
    env = rt.tier_env(TIER, CFG, LONG_LABEL)
    specs_json = json.dumps(specs)
    code = f"""
import json, uuid
from app.core.config import load_settings
from app.core.runtime import bind_runtime, create_runtime_resources
from app.db.models import ChatSession, UserAccount
from app.services.persistence import create_codeagent_task
from app.services.codeagent_dispatch_outbox import flush_task_dispatch_outbox
from app.services.task_queue import enqueue_codeagent_task

specs = json.loads({specs_json!r})
r = create_runtime_resources(load_settings())
with bind_runtime(r), r.session_factory() as db:
    user = db.query(UserAccount).filter_by(username="soak").one_or_none()
    if user is None:
        user = UserAccount(username="soak", password_hash="unused", role="developer",
                           tenant_id="soak", permission_tags=["public"])
        db.add(user)
    session = ChatSession(owner_username="soak", tenant_id="soak", title="T3")
    db.add(session)
    db.commit()
    for label, steps, sleep_s in specs:
        task = create_codeagent_task(
            db, session.id, "soak",
            f"SOAKSPEC label={{label}} steps={{steps}} sleep={{sleep_s}} "
            "run slow_probe steps sequentially and report completion.",
            agent_name="general", tenant_id="soak", permission_tags=["public"],
            sandbox_binding_id=str(uuid.uuid4()),
        )
        flush_task_dispatch_outbox(db, publisher=enqueue_codeagent_task, task_id=task.id, limit=1)
        print("TASK", label, task.id, flush=True)
"""
    r = subprocess.run([str(rt.PYTHON), "-c", code], cwd=rt.REPO, env=env,
                       capture_output=True, text=True, timeout=300)
    if r.returncode != 0:
        raise RuntimeError(f"task creation failed: {r.stderr[-3000:]}")
    out = {}
    for line in r.stdout.splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[0] == "TASK":
            out[parts[1]] = parts[2]
    if len(out) != len(specs):
        raise RuntimeError(f"expected {len(specs)} tasks, got {out}")
    return out


def rss_kb(pid):
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    except Exception:
        return None
    return None


def main():
    RESULTS.mkdir(parents=True, exist_ok=True)
    state_path = RESULTS / "state.json"
    if state_path.exists() and json.loads(state_path.read_text()).get("finished"):
        print("T3 already finished")
        return
    infra = ensure_infra()
    rt.ensure_db_and_policy()
    import psycopg

    with psycopg.connect(rt.soak_dsn(), autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM soak_counter WHERE run_label LIKE 'T3-%'")
    env = rt.tier_env(TIER, CFG, LONG_LABEL)
    r = subprocess.run([str(rt.PYTHON), "-c", "import app; print(app.__file__)"],
                       cwd=rt.REPO, env=env, capture_output=True, text=True, timeout=60)
    print("app from:", r.stdout.strip(), flush=True)

    workers = []
    state = {"tier": TIER, "run_id": RUN_ID, "long_label": LONG_LABEL,
             "short_labels": SHORT_LABELS, "cfg": CFG, "finished": False,
             "infra": "fakeredis TcpFakeServer + embedded PostgreSQL (pgserver)"}
    try:
        # Workers first, then long task; shorts enqueued once long is running.
        for tag in ("a", "b"):
            w = rt.start_worker(TIER, CFG, tag, LONG_LABEL)
            workers.append(w)
            state[f"worker_{tag}_pid"] = w.pid
        long_ids = create_tasks([(LONG_LABEL, 30, 30)])
        long_id = long_ids[LONG_LABEL]
        state["long_task_id"] = long_id
        state["long_enqueued_at"] = time.time()
        print(f"long task {long_id} workers={[w.pid for w in workers]}", flush=True)
        # Wait until long is running.
        for _ in range(60):
            rows = rt.db_query("SELECT status FROM codeagent_tasks WHERE id=%s", (long_id,))
            if rows and rows[0]["status"] == "running":
                break
            time.sleep(2)
        state["long_running_at"] = time.time()
        short_ids = create_tasks([(label, 2, 12) for label in SHORT_LABELS])
        state["short_task_ids"] = short_ids
        state["shorts_enqueued_at"] = time.time()
        state_path.write_text(json.dumps(state, indent=2, default=str))
        print(f"20 short tasks enqueued at +{state['shorts_enqueued_at']-state['long_running_at']:.1f}s after long running", flush=True)

        all_ids = [long_id] + [short_ids[l] for l in SHORT_LABELS]
        samples_path = RESULTS / "samples.csv"
        fields = ["ts", "elapsed_s", "long_status", "long_lease_remaining",
                  "long_cp_version", "long_cp_bytes", "long_completed_steps",
                  "shorts_queued", "shorts_running", "shorts_completed",
                  "shorts_failed", "attempts_total", "completed_total",
                  "db_connections", "db_bytes", "worker_a_rss_kb", "worker_b_rss_kb"]
        start = time.time()
        lease_min = None
        with open(samples_path, "w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
            writer.writeheader()
            while time.time() - start < 1500:
                row = {"ts": datetime.now(timezone.utc).isoformat(),
                       "elapsed_s": round(time.time() - start, 1)}
                t = rt.db_query(
                    "SELECT status, EXTRACT(EPOCH FROM (lease_expires_at-now())) AS lease "
                    "FROM codeagent_tasks WHERE id=%s", (long_id,))
                if t:
                    row["long_status"] = t[0]["status"]
                    row["long_lease_remaining"] = t[0]["lease"]
                    if t[0]["status"] == "running" and t[0]["lease"] is not None:
                        lease_min = t[0]["lease"] if lease_min is None else min(lease_min, t[0]["lease"])
                cp = rt.db_query(
                    "SELECT checkpoint_version, pg_column_size(state) AS b "
                    "FROM codeagent_task_checkpoints WHERE task_id=%s "
                    "ORDER BY checkpoint_version DESC LIMIT 1", (long_id,))
                if cp:
                    row["long_cp_version"] = cp[0]["checkpoint_version"]
                    row["long_cp_bytes"] = cp[0]["b"]
                st = rt.db_query(
                    "SELECT status, count(*) AS n FROM codeagent_tasks "
                    "WHERE id = ANY(%s) GROUP BY status",
                    ([short_ids[l] for l in SHORT_LABELS],))
                counts = {r_["status"]: r_["n"] for r_ in st}
                row["shorts_queued"] = counts.get("queued", 0)
                row["shorts_running"] = counts.get("running", 0)
                row["shorts_completed"] = counts.get("completed", 0)
                row["shorts_failed"] = counts.get("failed", 0) + counts.get("cancelled", 0)
                c = rt.db_query(
                    "SELECT (SELECT count(*) FROM soak_counter WHERE run_label=%s AND phase='completed') AS lc, "
                    "(SELECT count(*) FROM soak_counter WHERE run_label LIKE 'T3-%%' AND phase='attempt') AS att, "
                    "(SELECT count(*) FROM soak_counter WHERE run_label LIKE 'T3-%%' AND phase='completed') AS comp, "
                    "(SELECT count(*) FROM pg_stat_activity WHERE datname=current_database()) AS conns, "
                    "pg_database_size(current_database()) AS db_bytes",
                    (LONG_LABEL,))
                if c:
                    row["long_completed_steps"] = c[0]["lc"]
                    row["attempts_total"] = c[0]["att"]
                    row["completed_total"] = c[0]["comp"]
                    row["db_connections"] = c[0]["conns"]
                    row["db_bytes"] = c[0]["db_bytes"]
                row["worker_a_rss_kb"] = rss_kb(workers[0].pid)
                row["worker_b_rss_kb"] = rss_kb(workers[1].pid)
                writer.writerow(row)
                f.flush()
                print(f"[T3] +{row['elapsed_s']:.0f}s long={row.get('long_status')} "
                      f"steps={row.get('long_completed_steps')} lease={row.get('long_lease_remaining')} "
                      f"shorts q/r/c={row['shorts_queued']}/{row['shorts_running']}/{row['shorts_completed']} "
                      f"conns={row.get('db_connections')}", flush=True)
                shorts_done = row["shorts_completed"] + row["shorts_failed"] >= 20
                if row.get("long_status") in ("completed", "failed", "cancelled") and shorts_done:
                    break
                time.sleep(10)

        # Per-task timing from events + counter.
        timing = rt.db_query(
            "SELECT t.id, t.topic, t.status, t.retry_count, t.last_error, t.final_report, "
            "EXTRACT(EPOCH FROM t.created_at) AS created_epoch, "
            "(SELECT EXTRACT(EPOCH FROM min(e.created_at)) FROM codeagent_task_events e "
            " WHERE e.task_id=t.id AND e.event='task_running') AS running_epoch, "
            "(SELECT EXTRACT(EPOCH FROM max(e.created_at)) FROM codeagent_task_events e "
            " WHERE e.task_id=t.id AND e.event IN ('task_completed','completed')) AS done_epoch "
            "FROM codeagent_tasks t WHERE t.id = ANY(%s)", (all_ids,))
        label_by_id = {long_id: LONG_LABEL, **{v: k for k, v in short_ids.items()}}
        per_task = []
        for t in timing:
            label = label_by_id.get(t["id"], t["id"])
            wait = (t["running_epoch"] - t["created_epoch"]) if t["running_epoch"] and t["created_epoch"] else None
            exec_s = (t["done_epoch"] - t["running_epoch"]) if t["done_epoch"] and t["running_epoch"] else None
            per_task.append({"label": label, "task_id": t["id"], "status": t["status"],
                             "retry_count": t["retry_count"], "last_error": t["last_error"],
                             "final_report": t["final_report"],
                             "wait_s": round(wait, 1) if wait is not None else None,
                             "exec_s": round(exec_s, 1) if exec_s is not None else None})
        per_task.sort(key=lambda x: x["label"])
        shorts = [p for p in per_task if p["label"] != LONG_LABEL]
        long_rec = next((p for p in per_task if p["label"] == LONG_LABEL), {})
        waits = sorted(p["wait_s"] for p in shorts if p["wait_s"] is not None)
        execs = sorted(p["exec_s"] for p in shorts if p["exec_s"] is not None)
        dup = rt.db_query(
            "SELECT run_label, step, phase, count(*) AS n FROM soak_counter "
            "WHERE run_label LIKE 'T3-%%' GROUP BY run_label, step, phase HAVING count(*)>1")
        counter_totals = rt.db_query(
            "SELECT phase, count(*) AS n FROM soak_counter WHERE run_label LIKE 'T3-%%' GROUP BY phase")
        summary = {
            "tier": TIER, "run_id": RUN_ID,
            "long": long_rec,
            "shorts_completed": sum(1 for p in shorts if p["status"] == "completed"),
            "shorts_total": len(shorts),
            "short_wait_s": {"min": waits[0] if waits else None,
                             "median": statistics.median(waits) if waits else None,
                             "max": waits[-1] if waits else None},
            "short_exec_s": {"min": execs[0] if execs else None,
                             "median": statistics.median(execs) if execs else None,
                             "max": execs[-1] if execs else None},
            "long_lease_min_s": lease_min,
            "duplicates": dup,
            "counter_totals": {r_["phase"]: r_["n"] for r_ in counter_totals},
            "per_task": per_task,
            "wall_s": round(time.time() - start, 1),
        }
        (RESULTS / "summary.json").write_text(json.dumps(summary, indent=2, default=str))
        md = [
            "# T3 小结", "",
            f"- long: status={long_rec.get('status')} exec_s={long_rec.get('exec_s')} "
            f"report={long_rec.get('final_report')}",
            f"- shorts completed: {summary['shorts_completed']}/{summary['shorts_total']}",
            f"- short wait_s min/median/max: {summary['short_wait_s']}",
            f"- short exec_s min/median/max: {summary['short_exec_s']}",
            f"- long lease_min_s (while running): {lease_min}",
            f"- counter totals: {summary['counter_totals']}",
            f"- duplicates: {dup}",
            f"- wall_s: {summary['wall_s']}",
            "", "## per-task", "",
            "| label | status | wait_s | exec_s | retry |",
            "|---|---|---|---|---|",
        ]
        for p in per_task:
            md.append(f"| {p['label']} | {p['status']} | {p['wait_s']} | {p['exec_s']} | {p['retry_count']} |")
        (RESULTS / "summary.md").write_text("\n".join(md) + "\n")
        state.update({"finished": True, "finished_at": time.time(), "summary": summary})
        state_path.write_text(json.dumps(state, indent=2, default=str))
        print(json.dumps({k: summary[k] for k in
                          ("shorts_completed", "short_wait_s", "short_exec_s",
                           "long_lease_min_s", "duplicates", "counter_totals", "wall_s")},
                         default=str), flush=True)
        print("long:", long_rec.get("status"), long_rec.get("final_report"), flush=True)
    finally:
        for w in workers:
            try:
                os.killpg(w.pid, signal.SIGTERM)
            except Exception:
                pass


if __name__ == "__main__":
    main()
