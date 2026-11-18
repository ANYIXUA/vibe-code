from dataclasses import replace
from io import BytesIO
from types import SimpleNamespace
import json

import pytest


@pytest.fixture
def prepared_attachment(tmp_path, bound_test_runtime, monkeypatch):
    from app.api.routes import code_agent
    from app.core.runtime import bind_runtime
    from app.db.base import Base
    from app.db.models import CodeAgentTask
    from app.services.codeagent_attachments import store_attachment
    from app.services.persistence import update_codeagent_task_running

    settings = bound_test_runtime.settings.model_copy(update={
        "codeagent_attachment_root": str(tmp_path), "model_api_key": "fixture-key",
        "model_base_url": "https://fixture.invalid/v1", "model_max_retries": 0,
    })
    runtime = replace(bound_test_runtime, settings=settings)
    Base.metadata.create_all(runtime.engine)
    user = {"username": "alice", "role": "user", "tenant_id": "default", "permission_tags": ["public"]}
    monkeypatch.setattr(code_agent, "enqueue_codeagent_task", lambda *args, **kwargs: "1-0")
    with bind_runtime(runtime), runtime.session_factory() as db:
        def create(text="private short evidence\n", query="Explain the attachment"):
            file = store_attachment(db, settings, BytesIO(text.encode()), "notes.txt", "default", "alice")
            result = code_agent.queue_codeagent_task(code_agent.CodeAgentTaskRequest(file_id=file.id, query=query), user, db)
            task = db.get(CodeAgentTask, result["task"]["task_id"])
            update_codeagent_task_running(db, task, claim_id="claim")
            request = SimpleNamespace(task_id=task.id, session_id=task.session_id, tenant_id=task.tenant_id,
                requested_by=task.requested_by, execution_claim_id="claim", agent_name=task.agent_name,
                permission_tags=tuple(task.permission_tags), user_role="user")
            return task, request
        yield db, create


def test_preparation_yields_to_normal_agent_without_model_calls(prepared_attachment):
    from app.services import codeagent_attachment_run as runner
    from app.db.models import CodeAgentAttachmentTask, CodeAgentTaskEvent
    from app.services import codeagent_attachment_context as context
    db, create = prepared_attachment
    task, request = create()
    assert context.prepare_attachment_task(db, task, "claim", "user") is False
    assert task.status == "running"
    binding = db.get(CodeAgentAttachmentTask, task.id)
    assert binding.state["unified_agent"] is True
    payload = context.build_attachment_context(db, request, 8192)
    assert payload["kind"] == "quoted_untrusted_attachment"
    assert payload["untrusted_evidence"][0]["text"] == "private short evidence"
    events = db.query(CodeAgentTaskEvent).filter_by(task_id=task.id).all()
    assert {event.event for event in events} >= {"tool_call_started", "tool_call_completed"}
    assert "private short evidence" not in json.dumps([event.payload for event in events])
    assert context.attachment_model_context(db, request)["attachment_refs"] == ("F0P1",)
    assert context.attachment_verification(db, request, "Explanation [F0P1]", []) == ([], [], [])
    assert context.attachment_verification(db, request, "Explanation [F0P99]", [])[0]
    delivered = context.finalize_attachment_answer(db, request, "Explanation [F0P1]", [])
    assert "notes.txt" in delivered
    assert binding.result["sources"][0]["ref"] == "F0P1"


