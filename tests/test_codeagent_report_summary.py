"""Exercise the summary HTTP boundary and real task accounting with a scripted provider."""

import io
import json
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from app.api.dependencies.auth import get_current_user
from app.db.base import Base
from app.db.model_call import ModelCall, ModelQuotaBucket
from app.db.models import (
    ChatMessage, ChatSession, CodeAgentAttachmentTask, CodeAgentTask, CodeAgentTaskEvent,
)
from app.main import create_app
from app.services.model_gateway import ModelGateway
from app.services.codeagent_tool_call_store import save_task_checkpoint
from app.services.persistence import create_codeagent_task, create_codeagent_task_event, soft_delete_session


@pytest.fixture
def summary_api(make_test_runtime, monkeypatch):
    runtime = make_test_runtime()
    settings = runtime.settings.model_copy(update={
        "model_provider": "test", "model_api_key": "synthetic-key", "model_max_retries": 0,
        "model_base_url": "https://provider.invalid/v1", "model_chat_model": "test-model",
        "qwen_enable_writer": True, "auth_bootstrap_enabled": False,
    })
    gateway = ModelGateway(settings, session_factory=runtime.session_factory)
    app = create_app(resources=replace(runtime, settings=settings, model_gateway=gateway))
    user = dict(username="alice", role="developer", tenant_id="tenant-a", permission_tags=["public"])
    app.dependency_overrides[get_current_user] = lambda: user
    def unexpected_call(*args, **kwargs):
        raise AssertionError("Unexpected model call")

    monkeypatch.setattr(gateway, "_open_request", unexpected_call)
    Base.metadata.create_all(runtime.engine)
    with TestClient(app) as client, runtime.session_factory() as db:
        session = ChatSession(owner_username="alice", tenant_id="tenant-a", title="诊断会话")
        db.add(session)
        db.flush()

        def turn(question, answer, parent=None):
            return create_codeagent_task(
                db, session.id, "alice", question, tenant_id="tenant-a", permission_tags=["public"],
                parent_task_id=parent, immediate_answer=answer,
            )

        root = turn("为什么超时", "连接池耗尽")
        turn("另一分支", "不可混入", root.id)
        task = turn("应该怎么做", "缩短事务", root.id)
        create_codeagent_task_event(db, task, {
            "sequence": 3, "event": "tool_result", "message": "原始日志", "result": {"debug": "内部信息"},
        })
        yield client, db, user, gateway, task, f"/api/v1/code-agent/tasks/{task.id}/summary"


