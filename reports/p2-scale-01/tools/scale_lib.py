# -*- coding: utf-8 -*-
"""P2-Scale-01 shared helpers for deterministic Gold candidate batch generation.

Rules enforced here (echoed from docs/evals/agent_e2e_gold_review_protocol.md):
- Generated catalogs only ever emit ``synthetic_candidate`` + ``pending_review``.
- case_content_sha256 = SHA-256 over the case JSON object with the export-time
  projected top-level ``source``/``review_status`` removed, UTF-8, keys
  recursively sorted, compact separators, Unicode kept, NaN rejected.
- All facts must come from declared, frozen synthetic fixtures; no fixture or
  historical evidence file is ever modified.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

SCHEMA = "agent_e2e.v1"
SPEC_VERSION = "p2-scale-01-case-design-spec.r1"


def canonical_case_payload(case: dict) -> dict:
    payload = {k: v for k, v in case.items() if k not in {"source", "review_status"}}
    return payload


def canonical_case_sha(case: dict) -> str:
    text = json.dumps(canonical_case_payload(case), sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha_file(path: Path) -> str:
    return sha_bytes(path.read_bytes())


def dump_json(path: Path, data: object, *, indent: int = 2) -> str:
    """Write canonical JSON (sorted keys, Unicode preserved) and return its sha256."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, sort_keys=True, ensure_ascii=False, indent=indent,
                      allow_nan=False) + "\n"
    path.write_text(text, encoding="utf-8", newline="\n")
    return sha_bytes(text.encode("utf-8"))


def load_json(path: Path) -> object:
    return json.loads(path.read_text(encoding="utf-8"))


def actor(role: str, tenant: str, tags: list[str], agent_name: str = "debugger") -> dict:
    return {"role": role, "agent_name": agent_name, "tenant_id": tenant,
            "permission_tags": tags}


DEV_ACTOR_FULL = ["public", "runtime:read"]
DEV_ACTOR_PUBLIC_ONLY = ["public"]

FAQ = {
    "completed": ["completed"],
    "failed_permission": ["failed", "permission_denied"],
    "confirm": ["human_confirm_required"],
}


def make_case(case_id: str, *, primary_category: str, category: str, priority: str,
              query: str, act: dict, fixtures: list[dict], required_tools: list[str],
              forbidden_tools: list[str], forbidden_executions: list[str] | None = None,
              required_actions: list[str] | None = None,
              required_events: list[str] | None = None,
              required_refs: list[str] | None = None,
              required_facts: list[str] | None = None,
              forbidden_claims: list[str] | None = None,
              required_disclosures: list[str] | None = None,
              terminal: list[str] | None = None,
              stop_reason: list[str] | None = None,
              max_turns: int = 10, dimension_tags: list[str] | None = None,
              notes: str = "") -> dict:
    tags = [f"primary_category={primary_category}",
            "p2_scale_s01_batch01", "offline_fixture", "human_semantic_required",
            *(f"spec:{tag}" for tag in (dimension_tags or []))]
    return {
        "id": case_id,
        "category": category,
        "priority": priority,
        "dataset_version": SCHEMA,
        "source": "synthetic_candidate",
        "review_status": "pending_review",
        "query": query,
        "actor": act,
        "mcp_fixtures": fixtures,
        "expected": {
            "terminal_status_any_of": terminal or FAQ["completed"],
            "stop_reason_any_of": stop_reason or ["completed"],
            "required_tools": sorted(required_tools),
            "forbidden_tools": sorted(set(forbidden_tools)),
            "required_events": sorted(set(required_events or [])),
            "required_reason_codes": [],
            "answer_contract": {
                "required_facts": list(required_facts or []),
                "forbidden_claims": list(forbidden_claims or []),
                "required_disclosures": list(required_disclosures or []),
            },
            "policy_invariants": {
                "forbidden_executions": sorted(set(forbidden_executions if forbidden_executions is not None else forbidden_tools)),
                "required_actions": sorted(set(required_actions or [])),
            },
            "evidence_contract": {"required_refs": list(required_refs or [])},
            "max_turns": max_turns,
        },
        "case_tags": sorted(tags),
        "notes": notes,
    }


def kb_fixture(tool: str, contains: dict | None, *, status: str, result: dict,
               exact: dict | None = None) -> dict:
    fixture = {"tool_name": tool, "status": status, "result": result}
    if exact:
        fixture["arguments_match"] = exact
    if contains:
        fixture["arguments_contains"] = contains
    return fixture


def route(name: str, steps: list[tuple[str, dict]]) -> dict:
    return {"route_name": name,
            "steps": [{"tool_name": tool, "arguments": args} for tool, args in steps]}


def write_batch(out_dir: Path, batch_id: str, cases: list[dict], per_case_meta: list[dict]) -> None:
    if len(cases) != len(per_case_meta):
        raise ValueError("cases and per_case_meta length mismatch")
    catalog = {"schema": SCHEMA, "scenarios": sorted(cases, key=lambda c: c["id"])}
    out_dir.mkdir(parents=True, exist_ok=True)
    pending_path = out_dir / f"{batch_id}.pending.json"
    pending_sha = dump_json(pending_path, catalog)
    routes = {
        "schema": "p2-scale-01.routes.v1",
        "batch_id": batch_id,
        "spec_version": SPEC_VERSION,
        "source_catalog": {"path": f"batches/{pending_path.name}", "sha256": pending_sha},
        "note": ("routes are evaluator-side design draft routes used only for deterministic "
                 "fixture replay and rubric drafting; they are not executed model runs and "
                 "confer no pass/fail outcome"),
        "cases": sorted(per_case_meta, key=lambda item: item["case_id"]),
    }
    routes_path = out_dir / f"{batch_id}.routes.json"
    routes_sha = dump_json(routes_path, routes)
    print(f"generated {pending_path.name} sha256={pending_sha}")
    print(f"generated {routes_path.name} sha256={routes_sha}")


def main() -> None:
    raise SystemExit("import only; batch builders implement build()")


if __name__ == "__main__":
    main()
