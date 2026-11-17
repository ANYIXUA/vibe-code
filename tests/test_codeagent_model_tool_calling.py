from __future__ import annotations

import json

import pytest

from app.core.config import Settings
from app.services.model_gateway import (
    ModelGateway,
    ModelGatewayError,
)


@pytest.fixture(autouse=True)
def accounting_database(bound_test_runtime):
    from app.db.base import Base
    Base.metadata.create_all(bound_test_runtime.engine)


class _FakeHttpResponse:
    def __init__(self, payload):
        self.payload = payload

    def read(self):
        return json.dumps(self.payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return None


def _gateway() -> ModelGateway:
    return ModelGateway(
        Settings(
            model_api_key="test-key",
            model_base_url="http://model.test/v1",
            model_chat_model="agent-model",
            model_max_retries=0,
        )
    )


def test_chat_with_tools_parses_native_openai_tool_call(monkeypatch) -> None:
    requests = []

    def fake_urlopen(request, timeout):
        requests.append((request, timeout))
        return _FakeHttpResponse(
            {
                "model": "agent-model",
                "choices": [
                    {
                        "message": {
                            "content": "",
                            "tool_calls": [
                                {
                                    "id": "call-1",
                                    "index": 0,
                                    "type": "function",
                                    "function": {
                                        "name": "grep_search_pattern",
                                        "arguments": '{"pattern":"Index"}',
                                    },
                                }
                            ],
                        }
                    }
                ],
            }
        )

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    response = _gateway().chat_with_tools(
        messages=[{"role": "user", "content": "find Index"}],
        tools=[
            {
                "name": "grep_search_pattern",
                "description": "grep",
                "input_schema": {"type": "object", "properties": {}},
            }
        ],
    )

    assert response.decision.action == "call_tool"
    assert response.decision.tool_call.name == "grep_search_pattern"
    assert response.decision.tool_call.arguments == {"pattern": "Index"}
    request, timeout = requests[0]
    sent = json.loads(request.data.decode("utf-8"))
    assert sent["tool_choice"] == "auto"
    assert sent["tools"][0]["function"]["parameters"]["type"] == "object"
    assert 0 < timeout <= 20


def test_chat_with_tools_parses_structured_finish_decision(monkeypatch) -> None:
    content = json.dumps(
        {
            "action": "finish",
            "reason_codes": ["SOURCE_VERIFIED"],
            "evidence_refs": ["tool:call-1"],
            "decision_summary": "Source evidence is sufficient.",
            "tool_call": None,
            "final_answer": "Verified answer.",
        }
    )
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda request, timeout: _FakeHttpResponse(
            {"model": "agent-model", "choices": [{"message": {"content": content}}]}
        ),
    )

    response = _gateway().chat_with_tools(messages=[{"role": "user", "content": "x"}], tools=[])

    assert response.decision.action == "finish"
    assert response.decision.reason_codes == ("SOURCE_VERIFIED",)
    assert response.decision.final_answer == "Verified answer."


def test_chat_without_available_tools_omits_tool_fields_for_final_answer(monkeypatch):
    sent = []

    def respond(request, timeout):
        sent.append(json.loads(request.data))
        return _FakeHttpResponse({'choices': [{'message': {'content': 'Observed findings and remaining questions.'}}]})

    monkeypatch.setattr('urllib.request.urlopen', respond)
    response = _gateway().chat_with_tools(messages=[{'role': 'user', 'content': 'Summarize evidence'}], tools=[])
    assert response.decision.action == 'finish'
    assert 'tools' not in sent[0] and 'tool_choice' not in sent[0]


@pytest.mark.parametrize('content', [
    '<tool_call>{"name":"search_code","arguments":{"query":"tasks"}}</tool_call>',
    '{"name":"search_code","arguments":{"query":"tasks"}}\n</tool_call>',
])
def test_text_tool_call_markup_is_not_accepted_as_final_answer(content):
    with pytest.raises(ModelGatewayError):
        ModelGateway._parse_agent_decision({'content': content})


@pytest.mark.parametrize("turn", [2, 100])
def test_chat_with_tools_accepts_valid_turn_metadata_without_weakening_unknown_field_guard(
    monkeypatch, turn,
) -> None:
    content = json.dumps(
        {
            "turn": turn,
            "action": "finish",
            "reason_codes": ["TOOL_SUCCESS"],
            "evidence_refs": ["tool:call-1"],
            "decision_summary": "The requested tool returned a successful observation.",
            "tool_call": None,
            "final_answer": "The log query completed successfully.",
        }
    )
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda request, timeout: _FakeHttpResponse(
            {"model": "agent-model", "choices": [{"message": {"content": content}}]}
        ),
    )

    response = _gateway().chat_with_tools(messages=[{"role": "user", "content": "x"}], tools=[])

    assert response.decision.action == "finish"
    assert response.decision.reason_codes == ("TOOL_SUCCESS",)


@pytest.mark.parametrize("turn", [-1, True, "2", 101])
def test_chat_with_tools_rejects_invalid_turn_metadata(monkeypatch, turn) -> None:
    content = json.dumps(
        {
            "turn": turn,
            "action": "finish",
            "reason_codes": ["DONE"],
            "evidence_refs": [],
            "decision_summary": "done",
            "tool_call": None,
            "final_answer": "answer",
        }
    )
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda request, timeout: _FakeHttpResponse(
            {"model": "agent-model", "choices": [{"message": {"content": content}}]}
        ),
    )

    with pytest.raises(ModelGatewayError, match="turn"):
        _gateway().chat_with_tools(messages=[{"role": "user", "content": "x"}], tools=[])


def test_chat_with_tools_treats_plain_assistant_content_as_a_safe_finish(monkeypatch) -> None:
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda request, timeout: _FakeHttpResponse(
            {
                "model": "agent-model",
                "choices": [
                    {
                        "message": {
                            "content": "HTTP stands for Hypertext Transfer Protocol."
                        }
                    }
                ],
            }
        ),
    )

    response = _gateway().chat_with_tools(messages=[{"role": "user", "content": "x"}], tools=[])

    assert response.decision.action == "finish"
    assert response.decision.reason_codes == ("MODEL_DIRECT_ANSWER",)
    assert response.decision.evidence_refs == ()
    assert response.decision.decision_summary == "Model returned a direct final answer."
    assert response.decision.final_answer == "HTTP stands for Hypertext Transfer Protocol."


@pytest.mark.parametrize(
    "message",
    [
        {
            "content": "",
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "grep_search_pattern", "arguments": "not-json"},
                }
            ],
        },
        {
            "content": json.dumps(
                {
                    "action": "finish",
                    "reason_codes": ["DONE"],
                    "evidence_refs": [],
                    "decision_summary": "done",
                    "final_answer": "answer",
                    "unknown": "must fail",
                }
            )
        },
    ],
)
def test_chat_with_tools_rejects_invalid_structured_output(monkeypatch, message) -> None:
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda request, timeout: _FakeHttpResponse(
            {"model": "agent-model", "choices": [{"message": message}]}
        ),
    )

    with pytest.raises(ModelGatewayError):
        _gateway().chat_with_tools(messages=[{"role": "user", "content": "x"}], tools=[])
