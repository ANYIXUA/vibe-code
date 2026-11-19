from __future__ import annotations

import pytest
from fastapi import HTTPException

from app.api.routes import code_agent
from app.db.models import CodeAgentTask
from app.services import codeagent_skills
from app.services.codeagent_agent_runtime import AgentRuntime
from app.services.codeagent_tool_gateway import ToolPolicyGateway
from app.services.model_gateway import AgentDecision, ModelAgentResponse
from app.workers.codeagent_worker import _run_workflow_with_event_persistence


pytestmark = pytest.mark.usefixtures("bound_test_runtime")

USER = {
    "username": "alice",
    "role": "developer",
    "tenant_id": "tenant-a",
    "permission_tags": ["public", "runtime:read"],
}


class RecordingModel:
    def __init__(self):
        self.system_prompt = ""

    def chat_with_tools(self, *, messages, tools, model=None):
        self.system_prompt = messages[0]["content"]
        return ModelAgentResponse(
            decision=AgentDecision(
                action="finish",
                reason_codes=("DIRECT_ANSWER",),
                evidence_refs=(),
                decision_summary="Direct answer is sufficient.",
                tool_call=None,
                final_answer="这段代码返回一个字符串。",
            ),
            model="fake",
            raw={},
        )


@pytest.mark.parametrize("selected_skill", [None, "code-explain"])
def test_queued_task_uses_persisted_skill_in_worker(selected_skill, monkeypatch, postgres_test_session, tmp_path):
    db = postgres_test_session
    monkeypatch.setattr(code_agent, "enqueue_codeagent_task", lambda *args, **kwargs: "1-0")
    response = code_agent.queue_codeagent_task(
        code_agent.CodeAgentTaskRequest(query="这段代码做什么", skill=selected_skill),
        current_user=USER,
        db=db,
    )
    task = db.get(CodeAgentTask, response["task"]["task_id"])
    if selected_skill:
        assert task.skill_snapshot["name"] == "code-explain"
        assert task.skill_snapshot["version"] == "1.0.0"
        assert "## 工作步骤" in task.skill_snapshot["instructions"]
        monkeypatch.setitem(codeagent_skills._BUILTIN_SKILLS, selected_skill, tmp_path / "missing.md")
    else:
        assert task.skill_snapshot is None

    model = RecordingModel()
    result = _run_workflow_with_event_persistence(
        db, task, required_claim_id=None, runtime=AgentRuntime(model=model, gateway=ToolPolicyGateway(db=db)),
    )

    assert result["stop_reason"] == "completed"
    assert ("## 已启用 Skill code-explain" in model.system_prompt) == bool(selected_skill)
    if selected_skill:
        assert task.skill_snapshot["instructions"] in model.system_prompt


def test_fork_uses_its_own_skill_selection(monkeypatch, postgres_test_session):
    db = postgres_test_session
    monkeypatch.setattr(code_agent, "enqueue_codeagent_task", lambda *args, **kwargs: "1-0")
    parent = code_agent.queue_codeagent_task(
        code_agent.CodeAgentTaskRequest(query="解释代码", skill="code-explain"),
        current_user=USER,
        db=db,
    )
    parent_id = parent["task"]["task_id"]

    for selection in (None, "code-explain"):
        response = code_agent.fork_codeagent_task(
            parent_id, code_agent.ForkCodeAgentTaskRequest(query="继续解释", skill=selection),
            current_user=USER, db=db,
        )
        child = db.get(CodeAgentTask, response["task"]["task_id"])
        assert child.skill_snapshot == (db.get(CodeAgentTask, parent_id).skill_snapshot if selection else None)


def test_unknown_skill_is_rejected_before_creating_the_task(postgres_test_session):
    db = postgres_test_session
    with pytest.raises(HTTPException) as error:
        code_agent.queue_codeagent_task(
            code_agent.CodeAgentTaskRequest(query="解释代码", skill="unknown"),
            current_user=USER,
            db=db,
        )
    assert error.value.status_code == 422
    assert db.query(CodeAgentTask).count() == 0
