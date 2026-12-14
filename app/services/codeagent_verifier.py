from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass
from typing import Iterable, Mapping

from app.services.codeagent_context import (
    AgentContext, collect_external_web_evidence_refs, collect_observed_evidence_refs,
)
from app.services.codeagent_completion_operations import CompletionOperation, reported_operations
from app.services.codeagent_evidence import EVIDENCE_CONTRACTS, changed_paths, command_exited_with_error, extract_fingerprints, operation_succeeded
from app.services.codeagent_semantic_judge import (
    GOAL_SCORE_REJECTIONS, InProcessSemanticJudge, SemanticJudge, SemanticJudgeResult,
    validate_semantic_result,
)
from app.services.codeagent_tool_claims import (
    ToolExecutionClaim, detect_tool_claims, verify_tool_claims, visible_assertion_text,
)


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
PARTIAL_COMPLETION_DISCLOSURES = {
    "PATCH_DIFF_NOT_VERIFIED": "尚未核验修改差异。",
    "PATCH_TEST_NOT_VERIFIED": "修改后的测试或构建尚未通过核验。",
    "PATCH_TEST_FAILED": "修改后的测试或构建未成功，验收尚未完成。",
    "UNDISCLOSED_TOOL_FAILURE": "有工具调用失败，相关结论仍需核查。",
    "REQUESTED_TEST_NOT_VERIFIED": "本轮要求的测试尚未通过核验。",
    "REQUESTED_BUILD_NOT_VERIFIED": "本轮要求的构建尚未通过核验。",
    "REQUESTED_TEST_FAILED": "本轮测试已执行，退出码显示测试失败。",
    "REQUESTED_BUILD_FAILED": "本轮构建已执行，退出码显示构建失败。",
}
_TEST_SUCCESS = re.compile(
    r"\b(?<!no )(?<!not all )(?:tests?|test suite) (?:all )?(?:(?:has|have) )?(?:passed|succeeded)\b"
    r"|(?<!未确认)(?<!无法确认)测试(?:已全部|全部|均已|都已|已经|已|均|都)?(?:顺利)?(?:通过|成功)",
    re.IGNORECASE,
)
_BUILD_SUCCESS = re.compile(
    r"\bbuild (?:passed|succeeded|(?:was|is) successful|completed successfully)\b"
    r"|(?<!未确认)(?<!无法确认)构建(?:已经|已)?(?:顺利)?(?:通过|成功)",
    re.IGNORECASE,
)
_UNCONFIRMED_ROOT_CAUSE = re.compile(
    r"(?:(?:不足以|无法|不能|未能)确认(?:具体)?根因|根因(?:尚未|未能|无法)确认"
    r"|\b(?:cannot|could not|unable to) (?:verify|confirm|determine) (?:the )?root cause\b"
    r"|\broot cause (?:is|remains) (?:unknown|unconfirmed|unverified)\b)"
    r"(?=[ \t]*(?:[.!?。！？\n]|$))",
    re.IGNORECASE,
)


