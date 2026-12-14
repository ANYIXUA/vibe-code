from __future__ import annotations

import json
import math
from dataclasses import dataclass, replace
from typing import Iterable, Mapping

from app.services.codeagent_context_builder import compact_conversation_history
from app.services.codeagent_evidence import changed_paths, operation_succeeded


RETRIEVAL_DEGRADATION_METADATA_LIMIT = 128


@dataclass(frozen=True)
class AgentContext:
    user_goal: str
    tenant_id: str
    permission_tags: tuple[str, ...]
    current_plan: tuple[dict[str, object], ...]
    recent_observations: tuple[dict[str, object], ...]
    verified_facts: tuple[dict[str, object], ...]
    evidence_refs: tuple[str, ...]
    observed_evidence_refs: tuple[str, ...]
    claimed_evidence_refs: tuple[str, ...]
    conflicts: tuple[dict[str, object], ...]
    changed_files: tuple[str, ...]
    test_results: tuple[dict[str, object], ...]
    unresolved_risks: tuple[str, ...]
    source_types: tuple[str, ...]
    retrieval_degradations: tuple[dict[str, str], ...]
    compacted: bool
    estimated_tokens: int
    external_web_evidence_refs: tuple[str, ...] = ()
    conversation_history: tuple[dict[str, str], ...] = ()
    goal_truncated: bool = False
    conversation_history_compacted: bool = False
    user_constraints: tuple[dict, ...] = ()


# 从真实工具观察与模型声明分别提取证据，再按预算组装受限上下文。
def assemble_context(state: Mapping[str, object], budget: int) -> AgentContext:
    if budget < 32:
        raise ValueError("Context budget must be at least 32 tokens.")
    raw_observations = _observations(state)
    history = list(state.get("conversation_history") or [])
    compacted_history = compact_conversation_history(history, budget)
    history_compacted = bool(state.get("conversation_history_compacted")) or compacted_history != history
    observations = [_compact_observation(item) for item in raw_observations]
    claimed_evidence_refs = _ordered_unique(
        str(ref)
        for decision in list(state.get("dynamic_decisions") or [])
        if isinstance(decision, dict)
        for ref in list(decision.get("evidence_refs") or [])
    )
    observed_evidence_refs = collect_observed_evidence_refs(raw_observations)
    evidence_refs = _ordered_unique([*observed_evidence_refs, *claimed_evidence_refs])
    changed_files = _ordered_unique(
        file_path
        for observation in raw_observations
        for file_path in _changed_files(observation.get("result"))
    )
    test_results = [
        observation
        for observation in observations
        if "test" in str(observation.get("tool_name") or "").lower()
        or observation.get("test_summary")
    ]
    verified_facts = [
        {
            "fact": str(observation.get("summary") or "")[:300],
            "tool_call_id": observation.get("tool_call_id"),
            "evidence_refs": list(observation.get("evidence_refs") or []),
        }
        for observation in observations
        if observation.get("status") in {"success", "succeeded"}
        and observation.get("summary")
    ]
    source_types = _ordered_unique(
        source for observation in raw_observations for source in _observation_source_types(observation)
    )
    context = AgentContext(
        user_goal=str(state.get("user_query") or state.get("user_goal") or ""),
        tenant_id=str(state.get("tenant_id") or ""),
        permission_tags=tuple(str(tag) for tag in list(state.get("permission_tags") or [])),
        current_plan=tuple(
            _compact_plan_step(step)
            for step in list(state.get("plan") or [])
            if isinstance(step, dict)
        ),
        recent_observations=tuple(observations[-12:]),
        verified_facts=tuple(verified_facts[-20:]),
        evidence_refs=tuple(ref[:500] for ref in evidence_refs[-40:]),
        observed_evidence_refs=tuple(ref[:500] for ref in observed_evidence_refs[-40:]),
        claimed_evidence_refs=tuple(ref[:500] for ref in claimed_evidence_refs[-40:]),
        conflicts=tuple(
            {"summary": json.dumps(item, ensure_ascii=False, sort_keys=True, default=str)[:500]}
            for item in list(state.get("conflicts") or [])
            if isinstance(item, dict)
        ),
        changed_files=tuple(path[:500] for path in changed_files[-40:]),
        test_results=tuple(test_results[-10:]),
        unresolved_risks=tuple(
            str(item)[:500] for item in list(state.get("unresolved_risks") or [])
        ),
        source_types=tuple(source_types),
        retrieval_degradations=tuple(_retrieval_degradations(raw_observations)),
        compacted=len(observations) > 12 or history_compacted,
        estimated_tokens=0,
        external_web_evidence_refs=tuple(ref[:500] for ref in collect_external_web_evidence_refs(raw_observations)[-40:]),
        conversation_history=tuple(compacted_history),
        conversation_history_compacted=history_compacted,
        user_constraints=tuple(state.get("user_constraints") or ()),
    )
    return _fit_budget(context, budget)


