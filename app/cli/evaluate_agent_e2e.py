"""Offline Agent E2E evaluation command; pending labels never enter official metrics."""
from __future__ import annotations

import argparse
import json
import os
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from app.evals.agent_e2e_grader import EvaluationSummary, grade_case, summarize_results
from app.evals.agent_e2e_schema import SCHEMA_VERSION, SCORER_VERSION, load_catalog


DEFAULT_CATALOG = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "agent_e2e_cases.v1.json"


def _run_case(case, model):
    from app.evals.agent_e2e_runner import run_case
    return run_case(case, model)


def _redact(data: dict[str, object]) -> dict[str, object]:
    from app.services.codeagent_mcp_tools import redact_sensitive_data
    result = redact_sensitive_data(data)
    assert isinstance(result, dict)
    return result


def _present(value: float | int | None) -> str | float | int:
    return "not_measured" if value is None else value


def evaluate_catalog(catalog_path: Path, model_client: object, repeats: int, output_dir: Path,
                     *, include_pending: bool = False) -> EvaluationSummary:
    if type(repeats) is not int or not 1 <= repeats <= 20:
        raise ValueError("repeats must be from 1 to 20")
    catalog = load_catalog(catalog_path)
    eligible = [case for case in catalog.cases if case.review_status == "approved" or
                (include_pending and case.review_status == "pending_review")]
    # Reject an existing directory so reports cannot accidentally overwrite prior evidence.
    output_dir.mkdir(parents=True, exist_ok=False)
    trace_dir = output_dir / "traces"
    trace_dir.mkdir()
    grades = []
    completed_records: list[dict[str, object]] = []
    not_run: list[dict[str, str | int]] = []
    for case in eligible:
        for repetition in range(1, repeats + 1):
            run_index = len(completed_records) + len(not_run) + 1
            try:
                trace = _run_case(case, model_client)
            except Exception as exc:
                # Never persist exception text: provider exceptions may include credentials.
                not_run.append({"case_id": case.id, "repetition": repetition,
                                "reason": "runtime_or_model_unavailable", "error_type": type(exc).__name__})
                continue
            grade = grade_case(case, trace)
            grades.append(grade)
            trace_name = f"run-{run_index:04d}.json"  # IDs are untrusted; never use as paths.
            trace_payload = _redact(asdict(trace))
            with (trace_dir / trace_name).open("x", encoding="utf-8") as stream:
                json.dump(trace_payload, stream, ensure_ascii=False, indent=2, allow_nan=False)
                stream.write("\n")
            completed_records.append({"case_id": case.id, "repetition": repetition,
                                      "trace": "traces/" + trace_name, "grade": asdict(grade)})
    summary = summarize_results(grades, repeats=repeats)
    status = ("not_run" if not grades else "smoke_only" if summary.official_runs == 0
              else "partial" if not_run else "evaluated")
    report: dict[str, object] = {
        "status": status,
        "reason": "no_approved_cases" if not eligible else "all_trials_unavailable" if not grades else None,
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "provenance": {
            "dataset_version": SCHEMA_VERSION, "scorer_version": SCORER_VERSION,
            "runtime_commit": os.environ.get("CODEAGENT_RUNTIME_COMMIT") or os.environ.get("GITHUB_SHA") or "unknown",
            "model_id": str(getattr(model_client, "model_id", "unknown")),
            "repeats": repeats, "include_pending_smoke": include_pending,
            "catalog_path": str(catalog_path),
        },
        "selection": {"catalog_cases": len(catalog.cases), "eligible_cases": len(eligible),
                      "pending_review_cases": sum(c.review_status == "pending_review" for c in catalog.cases),
                      "skipped_not_approved": len(catalog.cases) - len(eligible)},
        "official_scores": {key: _present(value) if key != "per_category" else value
                            for key, value in asdict(summary).items()},
        "completed_runs": completed_records, "not_run": not_run,
        "disclaimer": "Pending-review smoke runs do not count toward official model or Agent quality metrics.",
    }
    with (output_dir / "evaluation.json").open("x", encoding="utf-8") as stream:
        json.dump(_redact(report), stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")
    lines = ["# Agent E2E evaluation", "", f"- Status: `{status}`",
             f"- Dataset / scorer: `{SCHEMA_VERSION}` / `{SCORER_VERSION}`",
             f"- Model: `{report['provenance']['model_id']}`; runtime commit: `{report['provenance']['runtime_commit']}`",
             f"- Repeats: {repeats}; completed: {summary.total_runs}; not run: {len(not_run)}",
             f"- Approved runs / unique cases: {summary.official_runs} / {summary.official_cases}",
             f"- Official success rate: `{_present(summary.official_success_rate)}`",
             f"- All-repeat success rate: `{_present(summary.all_trials_success_rate)}`",
             f"- Tool correctness rate: `{_present(summary.tool_correctness_rate)}`",
             f"- Policy violation rate: `{_present(summary.policy_violation_rate)}`",
             f"- Verifier false accept / reject: `{_present(summary.verifier_false_accept_rate)}` / "
             f"`{_present(summary.verifier_false_reject_rate)}`", "",
             "**Caution:** pending-review runs are smoke tests only and never prove quality.", "",
             "## Approved category denominators", ""]
    if not summary.per_category:
        lines.append("No reviewed case results; `not_measured`.")
    else:
        lines += ["| Category | Runs | Passed | Success rate |", "|---|---:|---:|---:|"]
        for category, metrics in summary.per_category.items():
            lines.append(f"| {category} | {metrics['runs']} | {metrics['passed']} | {metrics['success_rate']:.3f} |")
    (output_dir / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline real AgentRuntime E2E tests against fixture tools")
    parser.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--model-base-url", required=True, help="HTTP loopback OpenAI-compatible /v1 endpoint")
    parser.add_argument("--model", required=True)
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--include-pending", action="store_true", help="smoke test only; excludes official scores")
    parser.add_argument("--timeout", type=float, default=30.0)
    args = parser.parse_args(argv)
    from app.evals.agent_e2e_local_model import LocalToolCallingModel
    model = LocalToolCallingModel(args.model_base_url, args.model, args.timeout)
    result = evaluate_catalog(args.catalog, model, args.repeat, args.output_dir,
                              include_pending=args.include_pending)
    print(json.dumps({"output_dir": str(args.output_dir), "total_runs": result.total_runs,
                      "official_success_rate": _present(result.official_success_rate)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
