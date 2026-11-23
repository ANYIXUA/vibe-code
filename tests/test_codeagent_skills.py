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


def test_open_ended_coding_task_uses_code_write_in_worker(monkeypatch, postgres_test_session):
    db = postgres_test_session
    monkeypatch.setattr(code_agent, "enqueue_codeagent_task", lambda *args, **kwargs: "1-0")
    response = code_agent.queue_codeagent_task(
        code_agent.CodeAgentTaskRequest(query="给我写一个旅游小助手", web_search=False),
        current_user=USER,
        db=db,
    )
    task = db.get(CodeAgentTask, response["task"]["task_id"])
    assert task.skill_snapshot is not None
    assert task.skill_snapshot["name"] == "code-write"
    assert "一个核心功能" in task.skill_snapshot["instructions"]

    model = RecordingModel()
    result = _run_workflow_with_event_persistence(
        db, task, required_claim_id=None, runtime=AgentRuntime(model=model, gateway=ToolPolicyGateway(db=db)),
    )
    assert result["stop_reason"] == "completed"
    assert "## 已启用 Skill code-write" in model.system_prompt
    assert task.skill_snapshot["instructions"] in model.system_prompt


@pytest.mark.parametrize(("query", "explicit_skill", "expected"), [
    ("帮我做一个记账 App", {}, "code-write"),
    ("帮我写个旅游小助手吧", {}, "code-write"),
    ("Build me a travel assistant", {}, "code-write"),
    ("用 Python 给我写一个旅行助手", {}, "code-write"),
    ("给我写一个旅游小助手的登录函数", {}, None),
    ("给我写一个 Python 函数解析旅游网站", {}, None),
    ("Write a Python function to parse a travel website", {}, None),
    ("给我写一个调用 MCP 工具的 demo", {}, None),
    ("解释旅游小助手是怎么运行的", {}, None),
    ("给我写一个旅游小助手", {"skill": "code-explain"}, "code-explain"),
    ("给我写一个旅游小助手", {"skill": None}, None),
    ("用 Python 写一个排序函数", {"skill": "code-write"}, "code-write"),
])
def test_auto_skill_keeps_specific_requests_and_explicit_selection(
    monkeypatch, postgres_test_session, query, explicit_skill, expected,
):
    db = postgres_test_session
    monkeypatch.setattr(code_agent, "enqueue_codeagent_task", lambda *args, **kwargs: "1-0")
    response = code_agent.queue_codeagent_task(
        code_agent.CodeAgentTaskRequest(query=query, **explicit_skill),
        current_user=USER,
        db=db,
    )
    task = db.get(CodeAgentTask, response["task"]["task_id"])
    assert (task.skill_snapshot or {}).get("name") == expected


def test_code_write_fork_keeps_snapshot_for_module_followups(monkeypatch, postgres_test_session, tmp_path):
    db = postgres_test_session
    monkeypatch.setattr(code_agent, "enqueue_codeagent_task", lambda *args, **kwargs: "1-0")
    response = code_agent.queue_codeagent_task(
        code_agent.CodeAgentTaskRequest(query="给我写一个旅游小助手"),
        current_user=USER,
        db=db,
    )
    parent = db.get(CodeAgentTask, response["task"]["task_id"])
    assert parent.skill_snapshot["name"] == "code-write"
    monkeypatch.setitem(codeagent_skills._BUILTIN_SKILLS, "code-write", tmp_path / "missing.md")

    for query, expected in [
        ("继续加一个预算模块", parent.skill_snapshot),
        ("下一步，增加地图功能", parent.skill_snapshot),
        ("解释一下已有代码", None),
    ]:
        response = code_agent.fork_codeagent_task(
            parent.id, code_agent.ForkCodeAgentTaskRequest(query=query),
            current_user=USER, db=db,
        )
        child = db.get(CodeAgentTask, response["task"]["task_id"])
        assert child.skill_snapshot == expected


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
