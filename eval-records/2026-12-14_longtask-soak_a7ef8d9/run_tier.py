"""Long-task soak controller: one tier per invocation, state落盘, resumable checks.

Usage: run_tier.py <TIER>   TIER in PREFLIGHT|T0|T1a|T1b|T1c|T2|T3
"""
from __future__ import annotations

import csv
import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse, urlunparse

SOAK_DIR = Path(__file__).resolve().parent
REPO = Path.home() / "workspace/vibe-code-a7ef8d9"
PYTHON = Path.home() / "workspace/vibe-code/.venv-eval/bin/python"
RESULTS = SOAK_DIR / "results"
REDIS_PORT = 6399

TIERS = {
    # deadline, sleep, steps, fault
    "PREFLIGHT": dict(deadline=300, sleep=1, steps=3, fault=None),
    "T0": dict(deadline=600, sleep=20, steps=15, fault=None),
    "T1a": dict(deadline=1800, sleep=30, steps=55, fault="kill"),
    "T1b": dict(deadline=1800, sleep=30, steps=55, fault="cancel"),
    "T1c": dict(deadline=1800, sleep=30, steps=55, fault="confirm"),
    "T2": dict(deadline=3600, sleep=40, steps=100, fault=None),
}
FAULT_AT = 600.0       # seconds after task start running
CONFIRM_HOLD = 600.0   # T1c waiting hold
ASK_STEP = 19          # T1c confirmation gate step (~10 min in)


def soak_dsn() -> str:
    local = SOAK_DIR / "soak_dsn.txt"
    if local.exists():
        return local.read_text().strip()
    admin = (Path.home() / "workspace/eval-phase2/.pg_admin_url").read_text().strip()
    p = urlparse(admin)
    return urlunparse(p._replace(path="/codeagent_soak"))


def admin_dsn() -> str:
    local = SOAK_DIR / "soak_dsn.txt"
    if local.exists():
        return local.read_text().strip()
    return (Path.home() / "workspace/eval-phase2/.pg_admin_url").read_text().strip()


def tier_env(tier: str, cfg: dict, label: str | None = None) -> dict:
    env = dict(os.environ)
    env.update(
        PYTHONPATH=f"{SOAK_DIR}:{REPO}",
        SOAK_ENABLED="1",
        SOAK_RUN_LABEL=label or tier,
        SOAK_STEPS=str(cfg["steps"]),
        SOAK_SLEEP_SECONDS=str(cfg["sleep"]),
        SOAK_MODEL_DELAY="2",
        SOAK_DSN=soak_dsn(),
        APP_ENV="test",
        DATABASE_URL=soak_dsn(),
        REDIS_HOST="127.0.0.1",
        REDIS_PORT=str(REDIS_PORT),
        REDIS_DB="0",
        RBAC_ENFORCED="true",
        RBAC_POLICY_PATH=str(SOAK_DIR / "rbac_policy_soak.json"),
        CODEAGENT_AGENT_DEADLINE_SECONDS=str(cfg["deadline"]),
        CODEAGENT_AGENT_MODEL_TIMEOUT_SECONDS="60",
        CODEAGENT_MCP_CALL_TIMEOUT_SECONDS="120",
        CODEAGENT_CONFIRMATION_SECRET="<local-test-value-redacted>",
        JWT_SECRET_KEY="<local-test-value-redacted>",
        ALERT_WEBHOOK_TOKEN="<local-test-value-redacted>",
        CODEAGENT_CONFIRMATION_TTL_SECONDS="3600",
        CODEAGENT_RUNNING_TIMEOUT_SECONDS="300",
        CODEAGENT_RECOVERY_INTERVAL_SECONDS="10",
        CODEAGENT_MAX_RETRIES="3",
        CODEAGENT_RETRY_BACKOFF_SECONDS="2",
        LOG_LEVEL="INFO",
    )
    if cfg["fault"] == "confirm":
        env["SOAK_ASK_STEP"] = str(ASK_STEP)
    # Never leak real model credentials into soak processes.
    for key in list(env):
        if "API_KEY" in key:
            env.pop(key, None)
    return env


