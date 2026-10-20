from __future__ import annotations

import argparse
import json

from app.core.config import load_settings
from app.core.runtime import bind_runtime, create_runtime_resources
from app.services.codeagent_rag_eval import (
    DEFAULT_RAG_EVAL_CASES_PATH,
    DEFAULT_RAG_QUALITY_GATE_PATH,
    evaluate_rag_cases,
    evaluate_rag_quality_gate,
    load_rag_eval_cases,
    load_rag_quality_thresholds,
)


# 解析命令行参数，用于评估检索命中、召回和引用质量，并检查质量阈值。
def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Evaluate CodeAgent local RAG retrieval quality.")
    parser.add_argument("--cases", default=str(DEFAULT_RAG_EVAL_CASES_PATH), help="Path to RAG evaluation cases JSON.")
    parser.add_argument("--top-k", type=int, default=5, help="Number of retrieval hits to score per case.")
    parser.add_argument("--gate", action="store_true", help="Fail with exit code 1 when the quality gate is not met.")
    parser.add_argument(
        "--thresholds",
        default=str(DEFAULT_RAG_QUALITY_GATE_PATH),
        help="Path to RAG quality gate thresholds JSON.",
    )
    parser.add_argument("--pretty", action="store_true", help="Pretty-print JSON output.")
    return parser.parse_args()


# 绑定运行资源，执行检索质量评估并按需检查门禁，退出时释放资源。
def main() -> None:
    args = parse_args()
    settings = load_settings()
    settings.validate_runtime_security()
    runtime = create_runtime_resources(settings)
    try:
        with bind_runtime(runtime):
            cases = load_rag_eval_cases(args.cases)
            report = evaluate_rag_cases(cases, top_k=args.top_k)
            if args.gate:
                thresholds = load_rag_quality_thresholds(args.thresholds)
                report["quality_gate"] = evaluate_rag_quality_gate(report, thresholds)
            indent = 2 if args.pretty else None
            print(json.dumps(report, ensure_ascii=True, indent=indent))
            if args.gate and not report["quality_gate"]["passed"]:
                raise SystemExit(1)
    finally:
        runtime.close()


if __name__ == "__main__":
    main()
