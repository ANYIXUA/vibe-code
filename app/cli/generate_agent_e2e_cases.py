"""Generate untrusted local-model E2E candidates; never approve them."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from app.evals.agent_e2e_generation import generate_candidate_batch
from app.evals.agent_e2e_local_model import LocalToolCallingModel
from app.evals.agent_e2e_schema import SCHEMA_VERSION, load_catalog


DEFAULT_CATALOG = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "agent_e2e_cases.v1.json"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create pending-review Agent E2E candidate cases")
    parser.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--model-base-url", required=True, help="HTTP loopback OpenAI-compatible /v1 endpoint")
    parser.add_argument("--model", required=True, help="fixed installed local model identifier")
    parser.add_argument("--count", type=int, default=10)
    parser.add_argument("--timeout", type=float, default=30.0)
    args = parser.parse_args(argv)
    if args.output.resolve() == args.catalog.resolve():
        parser.error("candidate output cannot overwrite the seed catalog")
    if args.output.exists():
        parser.error("output already exists; supply a new candidate filename")
    catalog = load_catalog(args.catalog)
    model = LocalToolCallingModel(args.model_base_url, args.model, args.timeout)
    result = generate_candidate_batch(catalog.cases, model, args.count)
    payload = {"schema": SCHEMA_VERSION, "scenarios": list(result.scenarios)}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as stream:
        json.dump(payload, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    print(json.dumps({"output": str(args.output), "accepted_pending_review": len(result.scenarios),
                      "rejected_invalid": result.rejected_invalid,
                      "rejected_duplicate": result.rejected_duplicate,
                      "officially_scored": 0}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
