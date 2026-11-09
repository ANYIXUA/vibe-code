"""Replay immutable Scale-06 assistant messages through the real gateway parser."""
import json
from pathlib import Path

import pytest

from app.services.model_errors import ModelProtocolError
from app.services.model_gateway import ModelGateway


HTTP = Path(__file__).resolve().parents[2] / "p2-scale-06" / "dev-run-001-bailian" / "http"


@pytest.mark.parametrize(("exchange", "case_id", "finish_reason"), [
    (458, "dev-s02-079", "stop"),
    (481, "dev-s02-083", "length"),
    (656, "dev-s02-123", "length"),
])
def test_malformed_structured_agent_decision_requires_protocol_correction(exchange, case_id, finish_reason):
    evidence = json.loads((HTTP / f"exchange-{exchange:05d}.json").read_text(encoding="utf-8"))
    choice = evidence["response"]["choices"][0]
    assert evidence["case_id"] == case_id
    assert choice["finish_reason"] == finish_reason
    with pytest.raises(ModelProtocolError, match="malformed structured Agent decision"):
        ModelGateway._parse_agent_decision(choice["message"])


def test_agent_gateway_accepts_plain_text_with_braces():
    content = "仅依据合成快照。示例参数为 {query}。"
    decision = ModelGateway._parse_agent_decision({"content": content})

    assert decision.action == "finish"
    assert decision.final_answer == content
    assert decision.reason_codes == ("MODEL_DIRECT_ANSWER",)


def test_agent_gateway_retains_native_tool_call_precedence():
    decision = ModelGateway._parse_agent_decision({
        "content": '{"action":"finish",',
        "tool_calls": [{
            "id": "call_offline",
            "type": "function",
            "function": {
                "name": "search_knowledge_base",
                "arguments": '{"query":"synthetic"}',
            },
        }],
    })

    assert decision.action == "call_tool"
    assert decision.tool_call.name == "search_knowledge_base"
    assert decision.tool_call.arguments == {"query": "synthetic"}
