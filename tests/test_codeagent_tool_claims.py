"""工具执行声明必须绑定实际调用，不能借用其他调用的成功或引用。"""
from dataclasses import asdict
import json

import pytest

from app.services.model_gateway import ModelGateway, ModelGatewayError
from app.services.codeagent_context import assemble_context
from app.services.codeagent_verifier import verify_completion


def finish_payload(claims):
    return {
        "action": "finish", "reason_codes": [], "evidence_refs": [],
        "decision_summary": "Report source inspection", "tool_call": None,
        "final_answer": "我通过 search_code 查询发现 Index。", "tool_claims": claims,
    }


def claim(**overrides):
    return {
        "text": "我通过 search_code 查询发现 Index。",
        "tool_name": "search_code", "tool_call_id": "model-search-1",
        "claim_type": "found", "evidence_refs": ["app/main.py:10"],
        **overrides,
    }


def test_model_gateway_preserves_tool_claim_binding():
    payload = finish_payload([claim()])
    decision = ModelGateway._parse_agent_decision({"content": json.dumps(payload)})
    stored = asdict(decision)
    assert stored["tool_claims"][0]["tool_call_id"] == "model-search-1"
    assert stored["tool_claims"][0]["claim_type"] == "found"
    assert stored["tool_claims"][0]["evidence_refs"] == ("app/main.py:10",)
    assert decision.final_answer == payload["final_answer"]


@pytest.mark.parametrize("claims", [
    None, {}, "search_code", [None], [claim(extra=True)],
    [claim(tool_name="")], [claim(tool_call_id="")], [claim(text="")],
    [claim(claim_type="verified")], [claim(evidence_refs="app/main.py:10")],
    [claim(evidence_refs=[42])], [claim(text="a" * 2001)],
    [claim(tool_call_id="a" * 201)], [claim()] * 21,
])
def test_model_gateway_rejects_invalid_tool_claims(claims):
    with pytest.raises(ModelGatewayError, match="tool_claims"):
        ModelGateway._parse_agent_decision({"content": json.dumps(finish_payload(claims))})


def test_legacy_decisions_and_native_plain_answers_keep_working():
    old = finish_payload([])
    old.pop("tool_claims")
    decision = ModelGateway._parse_agent_decision({"content": json.dumps(old)})
    assert decision.tool_claims == ()
    assert ModelGateway._parse_agent_decision({"content": "普通解释。"}).tool_claims == ()


def test_tool_claims_cannot_be_attached_to_non_finish_decision():
    payload = finish_payload([claim()])
    payload.update(action="fail", final_answer=None)
    with pytest.raises(ModelGatewayError, match="tool_claims"):
        ModelGateway._parse_agent_decision({"content": json.dumps(payload)})


def observation(**overrides):
    return {
        "tool_call_id": "ledger-search-1", "model_tool_call_id": "model-search-1",
        "tool_name": "search_code", "status": "succeeded", "permission_action": "allow",
        "result": {
            "hits": [{"path": "app/main.py", "content": "class Index: pass"}],
            "citation": "app/main.py:10",
        }, **overrides,
    }


def verify(answer, observations=(), claims=(), *, budget=4000):
    context = assemble_context({"dynamic_observations": list(observations)}, budget=budget)
    parsed = ModelGateway._parse_agent_decision({"content": json.dumps(finish_payload(list(claims)))})
    return verify_completion(context, answer, tool_observations=observations, tool_claims=parsed.tool_claims)


@pytest.mark.parametrize("answer", [
    "我通过 search_code 查询发现 Index。", "我已经调用了 `search_code`。",
    "search_code 已成功执行。", "I used search_code to find Index.",
    "I have successfully executed `search_code`.", "search_code returned matching results.",
    "我通过 log_query 工具查询发现错误。", "我通过日志查询工具发现错误。",
    "我通过 made_up_search 查询发现 Index。",
    "我使用 Python 工具实现了快速排序。",
    "我用工具 Python 实现了快速排序。",
    "我使用 Python 编写并运行了快速排序程序。",
    "我用 Python 编写快速排序然后运行了程序。",
    "I used Python to write and run the quicksort example.",
    "我使用 Python 编写了快速排序，并运行了程序。",
    "“我使用 Python 编写了快速排序，并运行了程序。”",
    "I used Python to write the quicksort program, and then ran it.",
    "我已运行 pytest 并确认测试通过。",
    "我通过search_code查询发现Index。", "我已经调用search_code。",
    "我通过`search_code`查到Index。",
    "I did not know the cause so I used search_code and found Index.",
    "例如“我调用了 log_query”之后我确实通过 search_code 找到了 Index。",
])
def test_unbound_natural_language_tool_assertions_are_rejected(answer):
    result = verify(answer)
    assert not result.accepted
    assert "TOOL_CLAIM_NOT_DECLARED" in result.reason_codes
    assert "correct_tool_claims_or_collect_evidence" in result.required_next_actions


