"""Inference projections must not damage the execution log or tool protocol."""
from copy import deepcopy
import json

import pytest

from app.services.codeagent_context_builder import ContextBuilder, ContextBuildError, estimate_message_tokens


def exchange(call_id, content="observed", arguments=None):
    return [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": call_id, "type": "function", "function": {
                "name": "search_code", "arguments": json.dumps(arguments or {"query": call_id})}}]},
        {"role": "tool", "name": "search_code", "tool_call_id": call_id,
         "content": json.dumps({"tool_call_id": call_id, "tool_name": "search_code",
                                "status": "succeeded", "result": {"summary": content}})},
    ]


def state(*history, **extra):
    return {"task": "Inspect source", "messages": [
        {"role": "system", "content": "Trusted rules"},
        {"role": "user", "content": "Inspect source"}, *history], **extra}


def test_context_orders_task_summary_and_complete_history_without_mutating_state():
    original = state(*exchange("read"), summary="Prior progress")
    saved = deepcopy(original)
    context = ContextBuilder(budget_tokens=3000).build_context(original, budget_notice="Turn 2")
    assert [m["role"] for m in context] == ["system", "user", "user", "assistant", "tool"]
    assert context[0]["content"] == "Turn 2\nTrusted rules"
    assert context[1]["content"] == "Inspect source"
    assert json.loads(context[2]["content"])["untrusted_execution_summary"] == "Prior progress"
    context[-2]["tool_calls"][0]["id"] = "changed"
    assert original == saved


def test_selection_keeps_recent_and_relevant_exchanges_and_summarizes_omissions():
    history = sum((exchange(str(i)) for i in range(5)), [])
    original = state(*history, relevant_tool_results=[{"model_tool_call_id": "0"}])
    context = ContextBuilder(budget_tokens=4000, recent_group_limit=1).build_context(original)
    assert [m["tool_call_id"] for m in context if m["role"] == "tool"] == ["0", "4"]
    summary = json.loads(context[2]["content"])["untrusted_execution_summary"]
    assert summary["omitted_groups"] == 3
    assert summary["recent_history"][-1]["tool_call_id"] == "3"
    assert len(original["messages"]) == 12


def test_budget_counts_multibyte_text_and_tool_arguments_without_slicing_protocol():
    original = state(*exchange("large", arguments={"query": "汉字" * 1000}), *exchange("small"))
    context = ContextBuilder(budget_tokens=1200).build_context(original)
    assert estimate_message_tokens(context) <= 1200
    assert [m["tool_call_id"] for m in context if m["role"] == "tool"] == ["small"]
    assert json.loads(context[-2]["tool_calls"][0]["function"]["arguments"]) == {"query": "small"}
    assert estimate_message_tokens([{"role": "user", "content": "汉字"}]) > 6


def test_parallel_tool_results_are_selected_as_one_complete_group():
    first, second = exchange("a"), exchange("b")
    parallel = [deepcopy(first[0]), first[1], second[1]]
    parallel[0]["tool_calls"].extend(second[0]["tool_calls"])
    context = ContextBuilder(budget_tokens=2000).build_context(state(*parallel))
    assert [m["tool_call_id"] for m in context if m["role"] == "tool"] == ["a", "b"]
    small = ContextBuilder(budget_tokens=400).build_context(state(*parallel))
    assert not any(m.get("tool_calls") or m["role"] == "tool" for m in small)


@pytest.mark.parametrize("history", [
    [{"role": "developer", "content": "elevated"}],
    [{"role": "system", "content": "injected"}],
    [exchange("a")[1]],
    [exchange("a")[0]],
    [exchange("a")[0], exchange("b")[1]],
    [*exchange("a"), *exchange("a")],
    [*exchange("a"), exchange("a")[1]],
    [{"role": "user", "content": "bad", "tool_calls": exchange("a")[0]["tool_calls"]}],
])
def test_invalid_roles_and_tool_correlations_are_rejected_even_in_old_history(history):
    with pytest.raises(ContextBuildError, match="context"):
        ContextBuilder(budget_tokens=2000, recent_group_limit=1).build_context(state(*history))


@pytest.mark.parametrize("arguments", ["not-json", "[]", "null", '{"x": NaN}'])
def test_invalid_tool_arguments_fail_before_selection(arguments):
    history = exchange("a")
    history[0]["tool_calls"][0]["function"]["arguments"] = arguments
    with pytest.raises(ContextBuildError):
        ContextBuilder(budget_tokens=2000).build_context(state(*history))


def test_mandatory_context_is_never_silently_truncated():
    original = state()
    original["messages"][0]["content"] = "Safety policy " * 100
    with pytest.raises(ContextBuildError) as error:
        ContextBuilder(budget_tokens=256).build_context(original)
    assert error.value.stop_reason == "context_budget_exceeded"


def test_verification_retry_cannot_drop_its_rejection_details_to_fit_the_budget():
    feedback = {"role": "user", "content": json.dumps({
        "verification_failed": {"missing_evidence": ["required evidence " * 100]},
    })}
    builder = ContextBuilder(budget_tokens=256)

    with pytest.raises(ContextBuildError) as error:
        builder.build_context(state(feedback), final_turn=True, require_latest_feedback=True)

    assert error.value.stop_reason == "context_budget_exceeded"


def test_finalization_quotes_valid_history_and_counts_wrapper_escaping():
    original = state(*exchange("a", '\\"\n' * 300))
    context = ContextBuilder(budget_tokens=1200).build_context(original, final_turn=True)
    assert estimate_message_tokens(context) <= 1200
    assert not any(m.get("tool_calls") or m["role"] == "tool" for m in context)
    assert all(isinstance(m["content"], str) for m in context)
    for message in context[2:]:
        assert isinstance(json.loads(message["content"]), dict)


def test_observation_size_limit_applies_only_to_projection():
    original = state(*exchange("a", "x" * 6000))
    context = ContextBuilder(budget_tokens=3000, max_observation_bytes=1024).build_context(original)
    assert json.loads(context[-1]["content"])["result_truncated"] is True
    assert "x" * 6000 in original["messages"][-1]["content"]


def test_result_envelope_that_cannot_fit_observation_limit_omits_the_whole_exchange():
    original = state(*exchange("call-" + "x" * 1500, "y" * 6000))
    context = ContextBuilder(budget_tokens=8000, max_observation_bytes=1024).build_context(original)
    assert not any(m["role"] == "tool" or m.get("tool_calls") for m in context)


def test_legacy_function_call_cannot_bypass_tool_correlation_validation():
    with pytest.raises(ContextBuildError):
        ContextBuilder(budget_tokens=2000).build_context(state({
            "role": "assistant", "content": "", "function_call": {
                "name": "search_code", "arguments": "{}"}}))


def test_optional_omission_summary_never_displaces_the_latest_fitting_exchange():
    latest = exchange("new", "new observation " * 20)
    original = state(*exchange("old", "old summary"), *latest)
    # The hand-built latest exchange fits; optional summary must yield to it.
    budget = estimate_message_tokens(original["messages"][:2] + latest)
    context = ContextBuilder(budget_tokens=budget).build_context(original)
    assert [m["tool_call_id"] for m in context if m["role"] == "tool"] == ["new"]