_ROOT_CAUSE_ASSERTION = re.compile(
    r"根因(?:就|正|确实)?(?:是|为|在于)|根因(?:已经|已)?(?:确认|确定|定位|查明|找到|识别)|"
    r"(?:确认|确定|定位|查明|找到|识别)(?:了)?(?:问题的|故障的|具体的|具体)?根因(?!分析)|"
    r"\broot cause (?:is|was|has been|had been)\b|"
    r"\b(?:identified|confirmed|determined|verified) (?:the )?root cause\b", re.I,
)
_ROOT_CAUSE_RELATIVE = re.compile(r"\broot cause(\s*,\s*)which\b", re.I)
_ASSERTION_BOUNDARY = re.compile(r"[。！？!?；;\n，,]|\.(?=\s|$)|但是|但|不过|然而|\bbut\b", re.I)
_RESULT_NONASSERTION_BEFORE = re.compile(
    r"(?:未|没有|并非|并不|尚未|无法|不能|不)(?:确认|证明|保证|代表|意味着|假定|假设)?\s*$|"
    r"不(?:能|可|得|应|要)(?:凭空|无依据地?)?(?:声称|宣称|断言)"
    r"(?:[ \t]*(?:编译|构建|运行|执行|测试)[ \t]*(?:[、和及与]|或者?))*[ \t]*$|"
    r"(?:没有|缺少)(?:任何)?(?:证据|记录)(?:能够|可以)?(?:表明|证明|确认)?\s*$|"
    r"(?:^|[：:\s])当(?:所有|全部|这些|这个|该|本次|本地)?\s*$|"
    r"(?:如果|假如|若|只要|只有|等到|直到|待|假设|可能|也许)[^。！？!?；;\n，,]{0,60}$|"
    r"(?:确保|保证|要求|建议|应当|应该|需要|必须|如何|是否)(?:先|再|能|让|做到|确认)?"
    r"(?:所有|全部|本次|本地)?\s*$|"
    r"^\s*(?:[-*]\s*)?(?:例如|示例|比如|验收标准|通过条件|预期结果)(?:输出|日志)?"
    r"\s*[:：]\s*(?:所有|全部)?\s*$|"
    r"^\s*(?:example|sample)(?:\s+(?:output|log))?\s*:\s*(?:all|the)?\s*$|"
    r"\b(?:cannot|can't|could not|unable to|not|never|no)"
    r"(?:\s+(?:yet|confirm|verify|determine|establish|prove|guarantee|assume|assert|claim|that|all|the|any)){0,6}\s*$|"
    r"\b(?:if|unless|until|when|once|ensure|require|should|must|might|may|could|"
    r"assume|assuming|suppose|whether|how to)[^.\n,;!?]{0,80}$", re.I,
)
_RESULT_NONASSERTION_AFTER = re.compile(
    r"^\s*(?:后|时|才|之前|以后|之后|吗|了吗|与否|的(?:条件|标志|含义)|"
    r"(?:并不|不)(?:代表|意味着)|(?:这一|这个)(?:条件|说法|表述)|表示|需要|必须|应当|应该)|"
    r"^\s*(?:(?:still|yet)\s+)?(?:unknown|unconfirmed|unverified|unclear|undetermined|"
    r"probably|possibly|likely|maybe|perhaps)\b", re.I,
)
_UNCONFIRMED_RESULT_AFTER = re.compile(
    r"^\s*not\s+(?:yet\s+)?(?:confirmed|verified|known|determined|identified)\b", re.I,
)


def _asserts_result(text: str, pattern: re.Pattern[str]) -> bool:
    """Require an affirmative local assertion, rather than a keyword anywhere in prose."""
    for clause in _ASSERTION_BOUNDARY.split(text):
        for match in pattern.finditer(clause):
            if (_RESULT_NONASSERTION_BEFORE.search(clause[:match.start()])
                    or _RESULT_NONASSERTION_AFTER.search(clause[match.end():])
                    or _UNCONFIRMED_RESULT_AFTER.search(clause[match.end():])):
                continue
            return True
    return False


def _asserts_root_cause(text: str, allow_partial: bool) -> bool:
    if allow_partial:
        text = _UNCONFIRMED_ROOT_CAUSE.sub("", text)
    text = _ROOT_CAUSE_RELATIVE.sub(r"root cause\1the root cause", text)
    return _asserts_result(text, _ROOT_CAUSE_ASSERTION)


# 根据检索故障、回退和降级状态，选择答案必须包含的披露前缀。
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
    semantic_status: str = "not_run"
    mode: str = "evidence"
    constraint_ids: tuple[str, ...] = ()


def _reject_non_json_number(value: str) -> None:
    raise ValueError(value)


def output_constraint_violations(answer: str, user_constraints: tuple[dict, ...]) -> tuple[str, ...]:
    blocked = []
    for entry in user_constraints:
        if entry["status"] != "active" or entry["hardness"] != "hard":
            continue
        predicate, value = entry["predicate"], entry["value"]
        if predicate == "json_only":
            try:
                json.loads(answer, parse_constant=_reject_non_json_number)
            except (ValueError, RecursionError):
                blocked.append(entry["constraint_id"])
        elif predicate == "max_chars" and len(answer) > value:
            blocked.append(entry["constraint_id"])
        elif predicate == "language":
            has_chinese = bool(re.search(r"[\u3400-\u9fff]", answer))
            if ((value == "zh" and not has_chinese)
                    or (value == "en" and (has_chinese or not re.search("[a-zA-Z]", answer)))):
                blocked.append(entry["constraint_id"])
    return tuple(blocked)