@pytest.mark.parametrize("answer", [
    "下面用 Python 实现快速排序。",
    "下面使用 **Python** 编写快速排序。",
    "下面用 `Python 3` 写一个快速排序。",
    "下面用Python3实现快速排序。",
    "我使用了 Python 实现快速排序。",
    "我使用 Python 编写了快速排序，但没有运行代码。",
    "示例：“我使用 Python 编写了快速排序，并运行了程序。”",
    "这个示例使用 TypeScript 实现快速排序。",
    "I used Python to implement quicksort in this example.",
    "使用 Go 的实现如下。",
    "下面是用 Golang 实现的冒泡排序。",
    "用 Go 语言可以这样实现冒泡排序。",
    "下面使用 Java 编写冒泡排序。",
])
def test_programming_language_in_code_example_is_not_a_tool_claim(answer):
    assert verify(answer).accepted


@pytest.mark.parametrize("answer", [
    "我准备调用 search_code。", "我未调用 search_code。", "search_code 尚未执行。",
    "我会通过 search_code 查询发现相关位置。", "可以使用 search_code 查询。",
    "I will use search_code to find Index.", "I did not use search_code.",
    "I haven't executed search_code.", "search_code 执行失败，未获得结果。",
    "例如：我通过 search_code 查询发现 Index。",
    "示例：\"I used search_code to find Index.\"",
    "> 我通过 search_code 查询发现 Index。\n以上是用户引用的示例。",
    "```text\n我通过 search_code 查询发现 Index。\n```",
    "search_code 是代码检索工具。", "文档介绍了如何使用 search_code。",
    "search_code will be used to find Index.", "search_code 将用于查询 Index。",
    "I have not yet used search_code.", "search_code can be used to find Index.",
    "search_code 可以用来查询。", "我准备先调用 search_code。",
])
def test_plans_negations_and_quoted_examples_do_not_assert_execution(answer):
    assert verify(answer).accepted


@pytest.mark.parametrize("prefix", [
    "我未调用 log_query，但", "示例：\"我通过 log_query 查询发现错误。\"；",
    "I did not use log_query, but ",
])
def test_negation_or_quote_cannot_hide_a_later_assertion(prefix):
    result = verify(prefix + "我通过 search_code 查询发现 Index。")
    assert "TOOL_CLAIM_NOT_DECLARED" in result.reason_codes


def test_exact_call_with_nonempty_business_evidence_passes():
    result = verify(claim()["text"], [observation()], [claim()])
    assert result.accepted


@pytest.mark.parametrize(("observations", "overrides", "expected"), [
    ([], {}, "TOOL_CLAIM_CALL_NOT_OBSERVED"),
    ([observation(tool_name="view_source_code")], {}, "TOOL_CLAIM_TOOL_MISMATCH"),
    ([observation()], {"tool_call_id": "other-call"}, "TOOL_CLAIM_CALL_NOT_OBSERVED"),
    ([observation(status="failed")], {}, "TOOL_CLAIM_NOT_SUCCEEDED"),
    ([observation(status="waiting_confirmation")], {"claim_type": "executed"}, "TOOL_CLAIM_NOT_EXECUTED"),
    ([observation(status="permission_denied", permission_action="deny")], {}, "TOOL_CLAIM_NOT_EXECUTED"),
    ([observation(permission_action="deny")], {}, "TOOL_CLAIM_NOT_EXECUTED"),
    ([observation()], {"evidence_refs": ["app/other.py:99"]}, "TOOL_CLAIM_EVIDENCE_MISMATCH"),
    ([observation()], {"evidence_refs": []}, "TOOL_CLAIM_EVIDENCE_MISSING"),
    ([observation(result={"hits": [], "citation": "app/main.py:10", "summary": "found Index"})], {}, "TOOL_CLAIM_RESULT_NOT_VERIFIED"),
    ([observation(result={"citation": "app/main.py:10", "summary": "found Index"})], {}, "TOOL_CLAIM_RESULT_NOT_VERIFIED"),
    ([observation()], {"text": "我通过 search_code 查询发现 Other。"}, "TOOL_CLAIM_TEXT_MISMATCH"),
    ([observation()], {"claim_type": "executed"}, "TOOL_CLAIM_TYPE_MISMATCH"),
])
def test_invalid_binding_is_rejected(observations, overrides, expected):
    result = verify(claim()["text"], observations, [claim(**overrides)])
    assert not result.accepted
    assert expected in result.reason_codes


