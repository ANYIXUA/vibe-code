from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable

from app.services.codeagent_intent import classify_codeagent_intent
from app.services.codeagent_retrieval import retrieve_context_for_scopes


DEFAULT_RAG_EVAL_CASES_PATH = Path("tests/fixtures/rag_eval_cases.json")
DEFAULT_RAG_QUALITY_GATE_PATH = Path("config/rag_quality_gate.json")
METRIC_KEYS = ("hit_at_k", "recall_at_k", "mrr", "citation_hit_rate")


@dataclass(frozen=True)
class RagEvalCase:
    id: str
    query: str
    intent: str
    expected_paths: list[str]
    expected_citations: list[str]
    description: str = ""


@dataclass(frozen=True)
class RagQualityThresholds:
    top_k: int
    min_case_count: int
    minimum_averages: dict[str, float]


# 从 JSON 文件读取检索问题及预期路径、引用等评测样例。
def load_rag_eval_cases(path: str | Path = DEFAULT_RAG_EVAL_CASES_PATH) -> list[RagEvalCase]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return [
        RagEvalCase(
            id=str(item["id"]),
            query=str(item["query"]),
            intent=str(item.get("intent") or ""),
            expected_paths=[str(path) for path in item.get("expected_paths", [])],
            expected_citations=[str(citation) for citation in item.get("expected_citations", [])],
            description=str(item.get("description") or ""),
        )
        for item in raw
    ]


# 读取检索数量、最少样例数和各平均指标的质量门槛。
def load_rag_quality_thresholds(path: str | Path = DEFAULT_RAG_QUALITY_GATE_PATH) -> RagQualityThresholds:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    minimum_averages = {
        key: float(raw.get("minimum_averages", {}).get(key, 0.0))
        for key in METRIC_KEYS
    }
    return RagQualityThresholds(
        top_k=max(1, int(raw.get("top_k", 5))),
        min_case_count=max(1, int(raw.get("min_case_count", 1))),
        minimum_averages=minimum_averages,
    )


# 根据预期路径和引用，计算单个样例的命中率、召回率、MRR 和引用命中率。
def calculate_case_metrics(case: RagEvalCase, hits: list[dict[str, object]]) -> dict[str, float]:
    expected_paths = set(case.expected_paths)
    returned_paths = [str(hit.get("path") or "") for hit in hits]
    returned_path_set = set(returned_paths)
    matched_paths = expected_paths.intersection(returned_path_set)
    first_rank = next(
        (index + 1 for index, path in enumerate(returned_paths) if path in expected_paths),
        None,
    )
    expected_citations = case.expected_citations
    returned_citations = [str(hit.get("citation") or "") for hit in hits]
    citation_matches = sum(
        1
        for expected in expected_citations
        if any(citation.startswith(expected) for citation in returned_citations)
    )
    return {
        "hit_at_k": 1.0 if matched_paths else 0.0,
        "recall_at_k": len(matched_paths) / max(1, len(expected_paths)),
        "mrr": 0.0 if first_rank is None else 1.0 / first_rank,
        "citation_hit_rate": citation_matches / max(1, len(expected_citations)),
    }


# 对照配置检查样例规模与平均检索指标，列出未通过的门禁项。
def evaluate_rag_quality_gate(
    report: dict[str, object],
    thresholds: RagQualityThresholds,
) -> dict[str, object]:
    failed_metrics: list[dict[str, object]] = []
    actual_top_k = int(report.get("top_k") or 0)
    actual_case_count = int(report.get("case_count") or 0)
    averages = report.get("averages") or {}

    if actual_top_k != thresholds.top_k:
        failed_metrics.append(
            {
                "metric": "top_k",
                "actual": actual_top_k,
                "minimum": thresholds.top_k,
                "reason": "评测 top_k 与门禁配置不一致。",
            }
        )
    if actual_case_count < thresholds.min_case_count:
        failed_metrics.append(
            {
                "metric": "case_count",
                "actual": actual_case_count,
                "minimum": thresholds.min_case_count,
                "reason": "评测 case 数量低于试点门槛。",
            }
        )

    for key, minimum in thresholds.minimum_averages.items():
        actual = float(averages.get(key, 0.0)) if isinstance(averages, dict) else 0.0
        if actual < minimum:
            failed_metrics.append(
                {
                    "metric": key,
                    "actual": round(actual, 4),
                    "minimum": round(minimum, 4),
                    "reason": "平均指标低于 RAG 质量门禁。",
                }
            )

    return {
        "passed": not failed_metrics,
        "top_k": actual_top_k,
        "case_count": actual_case_count,
        "thresholds": asdict(thresholds),
        "failed_metrics": failed_metrics,
    }


# 先分类样例意图，再按分类得到的范围执行检索。
def _run_retrieval(case: RagEvalCase, top_k: int) -> list[dict[str, object]]:
    intent = classify_codeagent_intent(case.query)
    return retrieve_context_for_scopes(case.query, intent.retrieval_scopes, top_k=top_k)


# 汇总所有样例的指标均值，空样例集返回零值。
def _average_metrics(case_reports: Iterable[dict[str, object]]) -> dict[str, float]:
    reports = list(case_reports)
    if not reports:
        return {key: 0.0 for key in METRIC_KEYS}
    averages: dict[str, float] = {}
    for key in METRIC_KEYS:
        averages[key] = round(
            sum(float(report["metrics"][key]) for report in reports) / len(reports),
            4,
        )
    return averages


# 逐个运行检索样例并统计结果路径、引用和整体平均指标。
def evaluate_rag_cases(cases: list[RagEvalCase], top_k: int = 5) -> dict[str, object]:
    normalized_top_k = max(1, int(top_k))
    case_reports: list[dict[str, object]] = []
    for case in cases:
        hits = _run_retrieval(case, normalized_top_k)
        metrics = calculate_case_metrics(case, hits)
        case_reports.append(
            {
                **asdict(case),
                "metrics": {key: round(float(value), 4) for key, value in metrics.items()},
                "returned_paths": [str(hit.get("path") or "") for hit in hits],
                "returned_citations": [str(hit.get("citation") or "") for hit in hits],
            }
        )
    return {
        "top_k": normalized_top_k,
        "case_count": len(cases),
        "averages": _average_metrics(case_reports),
        "cases": case_reports,
    }