_MISSING_OPERATION = {
    "run_test": "REQUESTED_TEST_NOT_VERIFIED",
    "run_build": "REQUESTED_BUILD_NOT_VERIFIED",
    "apply_patch": "REQUESTED_PATCH_NOT_VERIFIED",
}


def _diff_covers_patches(patches, after_patch) -> bool:
    affected = set().union(*(changed_paths(item) or set() for item in patches))
    checked = set()
    for item in after_patch:
        if item.get("tool_name") != "git_diff" or not operation_succeeded(item):
            continue
        paths = changed_paths(item)
        if paths is None:  # Older whole-workspace diffs did not record a path list.
            return True
        checked.update(paths)
    return bool(checked) and affected <= checked


def _has_finding(observation) -> bool:
    if not operation_succeeded(observation):
        return False
    refs = observation.get("evidence_refs") or collect_observed_evidence_refs([observation])
    if any(not ref.startswith("tool:") for ref in refs):
        return True
    name = observation.get("tool_name")
    if name in ("apply_patch", "git_diff", "run_test", "run_build") or name not in EVIDENCE_CONTRACTS:
        return False
    return bool(extract_fingerprints({**observation, "status": "succeeded"}, EVIDENCE_CONTRACTS[name]))


def check_turn_stop(
    context: AgentContext, answer: str, *, tool_observations: list[dict[str, object]],
    tool_claims: tuple[ToolExecutionClaim, ...], claimed_evidence_refs: list[str],
    requested_tools: tuple[CompletionOperation, ...], allow_partial: bool, require_review: bool,
    semantic_judge: SemanticJudge | None,
    require_patch_test: bool = True,
    evidence_contracts: dict | None = None,
) -> VerificationResult:
    """A finish proposal with no outstanding evidence obligation can be delivered immediately."""
    visible = visible_assertion_text(answer)
    # Backticks are also used to style real citations. Only an attributed example
    # is exempt, and only through the closing backtick.
    citation_text = re.sub(r"(?:示例(?:格式)?|例如|引用格式|example(?: format)?|sample citation)"
                           r"\s*(?:是|为|is)?\s*[:：]?\s*(`+)[^`\n]*\1", "", visible, flags=re.I)
    inline_refs = re.findall(r"\[(tool:[^\s\[\]]{1,200}|(?:diff|(?:test|build):[^\s\[\]]{1,500}):sha256:[a-fA-F0-9]{64})\]",
                             citation_text)
    claimed_evidence_refs = [*claimed_evidence_refs, *inline_refs]
    if not (require_review or requested_tools or tool_observations or tool_claims or claimed_evidence_refs
            or context.user_constraints):
        # Older models can return bare prose. Preserve checks for explicit real-world claims
        # without running the evidence or semantic verifier on an ordinary answer.
        claims_result = (_asserts_result(visible, _TEST_SUCCESS) or _asserts_result(visible, _BUILD_SUCCESS)
                         or _asserts_root_cause(visible, allow_partial))
        if (not claims_result and not reported_operations(visible) and not detect_tool_claims(answer)
                and not _missing_explicit_python_source(context, answer)
                and not (semantic_judge and context.conversation_history
                         and re.search(r"生成|编写|实现|修复|\b(?:implement|generate|write|fix)\b", context.user_goal, re.I))):
            return VerificationResult(True, (), (), (), (), (), {}, mode="direct")
    return verify_completion(
        context, answer, tool_observations=tool_observations, tool_claims=tool_claims,
        claimed_evidence_refs=claimed_evidence_refs, requested_tools=requested_tools,
        allow_partial=allow_partial, semantic_judge=semantic_judge, require_patch_test=require_patch_test,
        evidence_contracts=evidence_contracts,
    )