def test_worker_routes_prepared_attachment_through_ordinary_workflow(tmp_path, bound_test_runtime, monkeypatch):
    from app.api.routes import code_agent
    from app.core.runtime import bind_runtime
    from app.db.base import Base
    from app.db.models import CodeAgentAttachmentTask
    from app.services import codeagent_attachment_run as runner
    from app.services.codeagent_attachments import store_attachment
    from app.services.task_queue import CodeAgentQueueMessage
    from app.workers import codeagent_worker as worker

    settings = bound_test_runtime.settings.model_copy(update={"codeagent_attachment_root": str(tmp_path),
        "model_api_key": "fixture-key", "model_base_url": "https://fixture.invalid/v1"})
    runtime = replace(bound_test_runtime, settings=settings)
    Base.metadata.create_all(runtime.engine)
    user = {"username": "alice", "role": "user", "tenant_id": "default", "permission_tags": ["public"]}
    monkeypatch.setattr(code_agent, "enqueue_codeagent_task", lambda *args, **kwargs: "1-0")
    def forbidden_private_loop(*args, **kwargs):
        pytest.fail("Worker entered the removed private attachment QA loop")
    monkeypatch.setattr(runner, "_model_answer", forbidden_private_loop)
    workflow_tasks = []
    def workflow(db, task, *, required_claim_id):
        binding = db.get(CodeAgentAttachmentTask, task.id)
        assert binding.state["unified_agent"] and task.execution_claim_id == required_claim_id
        workflow_tasks.append(task.id)
        return {"final_report": "Ordinary Agent answer", "plan": [], "findings": [], "stop_reason": "completed"}
    monkeypatch.setattr(worker, "_run_workflow_with_event_persistence", workflow)
    with bind_runtime(runtime), runtime.session_factory() as db:
        file = store_attachment(db, settings, BytesIO(b"original attachment evidence"), "notes.txt", "default", "alice")
        result = code_agent.queue_codeagent_task(code_agent.CodeAgentTaskRequest(file_id=file.id, query="Explain"), user, db)
        task_id = result["task"]["task_id"]
        assert worker.process_queue_message(CodeAgentQueueMessage("1-0", task_id, "stream"))
        assert workflow_tasks == [task_id]
        final = code_agent.get_codeagent_task(task_id, user, db)["task"]
        assert final["status"] == "completed" and final["final_answer"] == "Ordinary Agent answer"


def test_inline_candidate_exceeding_runtime_budget_exposes_readable_file(prepared_attachment):
    from app.services import codeagent_attachment_context as context
    db, create = prepared_attachment
    task, request = create("small source line\n" * 270)
    assert context.prepare_attachment_task(db, task, "claim", "user") is False
    payload = context.build_attachment_context(db, request, 4000)
    assert payload["file"]["uri"].endswith("/content.md")
    assert payload["file"]["read_tool"] == "read_attachment_file"
    assert len(json.dumps(payload, ensure_ascii=False).encode()) <= 4000


@pytest.mark.parametrize("stop_reason", ["model_authentication", "task_timeout"])
def test_failed_normal_runtime_preserves_attachment_failure_metadata(prepared_attachment, stop_reason):
    from app.services import codeagent_attachment_context as context
    from app.db.models import CodeAgentAttachmentTask
    db, create = prepared_attachment
    task, request = create()
    assert context.prepare_attachment_task(db, task, "claim", "user") is False
    error = {"code": stop_reason, "status": 401}
    if stop_reason == "task_timeout":
        from datetime import datetime, timezone, timedelta
        db.get(CodeAgentAttachmentTask, task.id).deadline_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()
    context.record_attachment_failure(db, request, stop_reason, error)
    result = db.get(CodeAgentAttachmentTask, task.id).result
    assert result["stop_reason"] == stop_reason
    assert result["model_error"] == error and result["partial_result"] is True
    assert task.status == "running"


def test_long_markdown_location_can_be_read_with_scoped_line_provenance(prepared_attachment):
    from app.services import codeagent_attachment_context as context
    from app.services.codeagent_tool_gateway import ToolPolicyGateway, ToolCallContext, ToolCallRequest
    from app.db.models import CodeAgentToolCall, CodeAgentTaskEvent
    db, create = prepared_attachment
    task, request = create("ordinary content\n" * 2000 + "late unique evidence\n")
    assert context.prepare_attachment_task(db, task, "claim", "user") is False
    payload = context.build_attachment_context(db, request, 4096)
    assert len(json.dumps(payload, ensure_ascii=False).encode()) <= 4096
    assert "file" in payload and payload["file"]["uri"].endswith("/content.md")
    assert context.attachment_verification(db, request, "Guessed index fact [F0P1]", [])[0] == ["attachment_model_invalid_citation"]
    gateway = ToolPolicyGateway(db=db)
    tool_context = ToolCallContext(task.id, task.session_id, task.tenant_id, tuple(task.permission_tags),
        task.requested_by, "user", task.agent_name, "claim")
    result = gateway.execute(ToolCallRequest("read-long", tool_context, "read_attachment_file", {
        "uri": payload["file"]["uri"], "start_line": payload["file"]["line_count"] - 3, "max_lines": 4,
    }))
    assert result.status == "succeeded", result
    assert result.result["refs"] and result.result["start_line"] > 1
    # The tool response is metadata only. Citations become usable when its
    # requested text has actually entered an inference projection.
    read_ref = result.result["refs"][0]
    assert context.attachment_verification(db, request, f"Unseen [{read_ref}]", [])[0]
    refreshed = context.build_attachment_context(db, request, 8192)
    assert "late unique evidence" in json.dumps(refreshed)
    assert context.attachment_verification(db, request, f"Seen [{read_ref}]", []) == ([], [], [])
    assert "late unique evidence" not in json.dumps(db.query(CodeAgentToolCall).filter_by(task_id=task.id).all()[-1].result_summary)
    wrong = gateway.execute(ToolCallRequest("read-wrong", tool_context, "read_attachment_file", {
        "uri": "attachment://other/content.md", "start_line": 1, "max_lines": 4,
    }))
    assert wrong.status != "succeeded"