# 兼容运行时观察、旧工具结果和执行报告，提取字典形式的观察列表。
def _observations(state: Mapping[str, object]) -> list[dict[str, object]]:
    candidates = list(state.get("dynamic_observations") or state.get("tool_results") or [])
    if not candidates:
        for report in list(state.get("executor_reports") or []):
            if isinstance(report, dict):
                candidates.extend(list(report.get("observations") or []))
    return [dict(item) for item in candidates if isinstance(item, dict)]


def _observation_source_types(observation: Mapping[str, object]) -> list[str]:
    if observation.get("status") not in {None, "success", "succeeded"}:
        return []
    result = observation.get("result")
    if isinstance(result, dict) and result.get("status") == "not_found":
        return []
    tool_name = observation.get("tool_name") or observation.get("tool")
    if tool_name == "web_search_engine":
        return ["external_web"]
    if tool_name == "deepresearch_retrieval" and isinstance(result, dict):
        evidence = result.get("research_evidence") or result.get("retrieved_context")
        if isinstance(evidence, list):
            sources = [
                "external_web" if item.get("source_type") == "web" else "project_tool"
                for item in evidence if isinstance(item, dict) and item.get("citation")
            ]
            if sources:
                return sources
        if result.get("web_status") not in (None, "not_applicable"):
            return []
    return ["project_tool"]


# 保留工具状态、证据引用和文件变更摘要，控制单条观察的上下文体积。
def _compact_observation(observation: dict[str, object]) -> dict[str, object]:
    result = observation.get("result") if isinstance(observation.get("result"), dict) else {}
    paths = changed_paths(observation)
    refs = _evidence_refs(result)
    if observation.get("tool_call_id"):
        refs.append(f"tool:{observation['tool_call_id']}")
    if observation.get("model_tool_call_id"):
        refs.append(f"tool:{observation['model_tool_call_id']}")
    return {
        "tool_call_id": observation.get("tool_call_id"),
        "model_tool_call_id": observation.get("model_tool_call_id"),
        "tool_name": observation.get("tool_name") or observation.get("tool"),
        "status": observation.get("status"),
        **({"operation_succeeded": False} if not operation_succeeded(observation) else {}),
        **({"operation_paths": sorted(paths)[:12]} if paths is not None else {}),
        "error_code": observation.get("error_code"),
        "summary": str(result.get("summary") or result.get("status") or "")[:500],
        "evidence_refs": _ordered_unique(refs)[:12],
        "changed_files": _changed_files(result)[:12],
        "test_summary": str(result.get("test_summary") or result.get("tests") or "")[:500],
    }


# 仅保留计划相关字段，并限制字符串与列表长度。
def _compact_plan_step(step: dict[str, object]) -> dict[str, object]:
    return {
        key: (
            str(value)[:500]
            if isinstance(value, str)
            else [str(item)[:200] for item in value[:20]]
            if isinstance(value, list)
            else value
        )
        for key, value in step.items()
        if key
        in {
            "id",
            "title",
            "objective",
            "status",
            "risk_level",
            "allowed_tools",
            "success_criteria",
        }
    }


def collect_observed_evidence_refs(observations: Iterable[Mapping[str, object]]) -> list[str]:
    """成功结果可提供内容引用，所有调用编号可用于披露实际调用状态。"""
    trace = tuple(observations)
    return _ordered_unique([
        *(ref for observation in trace if operation_succeeded(observation)
          for ref in _evidence_refs(observation.get("result"))),
        *(f"tool:{observation[key]}" for key in ("tool_call_id", "model_tool_call_id")
          for observation in trace if observation.get(key)),
    ])


