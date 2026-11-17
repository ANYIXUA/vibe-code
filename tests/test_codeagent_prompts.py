"""Prompt extraction preserves the messages sent by the real Agent loop."""
from copy import deepcopy
import importlib
import json
from pathlib import Path

import pytest

from app.core.config import Settings
from app.services.codeagent_agent_runtime import AgentRuntime
from app.services.codeagent_tool_gateway import ToolPolicyGateway
from test_codeagent_durable_execution import (
    ScriptedModel, SourceProvider, durable_task, interrupt_at, model_finish, model_tool,
)
from test_codeagent_dynamic_loop import REQUEST, RecordingGateway, finish, tool_call


pytestmark = pytest.mark.usefixtures("bound_test_runtime")
BASELINE_PATH = Path(__file__).parent / "fixtures" / "codeagent_prompt_messages.json"


def _record_requests(scenario):
    responses = [tool_call("read-1", "search_code", {"query": "Index"})]
    if scenario == "verifier_feedback":
        responses.append(finish(answer="所有测试已通过", evidence_refs=("tool:read-1",)))
    responses.append(finish(answer="Only observed evidence is available; further validation is needed.",
                            evidence_refs=("tool:read-1",)))

    class RecordingModel(ScriptedModel):
        def __init__(self):
            super().__init__(responses)
            self.requests = []

        def chat_with_tools(self, **kwargs):
            self.requests.append({
                "messages": deepcopy(kwargs["messages"]),
                "tool_names": [item["name"] for item in kwargs["tools"]],
            })
            return super().chat_with_tools(**kwargs)

    model = RecordingModel()
    result = AgentRuntime(gateway=RecordingGateway(), model=model,
        settings=Settings(_env_file=None), max_turns=len(responses), clock=lambda: 0.0).execute(REQUEST)
    return {"requests": model.requests, "stop_reason": result.stop_reason}


@pytest.mark.parametrize("scenario", ["final_turn", "verifier_feedback"])
def test_extracted_prompts_preserve_outbound_messages(scenario):
    baseline = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    recorded = _record_requests(scenario)
    for request in (recorded["requests"][0], recorded["requests"][-1]):
        assert "用户用中文提问时，用中文撰写" in request["messages"][0]["content"]
    assert recorded == baseline[scenario]


def test_prompts_are_loaded_from_package_resources_after_chdir(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    prompts = importlib.import_module("app.prompts")
    baseline = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    original_system = baseline["final_turn"]["requests"][0]["messages"][0]["content"].split("\n", 1)[1]
    assert prompts.AGENT_SYSTEM_PROMPT == original_system
    assert prompts._load_prompt("agent_system.md") == original_system


def test_missing_prompt_resource_is_rejected(monkeypatch, tmp_path):
    prompts = importlib.import_module("app.prompts")
    monkeypatch.setattr(prompts, "files", lambda package: tmp_path)
    with pytest.raises(FileNotFoundError):
        prompts._load_prompt("agent_system.md")


def test_empty_prompt_resource_is_rejected(monkeypatch, tmp_path):
    prompts = importlib.import_module("app.prompts")
    (tmp_path / "agent_system.md").write_text(" \n", encoding="utf-8")
    monkeypatch.setattr(prompts, "files", lambda package: tmp_path)
    with pytest.raises(ValueError, match="agent_system.md"):
        prompts._load_prompt("agent_system.md")


def test_resume_preserves_saved_system_message_after_template_update(durable_task, monkeypatch):
    prompts = importlib.import_module("app.prompts")
    db, task, request = durable_task
    provider = SourceProvider()
    runtime = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider),
                           model=ScriptedModel([model_tool()]))
    interrupt_at(runtime, request, "model_decision")
    saved_system = runtime._execution_snapshot["messages"][0]["content"]
    monkeypatch.setattr(prompts, "AGENT_SYSTEM_PROMPT", "Updated instructions for new tasks.")

    class ResumedModel:
        messages = None

        def chat_with_tools(self, **kwargs):
            self.messages = deepcopy(kwargs["messages"])
            return model_finish()

    model = ResumedModel()
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider), model=model).execute(request)

    assert result.stop_reason == "completed"
    assert provider.calls == 1
    assert model.messages[0]["content"].split("\n", 1)[1] == saved_system
    assert "Updated instructions" not in model.messages[0]["content"]


def test_new_task_uses_extracted_system_prompt(monkeypatch):
    prompts = importlib.import_module("app.prompts")
    monkeypatch.setattr(prompts, "AGENT_SYSTEM_PROMPT", "Updated instructions for new tasks.")
    recorded = _record_requests("final_turn")
    assert recorded["requests"][0]["messages"][0]["content"].endswith(
        "\nUpdated instructions for new tasks.")