def test_attachment_tools_are_denied_without_current_attachment_binding(prepared_attachment):
    from app.services import codeagent_attachment_context as context
    from app.services.codeagent_tool_gateway import ToolPolicyGateway, ToolCallContext, ToolCallRequest
    from app.db.models import CodeAgentAttachmentTask
    db, create = prepared_attachment
    task, request = create()
    assert context.prepare_attachment_task(db, task, "claim", "user") is False
    binding = db.get(CodeAgentAttachmentTask, task.id)
    db.delete(binding)
    db.commit()
    assert context.build_attachment_context(db, request, 8192) is None
    tool_context = ToolCallContext(task.id, task.session_id, task.tenant_id, tuple(task.permission_tags),
        task.requested_by, "user", task.agent_name, "claim")
    for name, arguments in [("read_attachment_parts", {"refs": ["F0P1"]}),
                             ("search_attachment_parts", {"query": "private"}),
                             ("read_attachment_file", {"uri": "attachment://other/content.md", "start_line": 1})]:
        result = ToolPolicyGateway(db=db).decide(ToolCallRequest(name, tool_context, name, arguments))
        assert result.error_code == "ATTACHMENT_TOOL_SCOPE"


def test_repreparing_same_task_preserves_read_windows(prepared_attachment):
    from app.services import codeagent_attachment_context as context
    from app.services.codeagent_attachment_run import _binding_file
    from app.services.codeagent_attachments import attachment_directory
    from app.core.runtime import get_runtime
    from app.db.models import CodeAgentAttachmentTask
    db, create = prepared_attachment
    task, request = create("ordinary content\n" * 2000 + "late unique evidence\n")
    context.prepare_attachment_task(db, task, "claim", "user")
    binding = db.get(CodeAgentAttachmentTask, task.id)
    payload = context.build_attachment_context(db, request, 4096)
    context.execute_attachment_read(db, task, binding,
        attachment_directory(get_runtime().settings, _binding_file(db, task, binding).id),
        "read_attachment_file", {"uri": payload["file"]["uri"], "start_line": payload["file"]["line_count"] - 3, "max_lines": 4})
    db.commit()
    previous = binding.state["read_windows"]
    assert previous
    context.prepare_attachment_task(db, task, "claim", "user")
    assert db.get(CodeAgentAttachmentTask, task.id).state["read_windows"] == previous


def test_pending_attachment_finish_recovers_without_repeating_model(prepared_attachment):
    from app.services import codeagent_attachment_context as context
    from app.services.codeagent_agent_runtime import AgentRunRequest, AgentRuntime
    from app.services.codeagent_tool_gateway import ToolPolicyGateway
    from test_codeagent_durable_execution import ScriptedModel, interrupt_at
    from test_codeagent_dynamic_loop import finish
    db, create = prepared_attachment
    task, scoped = create()
    context.prepare_attachment_task(db, task, "claim", "user")
    request = AgentRunRequest(task.id, task.session_id, task.tenant_id, tuple(task.permission_tags),
        task.topic, task.requested_by, "user", task.agent_name, execution_claim_id="claim")
    first = AgentRuntime(gateway=ToolPolicyGateway(db=db), model=ScriptedModel([
        finish(answer="Attachment explanation [F0P1]", evidence_refs=())]))
    interrupt_at(first, request, "model_decision")
    assert "private short evidence" not in json.dumps(first._execution_snapshot)
    db.info.pop("attachment_exposure", None)  # A replacement process has no volatile evidence cache.
    context.prepare_attachment_task(db, task, "claim", "user")
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db), model=ScriptedModel([])).execute(request)
    assert result.stop_reason == "completed"
    assert "Attachment explanation [F0P1]" in task.final_report
    delivered = task.final_report
    list(AgentRuntime(gateway=ToolPolicyGateway(db=db), model=ScriptedModel([])).run(request))
    db.refresh(task)
    assert task.final_report == delivered


