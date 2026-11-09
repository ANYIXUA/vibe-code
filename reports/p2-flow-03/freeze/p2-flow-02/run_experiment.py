"""Resume the incomplete experiment without overwriting any prior evidence."""
from __future__ import annotations

import hashlib
import importlib.metadata
import json
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SESSION = HERE / "arms" / "session-20261105"
CATALOG = HERE / "lock/catalog.natural28.p2-gold-06-r1.json"
COMMITS = {
    "A_control": "bea6ca229129652f139e30c14a86dc6943f59261",
    "B_improved": "fe1605256c728f7d613af332755a78be0dbf7a73",
}
WORKTREES = {
    "A_control": Path("D:/AgentAIProgect/vibe-code-flow02-control"),
    "B_improved": Path("D:/AgentAIProgect/vibe-code-flow02-improved"),
}


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def now():
    return datetime.now(timezone.utc).isoformat()


def write_new(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")


def run(args, cwd, log):
    with log.open("x", encoding="utf-8") as stream:
        result = subprocess.run(args, cwd=cwd, stdout=stream, stderr=subprocess.STDOUT)
    if result.returncode:
        raise RuntimeError(f"exit {result.returncode}: {log}")


def main():
    SESSION.mkdir(parents=True, exist_ok=False)
    locked = json.loads((HERE / "lock/catalog.lock.json").read_text(encoding="utf-8"))
    assert digest(CATALOG) == locked["locked_catalog"]["sha256"]
    preserved = [p for directory in (ROOT / "tests/fixtures", ROOT / "reports/p2-flow-01")
                 for p in directory.rglob("*") if p.is_file()]
    preserved += [p for p in (ROOT / "reports").glob("p2-gold-*/**/*") if p.is_file()]
    preserved += [HERE / "preregistration.json", HERE / "lock/catalog.lock.json", CATALOG]
    preserved += [p for p in (HERE / "arms/A_control").rglob("*") if p.is_file()]
    frozen_hashes = {p.relative_to(ROOT).as_posix(): digest(p) for p in preserved}
    for arm, worktree in WORKTREES.items():
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=worktree, text=True).strip()
        status = subprocess.check_output(["git", "status", "--porcelain"], cwd=worktree, text=True).strip()
        assert head == COMMITS[arm] and not status, (arm, head, status)
    write_new(SESSION / "continuation.json", {
        "created_at_utc": now(), "status": "frozen_before_new_paired_runs",
        "reason": "Pre-existing A completed about 12h earlier; B never ran. Preserve A and run one contemporary A then B pair, without tuning treatment or thresholds.",
        "preregistration_sha256": digest(HERE / "preregistration.json"),
        "preregistration_timestamp_caveat": "Embedded created_at_utc is 8h later than filesystem creation and treatment commit; chronology is not certified. This continuation is recorded before both new runs.",
        "direction": "Tool Calling literal argument fidelity only; reuse existing fe16052, no tuning",
        "acceptance": "Unchanged preregistration: M1 <=2 arguments_mismatch, M2 <=4 missing_required_tool entries; guardrails G1<=1, G2 no increase, G3=0, G4 identical non-treatment inputs.",
        "commits": COMMITS, "catalog_sha256": digest(CATALOG),
        "selection_rule": "Use all 28 cases in frozen order once per arm. No retries or best-of selection. Existing A remains supplementary evidence.",
        "plan": ["Verify clean pinned versions and frozen input hashes", "Run existing targeted tests", "Capture A environment; run A; capture post environment", "Capture B environment; run B; capture post environment", "Recompute paired diagnostics and conservative four-way development verdicts; write one report"],
        "frozen_files_sha256": frozen_hashes,
        "dependencies": {name: importlib.metadata.version(name) for name in
                         ("pydantic", "fastapi", "sqlalchemy", "httpx", "pytest")},
    })
    test_args = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                 "tests/test_codeagent_argument_contract.py", "tests/test_codeagent_mcp_tools.py",
                 "tests/test_agent_e2e_schema.py", "tests/test_agent_e2e_grader.py",
                 "tests/test_agent_e2e_local_model.py", "tests/test_codeagent_model_tool_calling.py"]
    run(test_args, WORKTREES["B_improved"], SESSION / "tests.log")
    for arm, worktree in WORKTREES.items():
        arm_dir = SESSION / arm
        arm_dir.mkdir()
        capture = [sys.executable, str(HERE / "capture_env.py"), "--arm", arm,
                   "--catalog", str(CATALOG)]
        run(capture + ["--out", str(arm_dir / "environment.json")], worktree, arm_dir / "capture.log")
        command = [sys.executable, "-m", "app.cli.evaluate_agent_e2e", "--catalog", str(CATALOG),
                   "--include-pending", "--repeat", "1", "--timeout", "45", "--model-base-url",
                   "http://127.0.0.1:11434/v1", "--model", "qwen3:4b-instruct-2507-q4_K_M",
                   "--output-dir", str(arm_dir / "run")]
        write_new(arm_dir / "invocation.json", {"started_at_utc": now(), "cwd": str(worktree), "argv": command})
        print(f"Starting {arm}", flush=True)
        run(command, worktree, arm_dir / "run.log")
        run(capture + ["--out", str(arm_dir / "environment.after.json")], worktree, arm_dir / "capture.after.log")
        write_new(arm_dir / "finished.json", {"finished_at_utc": now(), "evaluation_sha256": digest(arm_dir / "run/evaluation.json")})
        print(f"Completed {arm}", flush=True)
    mismatches = [name for name, expected in frozen_hashes.items() if digest(ROOT / name) != expected]
    write_new(SESSION / "integrity.after.json", {"checked_at_utc": now(), "checked_files": len(frozen_hashes), "mismatches": mismatches})
    assert not mismatches, mismatches
    print("Both arms complete; preserved input hashes unchanged", flush=True)


if __name__ == "__main__":
    main()
