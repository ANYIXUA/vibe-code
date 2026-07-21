from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Mapping

from app.services.codeagent_context import AgentContext
from app.services.codeagent_semantic_judge import InProcessSemanticJudge, SemanticJudge


RAG_UNAVAILABLE_DISCLOSURE = (
    "[检索降级] RAG 服务当前不可用，本次回答已降级为本地关键词检索，结果可能不完整。"
)
RAG_DEGRADED_DISCLOSURE = (
    "[检索降级] RAG 服务可用，但向量检索或重排未完整执行，本次结果使用了降级召回。"
)
RAG_FAIL_CLOSED_DISCLOSURE = (
    "[检索不可用] RAG 服务当前不可用，且已配置为不使用本地知识回退；本次回答可能缺少知识库依据。"
)
RAG_OUTAGE_STATUSES = frozenset({"unavailable", "disabled", "bad_response"})


def required_rag_disclosure(
    degradations: Iterable[Mapping[str, object]],
) -> str:
    structured = [
        (
            str(item.get("status") or item.get("rag_status") or ""),
            str(item.get("fallback_strategy") or ""),
        )
        for item in degradations
    ]
    if any(
        status in RAG_OUTAGE_STATUSES and fallback == "fail_closed"
        for status, fallback in structured
    ):
        return RAG_FAIL_CLOSED_DISCLOSURE
    if any(status in RAG_OUTAGE_STATUSES for status, _ in structured):
        return RAG_UNAVAILABLE_DISCLOSURE
    if any(status == "degraded" for status, _ in structured):
        return RAG_DEGRADED_DISCLOSURE
    return ""


@dataclass(frozen=True)
class VerificationResult:
    accepted: bool
    reason_codes: tuple[str, ...]
    missing_evidence: tuple[str, ...]
    contradictions: tuple[str, ...]
    required_next_actions: tuple[str, ...]
    notes: tuple[str, ...]
    semantic_scores: dict[str, float]