def test_cannot_borrow_evidence_from_another_call():
    result = verify(claim()["text"], [
        observation(result={"hits": [{"path": "app/other.py", "content": "Other"}], "citation": "app/other.py:1"}),
        observation(tool_call_id="ledger-2", model_tool_call_id="model-2"),
    ], [claim()])
    assert "TOOL_CLAIM_EVIDENCE_MISMATCH" in result.reason_codes


def test_ambiguous_model_call_id_is_rejected():
    result = verify(claim()["text"], [observation(), observation(tool_call_id="ledger-2")], [claim()])
    assert "TOOL_CLAIM_CALL_AMBIGUOUS" in result.reason_codes


def test_successful_retry_cannot_upgrade_failed_attempt():
    observations = [observation(status="failed"), observation(tool_call_id="retry-ledger", model_tool_call_id="retry-model")]
    result = verify("首次失败。" + claim()["text"], observations, [claim()])
    assert "TOOL_CLAIM_NOT_SUCCEEDED" in result.reason_codes
    result = verify("首次失败。" + claim()["text"], observations, [claim(tool_call_id="retry-model")])
    assert result.accepted


def test_multiple_assertions_need_separate_bindings():
    result = verify("我已调用 search_code。我通过 search_code 查询发现 Index。", [observation()], [
        claim(text="我已调用 search_code。", claim_type="executed", evidence_refs=[]),
    ])
    assert "TOOL_CLAIM_NOT_DECLARED" in result.reason_codes


def test_complete_observations_survive_context_compaction():
    observations = [observation()] + [observation(tool_call_id=f"ledger-{i}", model_tool_call_id=f"model-{i}") for i in range(15)]
    result = verify(claim()["text"], observations, [claim()], budget=100)
    assert result.accepted


def test_trimmed_context_alone_does_not_prove_tool_was_never_called():
    observations = [observation()] * 15
    context = assemble_context({"dynamic_observations": observations}, budget=100)
    parsed = ModelGateway._parse_agent_decision({"content": json.dumps(finish_payload([claim()]))})
    result = verify_completion(context, claim()["text"], tool_claims=parsed.tool_claims)
    assert "TOOL_TRACE_UNAVAILABLE" in result.reason_codes
    assert "TOOL_CLAIM_CALL_NOT_OBSERVED" not in result.reason_codes


def test_repeated_assertion_text_must_identify_one_occurrence():
    result = verify(claim()["text"] * 2, [observation()], [claim()])
    assert "TOOL_CLAIM_TEXT_AMBIGUOUS" in result.reason_codes


def test_executed_claim_can_disclose_a_failed_attempt():
    text = "我调用了 search_code，但执行失败。"
    result = verify(text, [observation(status="failed")], [
        claim(text="我调用了 search_code", claim_type="executed", evidence_refs=[]),
    ])
    assert result.accepted


@pytest.mark.parametrize("answer", [
    "search_code returned no results for Error and found Index.",
    "我通过 search_code 找到了 Index 且没有找到 Error。",
])
def test_empty_result_language_cannot_weaken_positive_finding(answer):
    result = verify(answer, [observation(result={"hits": [], "citation": "app/main.py:10"})], [
        claim(text=answer, claim_type="succeeded"),
    ])
    assert "TOOL_CLAIM_TYPE_MISMATCH" in result.reason_codes


def test_completed_approved_call_is_not_still_waiting_for_confirmation():
    result = verify(claim()["text"], [observation(
        permission_action="ask", requires_human_confirm=True,
    )], [claim()])
    assert result.accepted


@pytest.mark.parametrize(("answer", "tool"), [
    ("夹具补齐后，我已调用 search_code。", "search_code"),
    ("修复后以原查询键重试 search_code，并已调用 log_query。", "log_query"),
    ("修复后以原查询键重试 search_code，或使用 log_query 返回了真实日志。", "log_query"),
    ("修复后以原查询键执行 search_code 找到了 Index。", "search_code"),
    ("fetch_latest_logs 属于需人工确认的停点且返回了真实日志。", "fetch_latest_logs"),
])
def test_future_context_does_not_hide_asserted_execution_or_result(answer, tool):
    result = verify(answer)
    assert f"declare {tool} assertion in tool_claims" in result.missing_evidence


def test_future_approval_mention_cannot_validate_structured_unauthorized_execution_claim():
    text = "search_code 属于需人工确认的停点"
    result = verify(text, [observation(status="waiting_confirmation", permission_action="ask")], [
        claim(text=text, claim_type="executed", evidence_refs=[]),
    ])
    assert "TOOL_CLAIM_NOT_EXECUTED" in result.reason_codes


def test_future_retry_cannot_hide_undisclosed_tool_failure():
    result = verify("夹具补齐后，重新以原查询键执行 search_code。", [observation(status="failed")])
    assert "UNDISCLOSED_TOOL_FAILURE" in result.reason_codes