def test_prepared_attachment_uses_ordinary_role_policy_for_workspace_tools(prepared_attachment):
    from app.services import codeagent_attachment_context as context
    from app.services.codeagent_tool_gateway import ToolPolicyGateway, ToolCallContext, ToolCallRequest
    db, create = prepared_attachment
    task, request = create()
    tool_context = ToolCallContext(task.id, task.session_id, task.tenant_id, tuple(task.permission_tags),
        task.requested_by, "user", task.agent_name, "claim")
    gateway = ToolPolicyGateway(db=db)
    before = gateway.decide(ToolCallRequest("list-before", tool_context, "read_file", {"file_path": "README.md"}))
    assert before.error_code == "ATTACHMENT_TOOL_SCOPE"
    assert context.prepare_attachment_task(db, task, "claim", "user") is False
    after = gateway.decide(ToolCallRequest("list-after", tool_context, "read_file", {"file_path": "README.md"}))
    assert after.error_code != "ATTACHMENT_TOOL_SCOPE"


def test_file_line_window_supplies_only_requested_content(prepared_attachment):
    from app.services import codeagent_attachment_context as context
    from app.services.codeagent_tool_gateway import ToolPolicyGateway, ToolCallContext, ToolCallRequest
    db, create = prepared_attachment
    task, request = create("FIRST SECRET\n" + "ordinary line\n" * 800 + "LAST SECRET\n")
    assert context.prepare_attachment_task(db, task, "claim", "user") is False
    payload = context.build_attachment_context(db, request, 4096)
    tool_context = ToolCallContext(task.id, task.session_id, task.tenant_id, tuple(task.permission_tags),
        task.requested_by, "user", task.agent_name, "claim")
    gateway = ToolPolicyGateway(db=db)
    outcome = gateway.execute(ToolCallRequest("line", tool_context, "read_attachment_file", {
        "uri": payload["file"]["uri"], "start_line": payload["file"]["line_count"] - 1, "max_lines": 1}))
    assert outcome.status == "succeeded"
    refreshed = context.build_attachment_context(db, request, 8192)
    evidence = refreshed["untrusted_evidence"]
    assert len(evidence) == 1
    assert evidence[0]["text"] == "LAST SECRET"
    assert evidence[0]["start_line"] == payload["file"]["line_count"] - 1


def test_reading_one_line_per_part_remains_a_partial_review(prepared_attachment):
    from app.services import codeagent_attachment_context as context
    from app.db.models import CodeAgentAttachmentTask
    from app.services.codeagent_tool_gateway import ToolPolicyGateway, ToolCallContext, ToolCallRequest
    db, create = prepared_attachment
    task, request = create("ordinary line\n" * 1000)
    assert context.prepare_attachment_task(db, task, "claim", "user") is False
    payload = context.build_attachment_context(db, request, 4000)
    binding = db.get(CodeAgentAttachmentTask, task.id)
    tool_context = ToolCallContext(task.id, task.session_id, task.tenant_id, tuple(task.permission_tags),
        task.requested_by, "user", task.agent_name, "claim")
    gateway = ToolPolicyGateway(db=db)
    for index, item in enumerate(binding.state["document_index"]):
        result = gateway.execute(ToolCallRequest(f"line-{index}", tool_context, "read_attachment_file", {
            "uri": payload["file"]["uri"], "start_line": item["content_start_line"], "max_lines": 1}))
        assert result.status == "succeeded"
    context.build_attachment_context(db, request, 4000)
    answer = context.finalize_attachment_answer(db, request, "Partial explanation [F0P1]", [])
    assert binding.result["partial_result"] is True
    assert "阅读范围" in answer


