"""P2-Flow-02: capture the exact environment of one evaluation arm.

Run with the arm's worktree as the working directory so the imported modules and
the git identity belong to that arm:

    python <this file> --arm A_control --out <path>

Only reads; writes a single JSON file.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ARM_ROOT = Path.cwd().resolve()
sys.path.insert(0, str(ARM_ROOT))

HASHED_FILES = (
    "app/prompts/agent_system.md",
    "app/prompts/exploration.md",
    "app/prompts/finalization.md",
    "app/prompts/turn_budget.md",
    "app/services/codeagent_mcp_tools.py",
    "app/services/codeagent_tools.py",
    "app/services/codeagent_agent_runtime.py",
    "app/services/codeagent_verifier.py",
    "app/services/codeagent_tool_claims.py",
    "app/services/model_gateway.py",
    "app/evals/agent_e2e_grader.py",
    "app/evals/agent_e2e_schema.py",
    "app/evals/agent_e2e_runner.py",
    "app/evals/agent_e2e_local_model.py",
    "app/evals/agent_e2e_fixture.py",
)
CONTRACT_TOOLS = ("grep_search_pattern", "error_code_query", "view_source_code", "log_query")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def git(*args: str) -> str | None:
    try:
        result = subprocess.run(["git", "-C", str(ARM_ROOT), *args],
                                capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def http_json(url: str) -> dict[str, object] | None:
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            decoded = json.loads(response.read().decode("utf-8"))
        return decoded if isinstance(decoded, dict) else None
    except OSError:
        return None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--arm", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--catalog", type=Path, required=True)
    args = parser.parse_args()

    from app.evals.agent_e2e_local_model import LocalToolCallingModel  # noqa: F401  (import proof)
    from app.evals.agent_e2e_schema import SCORER_VERSION, SCHEMA_VERSION
    from app.services.codeagent_mcp_tools import mcp_tool_definitions_as_dicts

    tools = mcp_tool_definitions_as_dicts()
    contract = {tool["name"]: json.dumps(
        {"description": tool["description"], "input_schema": tool["input_schema"]},
        sort_keys=True, ensure_ascii=False) for tool in tools}
    contract_view = {}
    for name in CONTRACT_TOOLS:
        definition = next((tool for tool in tools if tool["name"] == name), None)
        contract_view[name] = {
            "description": definition["description"] if definition else None,
            "properties": (definition["input_schema"].get("properties") if definition else None),
        }

    status = git("status", "--porcelain", "--untracked-files=normal")
    model_tags = http_json("http://127.0.0.1:11434/api/tags") or {}
    ollama_version = http_json("http://127.0.0.1:11434/api/version") or {}

    record = {
        "kind": "p2-flow-02.arm-environment",
        "arm": args.arm,
        "captured_at_utc": datetime.now(timezone.utc).isoformat(),
        "arm_root": str(ARM_ROOT),
        "git": {
            "head": git("rev-parse", "HEAD"),
            "branch": git("rev-parse", "--abbrev-ref", "HEAD"),
            "working_tree_dirty": bool(status),
            "status_porcelain": status,
            "worktree_list": git("worktree", "list"),
        },
        "python": {
            "version": sys.version,
            "executable": sys.executable,
            "platform": platform.platform(),
        },
        "dataset": {"schema_version": SCHEMA_VERSION, "scorer_version": SCORER_VERSION},
        "catalog": {
            "path": str(args.catalog),
            "sha256": sha256_bytes(args.catalog.read_bytes()),
        },
        "source_sha256": {
            rel: (sha256_bytes((ARM_ROOT / rel).read_bytes()) if (ARM_ROOT / rel).exists() else None)
            for rel in HASHED_FILES
        },
        "tool_contract": {
            "tool_count": len(tools),
            "definitions_sha256": sha256_bytes("".join(contract[name] for name in sorted(contract)).encode("utf-8")),
            "declared_literal_arguments": contract_view,
        },
        "model_service": {
            "tags": model_tags.get("models"),
            "ollama_version": ollama_version.get("version"),
        },
        "inference": {
            "temperature": 0.0,
            "parallel_tool_calls": False,
            "seed_sent": False,
            "timeout_seconds_cli": 45.0,
            "runtime_total_timeout_seconds": 60.0,
            "repeats": 1,
        },
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    if args.out.exists():
        raise SystemExit(f"refusing to overwrite {args.out}")
    args.out.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"arm": args.arm, "head": record["git"]["head"],
                      "dirty": record["git"]["working_tree_dirty"],
                      "tool_contract": record["tool_contract"]["definitions_sha256"],
                      "out": str(args.out)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