def _missing_explicit_python_source(context: AgentContext, answer: str) -> bool:
    if context.goal_truncated or any(
        item.get("tool_name") == "apply_patch" and item.get("status") in {"success", "succeeded"}
        and any(str(path).endswith(".py") for path in item.get("changed_files", ()))
        for item in context.recent_observations
    ):
        return False
    query = context.user_goal
    if not re.search(r"(?<![A-Za-z0-9_])python(?![A-Za-z0-9_])", query, re.I):
        return False
    if re.search(r"(?:代码|脚本)\s*(?:生成|执行|监控|运行)?的?(?:原理|概念|说明|含义|区别|思路|设计)|"
                 r"\b(?:code|script)\s+(?:(?:generation|execution)\s+)?"
                 r"(?:principles|explanation|concepts|meaning)\b", query, re.I):
        return False
    if re.search(r"(?:不要|不需要|无需|不用|不必).{0,12}(?:代码|脚本|code)|"
                 r"\b(?:do not|don't|no need to|without)\b.{0,25}\b(?:code|script)\b", query, re.I):
        return False
    if not re.search(r"(?:^|[。！？!\n])\s*(?:(?:请|帮我|麻烦|本轮必须|本轮请)\s*)?"
                     r"(?:(?:用|使用)\s*python\s*)?(?:给出|提供|生成|编写|写出|写|实现)"
                     r"[^。！？!\n]{0,80}(?:代码|脚本|\bcode\b|\bscript\b)|"
                     r"(?:^|[.!?\n])\s*(?:please\s+|(?:can|could|would) you\s+)?"
                     r"(?:write|generate|provide|show|give|implement)\b[^.!?\n]{0,80}\b(?:code|script)\b", query, re.I):
        return False
    prose = re.sub(r"```.*?```", "", answer, flags=re.S)
    if re.search(r"请(?:先|你|您)?(?:问|提供|确认|说明|补充)|你(?:希望|想)|您(?:希望|想)|"
                 r"需要先确认|(?:尚未|仅|部分)(?:完成|获得|获取|接入|运行|执行)|"
                 r"(?:^|[。！？；;\n])\s*(?:我|本轮|本次|当前|目前|暂时)?(?:无法|未能|不能)"
                 r"(?:访问|读取|获取|运行|执行|生成|提供|完成|确定|确认)|"
                 r"\b(?:could you|can you|please (?:provide|clarify|confirm)|partially|partial result)\b|"
                 r"(?:^|[.!?\n])\s*(?:I |we )?(?:cannot|can't|could not|am unable to)\b|"
                 r"(?:^|[.!?\n])\s*(?:what|which|how|where|when|who)\b[^?\n]{0,300}\?|"
                 r"[^。！？\n]{0,200}(?:哪些|哪种|什么|是否|多少|多大)[^。！？\n]{0,100}[？?]", prose, re.I):
        return False
    sources = re.findall(r"```(?:python|py)?[ \t]*\n(.*?)```", answer, re.S | re.I)
    sources.extend(re.findall(r"(?<!`)`([^`\n]+)`(?!`)", answer))
    sources.append(answer)
    for source in sources:
        try:
            tree = ast.parse(source.strip())
        except (SyntaxError, ValueError, RecursionError):
            continue
        if any(not isinstance(node, ast.Expr) or not isinstance(node.value, (ast.Constant, ast.Name))
               for node in tree.body):
            return False
    return True