def collect_external_web_evidence_refs(observations: Iterable[Mapping[str, object]]) -> list[str]:
    refs: list[str] = []
    for observation in observations:
        if observation.get("status") not in {"success", "succeeded"} or observation.get("trust") == "blocked":
            continue
        result = observation.get("result")
        if not isinstance(result, dict) or result.get("status") == "not_found":
            continue
        tool_name = observation.get("tool_name") or observation.get("tool")
        if tool_name == "web_search_engine":
            refs.extend(collect_observed_evidence_refs((observation,)))
        elif tool_name == "deepresearch_retrieval":
            for name in ("research_evidence", "retrieved_context"):
                items = result.get(name)
                if isinstance(items, list):
                    refs.extend(_evidence_refs([
                        item for item in items if isinstance(item, dict) and item.get("source_type") == "web"
                    ]))
            if set(_observation_source_types(observation)) == {"external_web"}:
                refs.extend(f"tool:{observation[key]}" for key in ("tool_call_id", "model_tool_call_id")
                            if observation.get(key))
    return _ordered_unique(refs)


# 递归提取结果中的引用、链接及证据标识，按出现顺序去重。
def _evidence_refs(value: object) -> list[str]:
    refs: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if key in {"citation", "url", "evidence_ref"} and isinstance(item, str) and item:
                refs.append(item)
            elif key in {"citations", "evidence_refs"} and isinstance(item, list):
                refs.extend(str(ref) for ref in item if str(ref))
            elif isinstance(item, (dict, list)):
                refs.extend(_evidence_refs(item))
    elif isinstance(value, list):
        for item in value:
            refs.extend(_evidence_refs(item))
    return _ordered_unique(refs)


# 递归收集结果中的路径和变更文件列表，供后续核验使用。
def _changed_files(value: object) -> list[str]:
    files: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if key in {"file_path", "path"} and isinstance(item, str) and item:
                files.append(item)
            elif key == "changed_files" and isinstance(item, list):
                files.extend(str(path) for path in item if str(path))
            elif isinstance(item, (dict, list)):
                files.extend(_changed_files(item))
    elif isinstance(value, list):
        for item in value:
            files.extend(_changed_files(item))
    return _ordered_unique(files)


# 保留检索降级状态及有界原因，避免上下文压缩掩盖检索失败。
def _retrieval_degradations(
    observations: list[dict[str, object]],
) -> list[dict[str, str]]:
    degradations: list[dict[str, str]] = []
    for observation in observations:
        result = observation.get("result")
        if not isinstance(result, dict):
            continue
        status = str(result.get("rag_status") or "")
        if status not in {"unavailable", "disabled", "bad_response", "degraded"}:
            continue
        degradations.append(
            {
                "status": status,
                "reason": str(result.get("rag_degradation_reason") or "")[
                    :RETRIEVAL_DEGRADATION_METADATA_LIMIT
                ],
                "fallback_strategy": str(result.get("fallback_strategy") or "")[
                    :RETRIEVAL_DEGRADATION_METADATA_LIMIT
                ],
            }
        )
    return degradations


# 将输入转为非空文本并稳定去重，保留首次出现的顺序。
def _ordered_unique(values) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        text = str(value)
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return result


# 用序列化字符数估算上下文 token 数，作为压缩决策的统一口径。
def _estimate(context: AgentContext) -> int:
    values = {
        "goal": context.user_goal,
        "tenant": context.tenant_id,
        "tags": context.permission_tags,
        "plan": context.current_plan,
        "obs": context.recent_observations,
        "facts": context.verified_facts,
        "refs": context.evidence_refs,
        "observed_refs": context.observed_evidence_refs,
        "claimed_refs": context.claimed_evidence_refs,
        "conflicts": context.conflicts,
        "files": context.changed_files,
        "tests": context.test_results,
        "risks": context.unresolved_risks,
        "sources": context.source_types,
    }
    if context.retrieval_degradations:
        values["retrieval_degradations"] = context.retrieval_degradations
    if context.conversation_history:
        values["untrusted_conversation_history"] = context.conversation_history
    return max(1, math.ceil(len(json.dumps(values, ensure_ascii=False, default=str)) / 4))