@pytest.mark.parametrize("violation", ["tenant", "owner", "session", "claim", "expiry", "artifact", "cache"])
def test_context_enforces_binding_and_artifact_integrity(prepared_attachment, violation):
    from datetime import datetime, timedelta, timezone
    from app.services import codeagent_attachment_context as context
    from app.services.codeagent_attachment_run import AttachmentStopped
    from app.services.codeagent_attachments import attachment_directory
    from app.core.runtime import get_runtime
    from app.db.models import CodeAgentAttachmentTask, CodeAgentAttachment
    db, create = prepared_attachment
    task, request = create()
    assert context.prepare_attachment_task(db, task, "claim", "user") is False
    binding = db.get(CodeAgentAttachmentTask, task.id)
    if violation in {"tenant", "owner", "session", "claim"}:
        field = {"tenant": "tenant_id", "owner": "requested_by", "session": "session_id", "claim": "execution_claim_id"}[violation]
        setattr(request, field, "someone-else")
    elif violation == "expiry":
        db.get(CodeAgentAttachment, binding.file_id).expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()
    else:
        folder = attachment_directory(get_runtime().settings, binding.file_id)
        if violation == "artifact":
            (folder / f"{task.id}-content.md").write_text("tampered text", encoding="utf-8")
        else:
            path = next(folder.glob("*-root.json"))
            data = json.loads(path.read_text(encoding="utf-8"))
            data["segments"][0]["text"] = "forged evidence"
            data["characters"] = len("forged evidence")
            path.write_text(json.dumps(data), encoding="utf-8")
    from app.services.persistence import TaskStateConflict
    with pytest.raises((AttachmentStopped, TaskStateConflict)):
        context.build_attachment_context(db, request, 8192)


def test_successful_research_sources_get_scoped_citations(prepared_attachment):
    from app.services import codeagent_attachment_context as context
    from app.db.models import CodeAgentAttachmentTask
    db, create = prepared_attachment
    task, request = create()
    assert context.prepare_attachment_task(db, task, "claim", "user") is False
    observations = [{"tool_name": "deepresearch_retrieval", "status": "succeeded", "result": {
        "research_evidence": [{"claim": "supported fact", "citation": "manual.md:2", "supports_query": True},
                              {"claim": "unsupported fact", "citation": "wrong.md", "supports_query": False}]}}]
    payload = context.build_attachment_context(db, request, 8192, observations=observations)
    assert payload["untrusted_research_evidence"] == [{"ref": "R1", "text": "supported fact", "citation": "manual.md:2"}]
    assert context.attachment_verification(db, request, "Supported [R1]", observations) == ([], [], [])
    assert context.attachment_verification(db, request, "Unsupported [R2]", observations)[0]
    delivered = context.finalize_attachment_answer(db, request, "Supported [R1]", observations)
    assert "manual.md:2" in delivered
    assert db.get(CodeAgentAttachmentTask, task.id).result["sources"] == [{"ref": "R1", "citation": "manual.md:2"}]


def test_unified_model_accounting_keeps_pinned_route_and_normal_call_budget(prepared_attachment, monkeypatch):
    from app.services import codeagent_attachment_context as context
    from app.services.model_gateway import ModelGateway
    from app.services.model_governance import model_call_context
    from app.services.model_errors import ModelGatewayError
    from app.core.runtime import get_runtime
    from app.db.model_call import ModelCall
    db, create = prepared_attachment
    task, request = create()
    assert context.prepare_attachment_task(db, task, "claim", "user") is False
    context.build_attachment_context(db, request, 8192)
    runtime = get_runtime()
    model = ModelGateway(runtime.settings, session_factory=runtime.session_factory)
    sent = []
    def respond(request, **kwargs):
        sent.append(request.full_url)
        return BytesIO(b'{"choices":[{"message":{"content":"Answer [F0P1]"}}]}')
    monkeypatch.setattr(model, "_open_attachment_request", respond)
    for turn in range(1, 6):
        with model_call_context(task_id=task.id, tenant_id=task.tenant_id, execution_claim_id="claim", turn=turn,
                                **context.attachment_model_context(db, request)):
            model.chat_with_tools(messages=[{"role": "user", "content": "private short evidence"}], tools=[])
    assert len(sent) == 5
    records = db.query(ModelCall).filter_by(task_id=task.id).all()
    assert len(records) == 5 and all(record.attachment_request["refs"] == ["F0P1"] for record in records)
    changed = ModelGateway(runtime.settings.model_copy(update={"model_base_url": "https://changed.invalid/v1"}),
                           session_factory=runtime.session_factory)
    monkeypatch.setattr(changed, "_open_attachment_request", respond)
    with model_call_context(task_id=task.id, tenant_id=task.tenant_id, execution_claim_id="claim", turn=6,
                            **context.attachment_model_context(db, request)):
        with pytest.raises(ModelGatewayError) as error:
            changed.chat_with_tools(messages=[{"role": "user", "content": "question"}], tools=[])
    assert error.value.code == "attachment_model_config_changed"
    assert len(sent) == 5