def verify_completion(
    context: AgentContext,
    proposed_answer: str,
    *,
    semantic_judge: SemanticJudge | None = None,
) -> VerificationResult:
    answer = proposed_answer.strip()
    answer_lower = answer.lower()
    reasons: list[str] = []
    missing: list[str] = []
    contradictions: list[str] = []
    actions: list[str] = []

    observations = list(context.recent_observations)
    successful_statuses = {"success", "succeeded"}
    successful_patch_indexes = [
        index
        for index, item in enumerate(observations)
        if item.get("tool_name") == "apply_patch"
        and str(item.get("status") or "") in successful_statuses
    ]
    if successful_patch_indexes:
        after_patch = observations[successful_patch_indexes[-1] + 1 :]
        diff_verified = any(
            item.get("tool_name") == "git_diff"
            and str(item.get("status") or "") in successful_statuses
            for item in after_patch
        )
        verification_runs = [
            item
            for item in after_patch
            if item.get("tool_name") in {"run_test", "run_build"}
        ]
        successful_verification = any(
            str(item.get("status") or "") in successful_statuses
            for item in verification_runs
        )

        if not diff_verified:
            reasons.append("PATCH_DIFF_NOT_VERIFIED")
            missing.append("successful git_diff Observation after apply_patch")
            actions.append("git_diff")
        if not successful_verification:
            reasons.append(
                "PATCH_TEST_FAILED" if verification_runs else "PATCH_TEST_NOT_VERIFIED"
            )
            missing.append("successful run_test or run_build Observation after apply_patch")
            actions.append("run_test_or_build")

    unobserved_refs = sorted(
        set(context.claimed_evidence_refs) - set(context.observed_evidence_refs)
    )
    if unobserved_refs:
        reasons.append("EVIDENCE_REF_NOT_OBSERVED")
        missing.extend(unobserved_refs)
        actions.append("collect_project_evidence")

    claims_test_success = any(
        phrase in answer_lower
        for phrase in (
            "all tests passed",
            "tests passed",
            "test suite passed",
            "所有测试已通过",
            "测试全部通过",
        )
    )
    successful_test = any(
        str(item.get("status") or "") in successful_statuses
        for item in context.test_results
    )
    if claims_test_success and not successful_test:
        reasons.append("UNVERIFIED_TEST_CLAIM")
        missing.append("successful test Observation")
        actions.append("run_tests")

    claims_root_cause = "root cause" in answer_lower or "根因" in answer
    has_successful_evidence = any(
        str(item.get("status") or "") in {"success", "succeeded"}
        and bool(list(item.get("evidence_refs") or []))
        for item in context.recent_observations
    )
    if claims_root_cause and not has_successful_evidence:
        reasons.append("UNGROUNDED_ROOT_CAUSE")
        missing.append("evidence reference for root cause")
        actions.append("collect_project_evidence")

    failed_tools = [
        str(item.get("tool_name") or "unknown_tool")
        for item in context.recent_observations
        if str(item.get("status") or "") not in {"success", "succeeded"}
    ]
    discloses_failure = any(
        phrase in answer_lower for phrase in ("failed", "failure", "unable", "could not")
    ) or any(phrase in answer for phrase in ("失败", "无法", "未能"))
    if failed_tools and not discloses_failure:
        reasons.append("UNDISCLOSED_TOOL_FAILURE")
        missing.append("tool failure disclosure: " + ", ".join(failed_tools))

    if context.conflicts:
        discloses_conflict = "conflict" in answer_lower or "contradiction" in answer_lower or "冲突" in answer
        if not discloses_conflict:
            reasons.append("UNDISCLOSED_CONFLICT")
            contradictions.extend(str(item) for item in context.conflicts)

    if context.source_types == ("external_web",):
        project_fact_claim = any(
            phrase in answer_lower for phrase in ("project code", "this project", "repository code")
        ) or any(phrase in answer for phrase in ("项目代码", "本项目", "仓库代码"))
        external_disclosure = any(
            phrase in answer_lower for phrase in ("external", "web source", "community")
        ) or any(phrase in answer for phrase in ("外部", "网页", "社区"))
        if project_fact_claim and not external_disclosure:
            reasons.append("EXTERNAL_SOURCE_AS_PROJECT_FACT")
            missing.append("external source disclosure")
            actions.append("collect_project_evidence")

    required_disclosure = required_rag_disclosure(context.retrieval_degradations)
    if required_disclosure and not answer.startswith(required_disclosure):
        reasons.append("RAG_DEGRADATION_NOT_DISCLOSED")
        missing.append("explicit RAG degradation disclosure")
        actions.append("disclose_rag_degradation")

    for fact in context.verified_facts:
        if fact.get("fact") and not list(fact.get("evidence_refs") or []):
            reasons.append("FACT_WITHOUT_EVIDENCE")
            missing.append(str(fact.get("fact"))[:200])

    deterministic_reasons = tuple(dict.fromkeys(reasons))
    if deterministic_reasons:
        return VerificationResult(
            accepted=False,
            reason_codes=deterministic_reasons,
            missing_evidence=tuple(dict.fromkeys(missing)),
            contradictions=tuple(dict.fromkeys(contradictions)),
            required_next_actions=tuple(dict.fromkeys(actions)),
            notes=(),
            semantic_scores={},
        )

    judge = semantic_judge or InProcessSemanticJudge()
    semantic = judge.evaluate(context, answer)
    notes: tuple[str, ...] = ()
    if not semantic.available:
        notes = ("semantic_judge_unavailable",)
    return VerificationResult(
        accepted=semantic.accepted,
        reason_codes=semantic.reason_codes if semantic.available and not semantic.accepted else (),
        missing_evidence=(),
        contradictions=(),
        required_next_actions=(),
        notes=notes,
        semantic_scores=dict(semantic.scores),
    )