def ensure_redis():
    try:
        import redis as redis_lib

        if redis_lib.Redis(port=REDIS_PORT, socket_timeout=3).ping():
            return
    except Exception:
        pass
    r = subprocess.run(["redis-cli", "-p", str(REDIS_PORT), "ping"],
                       capture_output=True, text=True, timeout=10)
    if "PONG" in r.stdout:
        return
    data_dir = SOAK_DIR / "redis-data"
    data_dir.mkdir(exist_ok=True)
    subprocess.run(
        ["redis-server", "--port", str(REDIS_PORT), "--daemonize", "yes",
         "--dir", str(data_dir), "--save", "", "--appendonly", "no",
         "--protected-mode", "no"],
        check=True, timeout=30,
    )
    for _ in range(50):
        r = subprocess.run(["redis-cli", "-p", str(REDIS_PORT), "ping"],
                           capture_output=True, text=True, timeout=10)
        if "PONG" in r.stdout:
            return
        time.sleep(0.2)
    raise RuntimeError("redis did not start")


def ensure_db_and_policy():
    import psycopg

    with psycopg.connect(admin_dsn(), autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_database WHERE datname='codeagent_soak'")
            if not cur.fetchone():
                cur.execute("CREATE DATABASE codeagent_soak")
    # RBAC policy: copy of repo policy + slow_probe allow for developer/user.
    policy = json.loads((REPO / "config/rbac_policy.json").read_text())
    for role in ("developer", "user", "operator"):
        policy["roles"][role]["tools"]["slow_probe"] = "allow"
    (SOAK_DIR / "rbac_policy_soak.json").write_text(json.dumps(policy, ensure_ascii=False, indent=2))
    # Tables via a short setup process with soak env (imports app from REPO).
    env = tier_env("SETUP", TIERS["PREFLIGHT"])
    code = (
        "import app.db.models as m\n"
        "from app.core.config import load_settings\n"
        "from app.core.runtime import create_runtime_resources\n"
        "r = create_runtime_resources(load_settings())\n"
        "m.Base.metadata.create_all(r.engine)\n"
        "print('tables ok', r.engine.url.database)\n"
    )
    r = subprocess.run([str(PYTHON), "-c", code], cwd=REPO, env=env,
                       capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise RuntimeError(f"table setup failed: {r.stderr[-2000:]}")
    with psycopg.connect(soak_dsn(), autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "CREATE TABLE IF NOT EXISTS soak_counter ("
                "id BIGSERIAL PRIMARY KEY, run_label TEXT, task_id TEXT, "
                "step INT, phase TEXT, created_at TIMESTAMPTZ DEFAULT now())"
            )


def create_task(tier: str, cfg: dict, label: str) -> str:
    """Create user/session/task via app services and dispatch to Redis."""
    env = tier_env(tier, cfg, label)
    code = f"""
import uuid
from app.core.config import load_settings
from app.core.runtime import bind_runtime, create_runtime_resources
from app.db.models import ChatSession, UserAccount
from app.services.persistence import create_codeagent_task
from app.services.codeagent_dispatch_outbox import flush_task_dispatch_outbox
from app.services.task_queue import enqueue_codeagent_task

r = create_runtime_resources(load_settings())
with bind_runtime(r), r.session_factory() as db:
    user = db.query(UserAccount).filter_by(username="soak").one_or_none()
    if user is None:
        user = UserAccount(username="soak", password_hash="unused", role="developer",
                           tenant_id="soak", permission_tags=["public"])
        db.add(user)
    session = ChatSession(owner_username="soak", tenant_id="soak", title="{tier}")
    db.add(session)
    db.commit()
    task = create_codeagent_task(
        db, session.id, "soak",
        "SOAK {tier}: run slow_probe steps sequentially and report completion.",
        agent_name="general", tenant_id="soak", permission_tags=["public"],
        sandbox_binding_id=str(uuid.uuid4()),
    )
    flush_task_dispatch_outbox(db, publisher=enqueue_codeagent_task, task_id=task.id, limit=1)
    print("TASK_ID", task.id)
"""
    r = subprocess.run([str(PYTHON), "-c", code], cwd=REPO, env=env,
                       capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise RuntimeError(f"task creation failed: {r.stderr[-3000:]}")
    for line in r.stdout.splitlines():
        if line.startswith("TASK_ID"):
            return line.split()[1]
    raise RuntimeError(f"no task id in output: {r.stdout[-500:]}")


def start_worker(tier: str, cfg: dict, tag: str, label: str) -> subprocess.Popen:
    log = open(RESULTS / tier / f"worker_{tag}.log", "ab")
    proc = subprocess.Popen(
        [str(PYTHON), str(SOAK_DIR / "worker_main.py")],
        cwd=REPO, env=tier_env(tier, cfg, label),
        stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
    )
    (RESULTS / tier / f"worker_{tag}.pid").write_text(str(proc.pid))
    return proc


def db_query(sql, params=()):
    import psycopg

    with psycopg.connect(soak_dsn(), connect_timeout=10) as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            cols = [d.name for d in cur.description] if cur.description else []
            rows = cur.fetchall()
    return [dict(zip(cols, row)) for row in rows]


def sample(task_id: str, tier: str, worker_pid: int | None, label: str) -> dict:
    now = datetime.now(timezone.utc)
    row = {"ts": now.isoformat(), "tier": tier}
    t = db_query(
        "SELECT status, retry_count, execution_claim_id, "
        "EXTRACT(EPOCH FROM (lease_expires_at - now())) AS lease_remaining, "
        "cancel_requested_at, last_error FROM codeagent_tasks WHERE id=%s",
        (task_id,),
    )
    if t:
        row.update(t[0])
        row["has_claim"] = bool(row.pop("execution_claim_id", None))
    cp = db_query(
        "SELECT checkpoint_version, pg_column_size(state) AS state_bytes, "
        "state->>'elapsed_seconds' AS elapsed_seconds, "
        "state->>'next_turn' AS next_turn "
        "FROM codeagent_task_checkpoints WHERE task_id=%s "
        "ORDER BY checkpoint_version DESC LIMIT 1",
        (task_id,),
    )
    if cp:
        row.update({f"cp_{k}": v for k, v in cp[0].items()})
    counts = db_query(
        "SELECT (SELECT count(*) FROM codeagent_task_events WHERE task_id=%s) AS events, "
        "(SELECT count(*) FROM codeagent_tool_calls WHERE task_id=%s) AS tool_calls, "
        "(SELECT count(*) FROM soak_counter WHERE run_label=%s AND phase='attempt') AS attempts, "
        "(SELECT count(*) FROM soak_counter WHERE run_label=%s AND phase='completed') AS completed_steps, "
        "pg_database_size(current_database()) AS db_bytes",
        (task_id, task_id, label, label),
    )
    if counts:
        row.update(counts[0])
    if worker_pid:
        try:
            status = Path(f"/proc/{worker_pid}/status").read_text()
            for line in status.splitlines():
                if line.startswith("VmRSS:"):
                    row["worker_rss_kb"] = int(line.split()[1])
            row["worker_alive"] = True
        except Exception:
            row["worker_alive"] = False
    return row


def fault_action(tier: str, cfg: dict, task_id: str, worker: subprocess.Popen, state: dict, label: str):
    fault = cfg["fault"]
    env = tier_env(tier, cfg, label)
    if fault == "kill":
        os.killpg(worker.pid, signal.SIGKILL)
        state["killed_at"] = time.time()
        time.sleep(2)
        new_worker = start_worker(tier, cfg, "b", label)
        state["worker_b_pid"] = new_worker.pid
        return new_worker
    if fault == "cancel":
        code = f"""
from app.core.config import load_settings
from app.core.runtime import bind_runtime, create_runtime_resources
from app.services.persistence import get_task_by_id, request_codeagent_task_cancel
r = create_runtime_resources(load_settings())
with bind_runtime(r), r.session_factory() as db:
    task = get_task_by_id(db, "{task_id}")
    request_codeagent_task_cancel(db, task)
    print("cancel requested", task.status)
"""
        r = subprocess.run([str(PYTHON), "-c", code], cwd=REPO, env=env,
                           capture_output=True, text=True, timeout=120)
        state["cancel_requested_at"] = time.time()
        state["cancel_output"] = (r.stdout + r.stderr)[-500:]
        return worker
    return worker


def confirm_task(tier: str, cfg: dict, task_id: str, label: str) -> dict:
    """Approve the pending confirmation, mirroring the API route logic."""
    env = tier_env(tier, cfg, label)
    code = f"""
import json
from app.core.config import load_settings
from app.core.runtime import bind_runtime, create_runtime_resources
from app.db.models import CodeAgentTaskEvent, CodeAgentToolCall
from app.services.codeagent_confirmation import validate_persisted_confirmation
from app.services.codeagent_dispatch_outbox import flush_task_dispatch_outbox, stage_task_dispatch
from app.services.codeagent_tool_call_store import transition_tool_call
from app.services.persistence import get_task_by_id, update_codeagent_task_queued_after_confirmation
from app.services.task_queue import enqueue_codeagent_task

r = create_runtime_resources(load_settings())
with bind_runtime(r), r.session_factory() as db:
    task = get_task_by_id(db, "{task_id}")
    events = db.query(CodeAgentTaskEvent).filter_by(task_id=task.id).order_by(
        CodeAgentTaskEvent.sequence.desc()).limit(50).all()
    token = tool_call_id = None
    for e in events:
        payload = e.payload or {{}}
        for src in (payload, payload.get("result") or {{}}, (payload.get("result") or {{}}).get("confirmation") or {{}}):
            if isinstance(src, dict) and src.get("confirmation_token"):
                token = src["confirmation_token"]
                tool_call_id = src.get("tool_call_id")
                break
        if token:
            break
    print("token_found", bool(token), "tool_call_id", tool_call_id)
    tool_call = db.query(CodeAgentToolCall).filter_by(
        task_id=task.id, tenant_id=task.tenant_id, tool_call_id=tool_call_id).one()
    validate_persisted_confirmation(token, tool_call, "soak",
                                    r.settings.codeagent_confirmation_secret)
    update_codeagent_task_queued_after_confirmation(db, task, required_claim_id=None, commit=False)
    transition_tool_call(db, tenant_id=task.tenant_id, task_id=task.id,
                         tool_call_id=tool_call.tool_call_id,
                         expected_status="waiting_confirmation", expected_claim_id=None,
                         next_status="approved",
                         result_summary=dict(tool_call.result_summary or {{}}),
                         confirmation_token_hash=None, confirmation_expires_at=None,
                         commit=False, max_attempts=1)
    stage_task_dispatch(db, task, "human_confirmation_approved")
    db.commit()
    flush_task_dispatch_outbox(db, publisher=enqueue_codeagent_task, task_id=task.id, limit=1)
    print("confirmed", task.status)
"""
    r = subprocess.run([str(PYTHON), "-c", code], cwd=REPO, env=env,
                       capture_output=True, text=True, timeout=120)
    return {"rc": r.returncode, "output": (r.stdout + r.stderr)[-1000:]}


def run_tier(tier: str) -> dict:
    cfg = TIERS[tier]
    tier_dir = RESULTS / tier
    tier_dir.mkdir(parents=True, exist_ok=True)
    state_path = tier_dir / "state.json"
    if state_path.exists():
        prev = json.loads(state_path.read_text())
        if prev.get("finished"):
            print(f"{tier} already finished: {prev.get('final_status')}")
            return prev
    # Clean counter rows for a fresh run of this tier.
    import psycopg

    with psycopg.connect(soak_dsn(), autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM soak_counter WHERE run_label=%s", (tier,))
    label = f"{tier}-{int(time.time())}"
    task_id = create_task(tier, cfg, label)
    worker = start_worker(tier, cfg, "a", label)
    state = {"tier": tier, "task_id": task_id, "cfg": cfg,
             "worker_a_pid": worker.pid, "run_label": label, "created_at": time.time(), "finished": False}
    state_path.write_text(json.dumps(state, indent=2, default=str))
    print(f"{tier} task={task_id} worker={worker.pid}", flush=True)

    samples_path = tier_dir / "samples.csv"
    writer = None
    csv_file = open(samples_path, "w", newline="")
    started_running = None
    fault_done = False
    confirm_at = None
    deadline_wall = time.time() + cfg["deadline"] + 1800  # generous outer bound
    final = None
    while time.time() < deadline_wall:
        row = sample(task_id, tier, worker.pid if worker.poll() is None else None, label)
        if writer is None:
            fields = ["ts", "tier", "status", "retry_count", "lease_remaining",
                      "cancel_requested_at", "last_error", "has_claim",
                      "cp_checkpoint_version", "cp_state_bytes", "cp_elapsed_seconds",
                      "cp_next_turn", "events", "tool_calls", "attempts",
                      "completed_steps", "db_bytes", "worker_rss_kb", "worker_alive"]
            writer = csv.DictWriter(csv_file, fieldnames=fields, extrasaction="ignore")
            writer.writeheader()
        writer.writerow(row)
        csv_file.flush()
        status = row.get("status")
        print(f"[{tier}] {row['ts'][11:19]} status={status} done={row.get('completed_steps')} "
              f"lease={row.get('lease_remaining')} cp_v={row.get('cp_checkpoint_version')} "
              f"cp_bytes={row.get('cp_state_bytes')} rss_kb={row.get('worker_rss_kb')}", flush=True)
        if status == "running" and started_running is None:
            started_running = time.time()
            state["started_running_at"] = started_running
            state_path.write_text(json.dumps(state, indent=2, default=str))
        elapsed = time.time() - started_running if started_running else 0
        if cfg["fault"] in ("kill", "cancel") and not fault_done and elapsed >= FAULT_AT:
            worker = fault_action(tier, cfg, task_id, worker, state, label)
            fault_done = True
            state_path.write_text(json.dumps(state, indent=2, default=str))
            print(f"[{tier}] fault injected: {cfg['fault']}", flush=True)
        if cfg["fault"] == "confirm":
            if status == "waiting_confirmation" and confirm_at is None:
                confirm_at = time.time() + CONFIRM_HOLD
                state["waiting_since"] = time.time()
                state["cp_elapsed_at_wait"] = row.get("cp_elapsed_seconds")
                state_path.write_text(json.dumps(state, indent=2, default=str))
                print(f"[{tier}] waiting_confirmation; hold {CONFIRM_HOLD}s", flush=True)
            if confirm_at and time.time() >= confirm_at and not fault_done:
                result = confirm_task(tier, cfg, task_id, label)
                state["confirm_result"] = result
                state["confirmed_at"] = time.time()
                fault_done = True
                state_path.write_text(json.dumps(state, indent=2, default=str))
                print(f"[{tier}] confirm result: {result}", flush=True)
        if status in ("completed", "failed", "cancelled"):
            final = row
            break
        time.sleep(10)
    # Final snapshot + task record.
    task_rows = db_query(
        "SELECT status, retry_count, last_error, final_report, "
        "EXTRACT(EPOCH FROM (updated_at - created_at)) AS wall_seconds "
        "FROM codeagent_tasks WHERE id=%s", (task_id,))
    events = db_query(
        "SELECT event, count(*) AS n FROM codeagent_task_events WHERE task_id=%s GROUP BY event",
        (task_id,))
    counter = db_query(
        "SELECT step, phase, count(*) AS n FROM soak_counter WHERE run_label=%s "
        "GROUP BY step, phase ORDER BY step, phase", (label,))
    state.update({
        "finished": True,
        "finished_at": time.time(),
        "final_status": task_rows[0]["status"] if task_rows else None,
        "task": task_rows[0] if task_rows else None,
        "event_counts": {e["event"]: e["n"] for e in events},
        "counter": counter,
        "wall_from_running": (time.time() - started_running) if started_running else None,
    })
    state_path.write_text(json.dumps(state, indent=2, default=str))
    csv_file.close()
    # Stop worker(s).
    for pid in {state.get("worker_a_pid"), state.get("worker_b_pid")}:
        if pid:
            try:
                os.killpg(pid, signal.SIGTERM)
            except Exception:
                pass
    print(f"{tier} finished status={state['final_status']} wall={state['wall_from_running']}")
    return state


def main():
    tier = sys.argv[1]
    RESULTS.mkdir(parents=True, exist_ok=True)
    ensure_redis()
    ensure_db_and_policy()
    # Verify code path origin.
    env = tier_env(tier, TIERS[tier])
    r = subprocess.run([str(PYTHON), "-c", "import app; print(app.__file__)"],
                       cwd=REPO, env=env, capture_output=True, text=True, timeout=60)
    print("app from:", r.stdout.strip(), r.stderr.strip()[-200:])
    run_tier(tier)


if __name__ == "__main__":
    main()