# 依次裁剪观察、事实和元数据，同时尽量保留最新证据及 fail_closed 标记。
def _fit_budget(context: AgentContext, budget: int) -> AgentContext:
    compacted = context.compacted
    working = context
    while _estimate(working) > budget and working.recent_observations:
        working = replace(working, recent_observations=working.recent_observations[1:])
        compacted = True
    while _estimate(working) > budget and len(working.verified_facts) > 1:
        working = replace(working, verified_facts=working.verified_facts[1:])
        compacted = True
    while _estimate(working) > budget and len(working.current_plan) > 1:
        working = replace(working, current_plan=working.current_plan[:1])
        compacted = True
    while _estimate(working) > budget and working.conversation_history:
        working = replace(working, conversation_history=working.conversation_history[1:],
                          conversation_history_compacted=True)
        compacted = True
    while _estimate(working) > budget and len(working.user_goal) > 8:
        width = max(8, len(working.user_goal) // 2)
        working = replace(working, user_goal=working.user_goal[:width // 2] + "…" + working.user_goal[-(width // 2 - 1):],
                          goal_truncated=True)
        compacted = True
    while _estimate(working) > budget and working.unresolved_risks:
        working = replace(working, unresolved_risks=working.unresolved_risks[:-1])
        compacted = True
    while _estimate(working) > budget and len(working.conflicts) > 1:
        working = replace(working, conflicts=working.conflicts[-1:])
        compacted = True
    while _estimate(working) > budget and len(working.test_results) > 1:
        working = replace(working, test_results=working.test_results[-1:])
        compacted = True
    while _estimate(working) > budget and len(working.changed_files) > 1:
        working = replace(working, changed_files=working.changed_files[-1:])
        compacted = True
    while _estimate(working) > budget and len(working.retrieval_degradations) > 1:
        working = replace(
            working,
            retrieval_degradations=working.retrieval_degradations[-1:],
        )
        compacted = True
    while _estimate(working) > budget and len(working.observed_evidence_refs) > 1:
        observed = working.observed_evidence_refs[-1:]
        working = replace(
            working,
            observed_evidence_refs=observed,
            evidence_refs=tuple(_ordered_unique([*observed, *working.claimed_evidence_refs])),
        )
        compacted = True
    while _estimate(working) > budget and len(working.claimed_evidence_refs) > 1:
        claimed = working.claimed_evidence_refs[-1:]
        working = replace(
            working,
            claimed_evidence_refs=claimed,
            evidence_refs=tuple(_ordered_unique([*working.observed_evidence_refs, *claimed])),
        )
        compacted = True
    if _estimate(working) > budget and working.verified_facts:
        working = replace(working, verified_facts=())
        compacted = True
    if _estimate(working) > budget and not working.recent_observations:
        working = replace(working, source_types=())
        compacted = True
    if _estimate(working) > budget and working.retrieval_degradations:
        latest = working.retrieval_degradations[-1]
        status = str(latest.get("status") or "")
        reason = str(latest.get("reason") or "")
        fallback_strategy = str(latest.get("fallback_strategy") or "")
        protected_fallback = (
            fallback_strategy
            if fallback_strategy == "fail_closed"
            else ""
        )
        for metadata_limit in (64, 32, 16, 8, 0):
            if _estimate(working) <= budget:
                break
            working = replace(
                working,
                retrieval_degradations=(
                    {
                        "status": status,
                        "reason": reason[:metadata_limit],
                        "fallback_strategy": (
                            protected_fallback
                            or fallback_strategy[:metadata_limit]
                        ),
                    },
                ),
            )
            compacted = True
        if _estimate(working) > budget:
            minimal_degradation = {"status": status}
            if protected_fallback:
                minimal_degradation["fallback_strategy"] = protected_fallback
            working = replace(
                working,
                retrieval_degradations=(minimal_degradation,),
            )
            compacted = True
        while _estimate(working) > budget and working.user_goal:
            next_length = len(working.user_goal) // 2
            working = replace(
                working,
                user_goal=working.user_goal[:next_length],
                goal_truncated=True,
            )
            compacted = True
    estimate = _estimate(working)
    return replace(working, compacted=compacted, estimated_tokens=estimate)