# 核验补丁后检查、证据引用、测试声明和降级披露，再执行可选语义评判。
def verify_completion(
    context: AgentContext,
    proposed_answer: str,
    *,
    semantic_judge: SemanticJudge | None = None,
    tool_claims: tuple[ToolExecutionClaim, ...] = (),
    tool_observations: Iterable[Mapping[str, object]] | None = None,
    claimed_evidence_refs: Iterable[str] | None = None,
    allow_partial: bool = False,
    requested_tools: tuple[CompletionOperation, ...] = (),
    require_patch_test: bool = True,
    evidence_contracts: dict | None = None,
) -> VerificationResult:
    answer = proposed_answer.strip()
    answer_lower = answer.lower()
    assertion_text = visible_assertion_text(answer)
    reasons: list[str] = []
    missing: list[str] = []
    contradictions: list[str] = []
    actions: list[str] = []
    advisories: list[str] = []

    # 补丁与验收的先后关系基于完整执行记录，避免旧补丁滑出上下文窗口后漏检。
    execution_observations = (
        context.recent_observations if tool_observations is None else tuple(tool_observations)
    )
    claim_reasons, claim_missing, claim_actions = verify_tool_claims(
        answer, tool_claims, execution_observations,
        trace_complete=tool_observations is not None or not context.compacted,
        evidence_contracts=evidence_contracts,
    )
    reasons.extend(claim_reasons)
    missing.extend(claim_missing)
    actions.extend(claim_actions)

    successful_patch_indexes = [
        index
        for index, item in enumerate(execution_observations)
        if item.get("tool_name") == "apply_patch"
        and operation_succeeded(item) and changed_paths(item) != set()
    ]
    verification_observations = execution_observations
    if successful_patch_indexes:
        # 只认可最后一次成功修改之后的差异和测试，旧验证不能证明新补丁有效。
        after_patch = execution_observations[successful_patch_indexes[-1] + 1 :]
        diff_verified = _diff_covers_patches([execution_observations[i] for i in successful_patch_indexes], after_patch)
        verification_runs = [
            item
            for item in after_patch
            if item.get("tool_name") in {"run_test", "run_build"}
        ]
        verification_observations = verification_runs
        latest_checks = {item["tool_name"]: item for item in verification_runs}
        successful_verification = any(operation_succeeded(item) for item in latest_checks.values())

        patch_gaps = []
        if not diff_verified:
            patch_gaps.append(("PATCH_DIFF_NOT_VERIFIED", "successful git_diff Observation after apply_patch", "git_diff"))
        if require_patch_test and not successful_verification:
            code = "PATCH_TEST_FAILED" if verification_runs else "PATCH_TEST_NOT_VERIFIED"
            patch_gaps.append((code, "successful run_test or run_build Observation after apply_patch", "run_test_or_build"))
        for code, evidence, action in patch_gaps:
            if allow_partial:
                advisories.append(code)
            else:
                reasons.append(code)
                missing.append(evidence)
                actions.append(action)

    for operation in requested_tools:
        tool = operation.tool
        relevant = execution_observations if tool == "apply_patch" else verification_observations
        runs = [item for item in relevant if operation.matches(item)]
        if runs and operation_succeeded(runs[-1]):
            continue
        if runs and command_exited_with_error(runs[-1]):
            advisories.append("REQUESTED_TEST_FAILED" if tool == "run_test" else "REQUESTED_BUILD_FAILED")
            continue
        code = _MISSING_OPERATION[tool]
        # An observed part of the requested work can be delivered with its precise limits.
        # An unrelated read or an empty acknowledgement cannot establish a partial result.
        if tool != "apply_patch" and allow_partial and any(
            (item.get("tool_name") == "apply_patch" or any(op.matches(item) for op in requested_tools))
            and operation_succeeded(item)
            for item in execution_observations
        ):
            advisories.append(code)
        else:
            reasons.append(code)
            missing.append(f"successful {tool} Observation")
            actions.append(tool)

    for operation in reported_operations(assertion_text):
        candidates = (execution_observations if operation.tool == "apply_patch" else verification_observations)
        if not any(operation.matches(item) and (operation_succeeded(item) or command_exited_with_error(item))
                   for item in candidates):
            reasons.append("EXECUTION_NOT_OBSERVED")
            missing.append(" ".join(filter(None, ("observed", operation.tool, operation.runner, operation.path))))
            actions.append(operation.tool)
            if operation.runner and not any(claim.tool_name == operation.tool for claim in tool_claims):
                reasons.append("TOOL_CLAIM_NOT_DECLARED")
                actions.append("correct_tool_claims_or_collect_evidence")

    # 最终声明引用必须来自已观察到的工具证据，不能使用模型自行编造的引用。
    claimed_refs = set(context.claimed_evidence_refs if claimed_evidence_refs is None else claimed_evidence_refs)
    observed_refs = (context.observed_evidence_refs if tool_observations is None else
                     collect_observed_evidence_refs(execution_observations))
    unobserved_refs = sorted(claimed_refs - set(observed_refs))
    if unobserved_refs:
        reasons.append("EVIDENCE_REF_NOT_OBSERVED")
        missing.extend(unobserved_refs)
        actions.append("collect_project_evidence")

    test_observations = (
        context.test_results if tool_observations is None and not successful_patch_indexes else
        [item for item in verification_observations if item.get("tool_name") == "run_test"]
    )
    successful_test = bool(test_observations and operation_succeeded(test_observations[-1]))
    constraint_ids = output_constraint_violations(proposed_answer, context.user_constraints)
    if not successful_test:
        required_tests = tuple(entry["constraint_id"] for entry in context.user_constraints
                               if entry["status"] == "active" and entry["hardness"] == "hard"
                               and entry["predicate"] == "require_test")
        if required_tests:
            constraint_ids += required_tests
            actions.append("run_test")
    if constraint_ids:
        reasons.append("USER_CONSTRAINT_VIOLATION")
        missing.extend(f"constraint:{identifier}" for identifier in constraint_ids)
    if _asserts_result(assertion_text, _TEST_SUCCESS) and not successful_test:
        reasons.append("UNVERIFIED_TEST_CLAIM")
        missing.append("successful test Observation")
        actions.append("run_tests")

    build_runs = [item for item in verification_observations if item.get("tool_name") == "run_build"]
    successful_build = bool(build_runs and operation_succeeded(build_runs[-1]))
    if _asserts_result(assertion_text, _BUILD_SUCCESS) and not successful_build:
        reasons.append("UNVERIFIED_BUILD_CLAIM")
        missing.append("successful build Observation")
        actions.append("run_build")

    claims_root_cause = _asserts_root_cause(assertion_text, allow_partial)
    if claims_root_cause and not any(_has_finding(item) for item in execution_observations):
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
        if allow_partial:
            advisories.append("UNDISCLOSED_TOOL_FAILURE")
        else:
            reasons.append("UNDISCLOSED_TOOL_FAILURE")
            missing.append("tool failure disclosure: " + ", ".join(failed_tools))

    if context.conflicts:
        discloses_conflict = "conflict" in answer_lower or "contradiction" in answer_lower or "冲突" in answer
        if not discloses_conflict:
            reasons.append("UNDISCLOSED_CONFLICT")
            contradictions.extend(str(item) for item in context.conflicts)

    web_refs = (context.external_web_evidence_refs if tool_observations is None else
                collect_external_web_evidence_refs(execution_observations))
    if context.source_types == ("external_web",) or (claimed_refs and claimed_refs.issubset(web_refs)):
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
            notes=tuple(advisories),
            semantic_scores={},
            constraint_ids=constraint_ids,
        )

    judge = semantic_judge or InProcessSemanticJudge()
    # 确定性证据门禁全部通过后再做语义评判；模型不可用会在 notes 中明确记录。
    try:
        semantic = validate_semantic_result(judge.evaluate(context, answer))
    except Exception:
        semantic = SemanticJudgeResult(False, None, ("semantic_judge_error",), {})
    if not semantic.available:
        advisories.append("semantic_judge_unavailable")
        advisories.extend(semantic.reason_codes)
    goal_assessed = all(key in semantic.scores for key in GOAL_SCORE_REJECTIONS)
    if semantic.available and not goal_assessed:
        advisories.append("semantic_goal_assessment_unavailable")
    if context.goal_truncated:
        advisories.append("semantic_goal_context_truncated")
    if context.conversation_history_compacted:
        advisories.append("semantic_conversation_history_compacted")
    if (not semantic.available or not goal_assessed) and _missing_explicit_python_source(context, answer):
        semantic_reasons = semantic.reason_codes if semantic.available and not semantic.accepted else ()
        return VerificationResult(
            accepted=False, reason_codes=tuple(dict.fromkeys((*semantic_reasons, "TASK_REQUIREMENTS_MISSING"))),
            missing_evidence=(),
            contradictions=(), required_next_actions=(), notes=tuple(dict.fromkeys(advisories)),
            semantic_scores=dict(semantic.scores), semantic_status="rejected" if semantic_reasons else "degraded",
        )
    accepted = semantic.accepted if semantic.available else True
    return VerificationResult(
        accepted=accepted,
        reason_codes=semantic.reason_codes if semantic.available and not semantic.accepted else (),
        missing_evidence=(),
        contradictions=(),
        required_next_actions=(),
        notes=tuple(dict.fromkeys(advisories)),
        semantic_scores=dict(semantic.scores),
        semantic_status=("rejected" if not accepted else "passed"
                         if semantic.available and goal_assessed and not context.goal_truncated
                         and not context.conversation_history_compacted else "degraded"),
    )