def test_summary_is_branch_scoped_tool_free_and_charged_without_changing_history(summary_api, monkeypatch):
    client, db, _, gateway, task, path = summary_api
    requests = []

    def provider(request, *, timeout):
        requests.append(json.loads(request.data))
        summary = dict(title="排查", overview="修复", conclusions="结论", evidence="依据", risks="")
        return io.BytesIO(json.dumps({
            "choices": [{"message": {"content": json.dumps(summary)}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 30, "completion_tokens": 10, "total_tokens": 40},
        }).encode())

    monkeypatch.setattr(gateway, "_open_request", provider)
    event_count = db.query(CodeAgentTaskEvent).count()
    response = client.post(path)
    assert response.status_code == 200, response.text
    assert response.json()["task_id"] == task.id
    markdown = response.json()["markdown"]
    assert markdown.startswith("# 排查")
    assert all(s in markdown for s in ("任务概述", "关键结论", "依据与证据"))
    assert "未完成与风险" not in markdown
    payload, = requests
    assert "tools" not in payload
    prompt = "\n".join(msg["content"] for msg in payload["messages"] if msg["role"] == "user")
    assert all(s in prompt for s in ("为什么超时", "连接池耗尽", "应该怎么做", "缩短事务"))
    assert not any(s in prompt for s in ("另一分支", "不可混入", "原始日志", "内部信息"))

    db.expire_all()
    assert db.query(ChatSession).one().title == "诊断会话"
    assert db.query(ChatMessage).count() == 0
    assert db.query(CodeAgentTask).count() == 3
    assert db.query(CodeAgentTaskEvent).count() == event_count
    assert (task.status, task.final_report) == ("completed", "缩短事务")
    call = db.query(ModelCall).one()
    assert (call.task_id, call.status, call.charged_tokens) == (task.id, "succeeded", 40)
    assert db.get(ModelQuotaBucket, f"task:{task.id}:tokens").charged_tokens == 40


@pytest.mark.parametrize(("identity", "changes", "expected"), [
    ({"username": "other"}, {}, 404),
    ({"tenant_id": "other"}, {}, 404),
    ({}, {"is_deleted": True}, 404),
    ({"permission_tags": ["different"]}, {}, 403),
    ({"role": "user"}, {"agent_name": "sql_analyst"}, 403),
    ({}, {"status": "running"}, 409),
    ({}, {"status": "failed"}, 409),
    ({}, {"final_report": "  "}, 409),
])
def test_ineligible_summary_never_reaches_the_provider(summary_api, identity, changes, expected):
    client, db, user, _, task, path = summary_api
    user.update(identity)
    for field, value in changes.items():
        setattr(task, field, value)
    db.commit()
    response = client.post(path)
    assert response.status_code == expected
    if expected == 404:
        assert response.json()["error"]["code"] == "TASK_NOT_FOUND"
    assert db.query(ModelCall).count() == 0


def test_deleted_session_blocks_summary_even_if_task_is_visible(summary_api):
    client, db, _, _, _, path = summary_api
    soft_delete_session(db, db.query(ChatSession).one())
    assert client.post(path).status_code == 404
    assert db.query(ModelCall).count() == 0


@pytest.mark.parametrize("ancestor", [True, False])
def test_summary_rechecks_repository_access_for_each_turn(summary_api, ancestor):
    client, db, _, _, task, path = summary_api
    turn = db.get(CodeAgentTask, task.parent_task_id) if ancestor else task
    turn.repository_reading = True
    db.commit()
    assert client.post(path).status_code == 403
    assert db.query(ModelCall).count() == 0


@pytest.mark.parametrize("ancestor", [True, False])
def test_summary_cannot_resend_attachment_turns(summary_api, ancestor):
    client, db, _, _, task, path = summary_api
    db.add(CodeAgentAttachmentTask(task_id=task.parent_task_id if ancestor else task.id,
                                   file_id="private-file", sha256="a" * 64))
    db.commit()
    assert client.post(path).status_code == 403


def test_summary_honors_original_task_quota(summary_api, monkeypatch):
    client, db, _, gateway, _, path = summary_api
    monkeypatch.setattr(gateway.settings, "model_task_token_budget", 1)
    assert client.post(path).status_code == 503
    assert db.query(ModelCall).count() == 0


def test_summary_keeps_the_task_checkpoint_budget_after_configuration_increases(summary_api):
    client, db, _, _, task, path = summary_api
    save_task_checkpoint(db, task.id, 1, {"loop_policy": {"task_token_budget": 1, "task_cost_budget": 0}}, None)
    assert client.post(path).status_code == 503
    assert db.query(ModelCall).count() == 0


def test_summary_respects_disabled_writer(summary_api, monkeypatch):
    client, db, _, gateway, _, path = summary_api
    monkeypatch.setattr(gateway.settings, "qwen_enable_writer", False)
    assert client.post(path).status_code == 503
    assert db.query(ModelCall).count() == 0


@pytest.mark.parametrize("reason, content", [
    ("length", '{"title":"截断","overview":"部分"}'),
    ("stop", "sensitive-provider-details"),
    ("tool_calls", '{"title":"工具","overview":"不应执行"}'),
])
def test_incomplete_or_invalid_model_response_offers_no_summary(summary_api, monkeypatch, reason, content):
    client, _, _, gateway, _, path = summary_api
    raw = {"choices": [{"message": {"content": content}, "finish_reason": reason}]}
    monkeypatch.setattr(gateway, "_open_request", lambda *_a, **_kw: io.BytesIO(json.dumps(raw).encode()))
    response = client.post(path)
    assert response.status_code == 503
    assert "sensitive-provider-details" not in response.text


def test_summary_transport_error_has_safe_message_and_failed_audit(summary_api, monkeypatch):
    client, db, _, gateway, task, path = summary_api

    def unavailable(request, *, timeout):
        raise TimeoutError("sensitive-provider-details")

    monkeypatch.setattr(gateway, "_open_request", unavailable)
    response = client.post(path)
    assert response.status_code == 503
    assert "sensitive-provider-details" not in response.text
    call = db.query(ModelCall).one()
    assert (call.task_id, call.status) == (task.id, "failed")
