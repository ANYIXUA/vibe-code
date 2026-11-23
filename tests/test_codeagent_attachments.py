from __future__ import annotations

from hashlib import sha256
from io import BytesIO
from dataclasses import replace
from urllib.error import HTTPError
from zipfile import ZipFile

import pytest


def attachment_context(payload):
    import json
    return json.loads(payload["messages"][1]["content"])["untrusted_attachment_context"]


def conversation_history(payload):
    import json
    for message in payload["messages"]:
        if message["role"] != "user":
            continue
        try:
            data = json.loads(message["content"])
        except ValueError:
            continue
        if isinstance(data, dict) and "untrusted_conversation_history" in data:
            return data["untrusted_conversation_history"]
    return []


def test_attachment_upload_keeps_exact_bytes_and_checks_owner(tmp_path, bound_test_runtime):
    from app.db.base import Base
    from app.services.codeagent_attachments import AttachmentError, bind_attachment, store_attachment

    runtime = bound_test_runtime
    settings = runtime.settings.model_copy(update={"codeagent_attachment_root": str(tmp_path)})
    Base.metadata.create_all(runtime.engine)
    data = b"hello\nsecond line\n"
    with runtime.session_factory() as db:
        attachment = store_attachment(db, settings, BytesIO(data), "test.txt", "tenant-a", "alice")
        assert attachment.sha256 == sha256(data).hexdigest()
        assert attachment.detected_type == "txt"
        with pytest.raises(AttachmentError, match="Attachment not found"):
            bind_attachment(db, attachment.id, "tenant-a", "bob", "conversation")


def test_zip_checks_late_dangerous_entry_before_publishing(tmp_path):
    from app.services.codeagent_attachment_parser import ParseError, unpack_zip

    source = tmp_path / "input.zip"
    with ZipFile(source, "w") as archive:
        archive.writestr("valid.txt", "useful text")
        archive.writestr("..\\escaped.txt", "outside")
    output = tmp_path / "output"
    output.mkdir()
    with pytest.raises(ParseError) as exc:
        unpack_zip(source, output)
    assert exc.value.code == "unsafe_zip"
    assert not list(output.iterdir())


def test_parser_returns_located_csv_literals(tmp_path):
    from app.services.codeagent_attachment_parser import parse_file

    source = tmp_path / "data.csv"
    source.write_bytes(b"item,total\nfoo,=2+2\n")
    result = parse_file(source, "csv", 1000)
    assert [(page["location"], page["text"]) for page in result["segments"]] == [
        ("第 1–2 行，第 1–2 列", "item | total\nfoo | =2+2")
    ]


def test_worker_previews_file_without_question_and_detached_followup_omits_it(tmp_path, bound_test_runtime, monkeypatch):
    from app.api.routes import code_agent
    from app.core.runtime import bind_runtime
    from app.db.base import Base
    from app.services.codeagent_attachments import store_attachment
    from app.services.task_queue import CodeAgentQueueMessage
    from app.workers.codeagent_worker import process_queue_message

    original = bound_test_runtime
    runtime = replace(original, settings=original.settings.model_copy(update={"codeagent_attachment_root": str(tmp_path)}))
    Base.metadata.create_all(runtime.engine)
    user = {"username": "alice", "role": "user", "tenant_id": "default", "permission_tags": ["public"]}
    monkeypatch.setattr(code_agent, "enqueue_codeagent_task", lambda *args, **kwargs: "1-0")
    with bind_runtime(runtime), runtime.session_factory() as db:
        row = store_attachment(db, runtime.settings, BytesIO(b"private attachment marker\n"), "notes.txt", "default", "alice")
        root = code_agent.queue_codeagent_task(code_agent.CodeAgentTaskRequest(file_id=row.id), user, db)["task"]
        assert process_queue_message(CodeAgentQueueMessage(message_id="1-0", task_id=root["task_id"], source="stream"))
        db.expire_all()
        final = code_agent.get_codeagent_task(root["task_id"], user, db)["task"]
        assert final["status"] == "completed"
        assert final["attachment_result"]["stop_reason"] == "awaiting_user_intent"
        assert "private attachment marker" in final["final_answer"]
        detached = code_agent.fork_codeagent_task(root["task_id"],
            code_agent.ForkCodeAgentTaskRequest(query="plain follow-up", file_id=None), user, db)["task"]
        assert "attachment" not in detached
        from app.services.codeagent_agent_runtime import AgentRuntime
        from app.services.codeagent_tool_gateway import ToolPolicyGateway

        class FollowupModel:
            messages = None

            def chat_with_tools(self, *, messages, tools, **kwargs):
                from app.services.model_gateway import ModelAgentResponse, ModelGateway
                self.messages = messages
                decision = ModelGateway._parse_agent_decision({"content": "An independent answer."})
                return ModelAgentResponse(decision, "fixture", {})

        from app.services.codeagent_agent_runtime import AgentRunRequest
        from app.db.models import CodeAgentTask
        detached_row = db.get(CodeAgentTask, detached["task_id"])
        model = FollowupModel()
        list(AgentRuntime(gateway=ToolPolicyGateway(db=db), model=model).run(AgentRunRequest(
            task_id=detached_row.id, session_id=detached_row.session_id, tenant_id=detached_row.tenant_id,
            permission_tags=("public",), query=detached_row.topic, requested_by="alice", user_role="user", agent_name="general",
        )))
        assert model.messages is not None
        assert "private attachment marker" not in str(model.messages)


def test_pdf_question_and_followup_use_configured_model_directly(tmp_path, bound_test_runtime, monkeypatch):
    import json
    import pymupdf
    from app.api.routes import code_agent
    from app.core.runtime import bind_runtime
    from app.db.base import Base
    from app.db.model_call import ModelCall
    from app.db.models import CodeAgentTaskEvent
    from app.services.codeagent_attachments import store_attachment
    from app.services.model_gateway import ModelGateway
    from app.services.task_queue import CodeAgentQueueMessage
    from app.workers.codeagent_worker import process_queue_message

    original = bound_test_runtime
    settings = original.settings.model_copy(update={"codeagent_attachment_root": str(tmp_path),
        "model_api_key": "fixture-key", "model_base_url": "https://fixture.invalid/v1", "model_max_retries": 0})
    model = ModelGateway(settings, session_factory=original.session_factory)
    runtime = replace(original, settings=settings, model_gateway=model)
    Base.metadata.create_all(runtime.engine)
    user = {"username": "alice", "role": "user", "tenant_id": "default", "permission_tags": ["public"]}
    calls = []

    def answer(request, **kwargs):
        calls.append(json.loads(request.data))
        return BytesIO(b'{"choices":[{"message":{"content":"Penalty is 42 units [F0P2]."}}]}')

    monkeypatch.setattr(model, "_open_attachment_request", answer)
    monkeypatch.setattr(code_agent, "enqueue_codeagent_task", lambda *args, **kwargs: "1-0")
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((50, 50), "Introduction")
        pdf.new_page().insert_text((50, 50), "The penalty is 42 units.")
        data = pdf.tobytes()
    with bind_runtime(runtime), runtime.session_factory() as db:
        file = store_attachment(db, settings, BytesIO(data), "private-filename.pdf", "default", "alice")
        task = code_agent.queue_codeagent_task(
            code_agent.CodeAgentTaskRequest(file_id=file.id, query="Penalty?"), user, db)["task"]
        task_id = task["task_id"]
        assert process_queue_message(CodeAgentQueueMessage("1-0", task_id, "stream"))
        db.expire_all()
        final = code_agent.get_codeagent_task(task_id, user, db)["task"]
        assert final["status"] == "completed", (final.get("last_error"), final.get("attachment_result"))
        assert "Penalty is 42 units [F0P2]." in final["final_answer"]
        assert len(calls) == db.query(ModelCall).filter_by(task_id=task_id).count() == 1
        request = json.dumps(calls[0])
        assert "The penalty is 42 units" in request
        assert "private-filename.pdf" not in request
        assert final["attachment_result"]["sources"] == [{"ref": "F0P2", "file": "private-filename.pdf", "location": "第 2 页"}]
        assert all("42 units" not in json.dumps(event.payload) for event in db.query(CodeAgentTaskEvent).filter_by(task_id=task_id))

        followup = code_agent.fork_codeagent_task(task_id, code_agent.ForkCodeAgentTaskRequest(
            query="What is the penalty?"), user, db)["task"]
        assert process_queue_message(CodeAgentQueueMessage("2-0", followup["task_id"], "stream"))
        db.expire_all()
        second = code_agent.get_codeagent_task(followup["task_id"], user, db)["task"]
        assert second["attachment_result"]["stop_reason"] == "completed"
        assert "Penalty is 42 units [F0P2]." in second["final_answer"]
        assert len(calls) == 2

        queued = code_agent.fork_codeagent_task(followup["task_id"], code_agent.ForkCodeAgentTaskRequest(
            query="Repeat the penalty."), user, db)["task"]
        changed = settings.model_copy(update={"model_base_url": "https://changed.invalid/v1"})
        changed_model = ModelGateway(changed, session_factory=runtime.session_factory)
        monkeypatch.setattr(changed_model, "_open_attachment_request", answer)
        with bind_runtime(replace(runtime, settings=changed, model_gateway=changed_model)):
            assert process_queue_message(CodeAgentQueueMessage("3-0", queued["task_id"], "stream"))
        db.expire_all()
        fallback = code_agent.get_codeagent_task(queued["task_id"], user, db)["task"]
        assert fallback["attachment_result"]["stop_reason"] == "attachment_model_config_changed"
        assert len(calls) == 2


def test_question_sheet_uses_rag_to_answer_both_questions(tmp_path, bound_test_runtime, monkeypatch):
    import json

    from app.api.routes import code_agent
    from app.core.runtime import bind_runtime
    from app.db.base import Base
    from app.workers import codeagent_worker as worker
    from app.services.codeagent_attachments import store_attachment
    from app.services.codeagent_mcp_tools import MCPToolResult
    from app.services.codeagent_tool_gateway import ToolPolicyGateway
    from app.services.model_gateway import ModelGateway
    from app.services.model_governance import current_model_context
    from app.services.task_queue import CodeAgentQueueMessage
    from app.workers.codeagent_worker import process_queue_message

    original = bound_test_runtime
    settings = original.settings.model_copy(update={
        "codeagent_attachment_root": str(tmp_path),
        "rag_node_enabled": True,
        "model_api_key": "fixture-key",
        "model_base_url": "https://fixture.invalid/v1",
        "model_max_retries": 0,
    })
    model = ModelGateway(settings, session_factory=original.session_factory)
    runtime = replace(original, settings=settings, model_gateway=model)
    Base.metadata.create_all(runtime.engine)
    user = {"username": "alice", "role": "user", "tenant_id": "default", "permission_tags": ["public"]}
    questions = ["虚构型号 X200 和 X200PRO 有什么区别？", "虚构设备报错 102 怎么处理？"]
    queries = [questions[0], "虚构型号 X200 输入规格", questions[1]]
    facts = ["X200PRO 支持双路输入。", "X200 支持单路输入。", "该设备的 102 表示传感器离线。"]
    model_calls, searches = [], []

    def answer(request, **kwargs):
        payload = json.loads(request.data)
        model_calls.append(payload)
        if len(model_calls) <= len(queries):
            turn = len(model_calls)
            assert "deepresearch_retrieval" in [tool["function"]["name"] for tool in payload["tools"]]
            message = {"tool_calls": [{"id": f"rag-{turn}", "type": "function", "function": {
                "name": "deepresearch_retrieval",
                "arguments": json.dumps({"user_query": queries[turn - 1]}, ensure_ascii=False),
            }}]}
        else:
            sent = "\n".join(item.get("content") or "" for item in payload["messages"])
            assert all(fact in sent for fact in facts)
            message = {"content": f"1. {facts[0]} [R1] {facts[1]} [R2]\n2. {facts[2]} [R3]"}
        return BytesIO(json.dumps({"choices": [{"message": message}]}).encode())

    def search(name, arguments):
        assert name == "deepresearch_retrieval"
        assert arguments == {"user_query": queries[len(searches)]}
        context = current_model_context()
        assert context.tenant_id == "default" and context.permission_tags == ("public",)
        index = len(searches)
        searches.append(arguments["user_query"])
        return MCPToolResult(name, arguments, "success", {"research_evidence": [
            {"claim": facts[index], "citation": f"fixture/manual.md:{index + 1}", "supports_query": True},
        ]})

    monkeypatch.setattr(model, "_open_attachment_request", answer)
    monkeypatch.setattr(worker, "ToolPolicyGateway", lambda *, db: ToolPolicyGateway(db=db, mcp_call=search))
    monkeypatch.setattr(code_agent, "enqueue_codeagent_task", lambda *args, **kwargs: "1-0")
    with bind_runtime(runtime), runtime.session_factory() as db:
        file = store_attachment(db, settings, BytesIO("\n".join(questions).encode()), "问题.txt", "default", "alice")
        task = code_agent.queue_codeagent_task(
            code_agent.CodeAgentTaskRequest(file_id=file.id, query="这些问题你给我解答一下"), user, db)["task"]
        assert process_queue_message(CodeAgentQueueMessage("1-0", task["task_id"], "stream"))
        db.expire_all()
        final = code_agent.get_codeagent_task(task["task_id"], user, db)["task"]
        assert searches == queries
        assert final["attachment_result"]["stop_reason"] == "completed"
        assert all(fact in final["final_answer"] for fact in facts)
        assert final["attachment_result"]["sources"] == [
            {"ref": "R1", "citation": "fixture/manual.md:1"},
            {"ref": "R2", "citation": "fixture/manual.md:2"},
            {"ref": "R3", "citation": "fixture/manual.md:3"},
        ]


def test_provider_retries_use_shared_model_budget_and_account_each_attempt(tmp_path, bound_test_runtime, monkeypatch):
    from app.api.routes import code_agent
    from app.core.runtime import bind_runtime
    from app.db.base import Base
    from app.db.model_call import ModelCall
    from app.services.codeagent_attachments import store_attachment
    from app.services.model_gateway import ModelGateway
    from app.services.task_queue import CodeAgentQueueMessage
    from app.workers.codeagent_worker import process_queue_message

    original = bound_test_runtime
    settings = original.settings.model_copy(update={"codeagent_attachment_root": str(tmp_path),
        "model_api_key": "fixture-key", "model_base_url": "https://fixture.invalid/v1", "model_max_retries": 6})
    model = ModelGateway(settings, session_factory=original.session_factory)
    runtime = replace(original, settings=settings, model_gateway=model)
    Base.metadata.create_all(runtime.engine)
    user = {"username": "alice", "role": "user", "tenant_id": "default", "permission_tags": ["public"]}
    calls = []

    def temporary_failure(request, **kwargs):
        calls.append(request.full_url)
        raise HTTPError(request.full_url, 503, "fixture", {}, None)

    monkeypatch.setattr(model, "_open_attachment_request", temporary_failure)
    monkeypatch.setattr(code_agent, "enqueue_codeagent_task", lambda *args, **kwargs: "1-0")
    with bind_runtime(runtime), runtime.session_factory() as db:
        file = store_attachment(db, settings, BytesIO(b"This is known evidence."), "notes.txt", "default", "alice")
        task = code_agent.queue_codeagent_task(
            code_agent.CodeAgentTaskRequest(file_id=file.id, query="What is known?"), user, db)["task"]
        task_id = task["task_id"]
        assert process_queue_message(CodeAgentQueueMessage("1-0", task_id, "stream"))
        db.expire_all()
        final = code_agent.get_codeagent_task(task_id, user, db)["task"]
        assert len(calls) == db.query(ModelCall).filter_by(task_id=task_id).count() == settings.model_max_retries + 1
        assert final["status"] == "failed"
        assert final["attachment_result"]["stop_reason"] == "model_unavailable"
        assert final["attachment_result"]["model_error"]["retry_budget_consumed"]
        assert "This is known evidence" not in final["final_answer"]


def test_model_can_read_more_scoped_parts_without_auditing_their_text(tmp_path, bound_test_runtime, monkeypatch):
    import json
    from app.api.routes import code_agent
    from app.core.runtime import bind_runtime
    from app.db.base import Base
    from app.db.models import CodeAgentToolCall
    from app.services.codeagent_attachments import store_attachment
    from app.services.model_gateway import ModelGateway
    from app.services.task_queue import CodeAgentQueueMessage
    from app.workers.codeagent_worker import process_queue_message

    original = bound_test_runtime
    # Keep the last segment outside the initial context to exercise scoped reads.
    settings = original.settings.model_copy(update={
        "codeagent_attachment_root": str(tmp_path), "codeagent_agent_context_budget_tokens": 8000,
        "model_api_key": "fixture-key", "model_base_url": "https://fixture.invalid/v1", "model_max_retries": 0,
    })
    model = ModelGateway(settings, session_factory=original.session_factory)
    runtime = replace(original, settings=settings, model_gateway=model)
    Base.metadata.create_all(runtime.engine)
    user = {"username": "alice", "role": "user", "tenant_id": "default", "permission_tags": ["public"]}
    calls = []

    def answer(request, **kwargs):
        calls.append(json.loads(request.data))
        if len(calls) == 1:
            message = {"tool_calls": [{"id": "fixture-call", "type": "function", "function": {
                "name": "read_attachment_parts", "arguments": '{"refs":["F0P5"]}'}}]}
        else:
            message = {"content": "Last entry is present [F0P5]."}
        return BytesIO(json.dumps({"choices": [{"message": message}]}).encode())

    monkeypatch.setattr(model, "_open_attachment_request", answer)
    monkeypatch.setattr(code_agent, "enqueue_codeagent_task", lambda *args, **kwargs: "1-0")
    data = ("\n".join(["x" * 1000] * 4 + ["last-entry-marker " + "y" * 985])).encode()
    with bind_runtime(runtime), runtime.session_factory() as db:
        file = store_attachment(db, settings, BytesIO(data), "long.txt", "default", "alice")
        task = code_agent.queue_codeagent_task(
            code_agent.CodeAgentTaskRequest(file_id=file.id, query="Review the file"), user, db)["task"]
        assert process_queue_message(CodeAgentQueueMessage("1-0", task["task_id"], "stream"))
        db.expire_all()
        final = code_agent.get_codeagent_task(task["task_id"], user, db)["task"]
        assert len(calls) == 2, final
        assert "last-entry-marker" not in json.dumps(calls[0])
        assert "last-entry-marker" in json.dumps(calls[1])
        assert final["attachment_result"]["sources"][0]["location"] == "第 5–5 行"
        tool = db.query(CodeAgentToolCall).filter_by(task_id=task["task_id"], tool_name="read_attachment_parts").one()
        assert "last-entry-marker" not in json.dumps(tool.result_summary)

@pytest.mark.parametrize("operation", ["read", "search_log", "search_conversation"])
def test_long_attachment_reads_late_evidence_with_locations(tmp_path, bound_test_runtime, monkeypatch, operation):
    import json
    from app.api.routes import code_agent
    from app.core.runtime import bind_runtime
    from app.db.base import Base
    from app.db.models import CodeAgentToolCall
    from app.services.codeagent_attachments import store_attachment
    from app.services.model_gateway import ModelGateway
    from app.services.task_queue import CodeAgentQueueMessage
    from app.workers.codeagent_worker import process_queue_message

    original = bound_test_runtime
    settings = original.settings.model_copy(update={"codeagent_attachment_root": str(tmp_path),
        "model_api_key": "fixture-key", "model_base_url": "https://fixture.invalid/v1", "model_max_retries": 0})
    model = ModelGateway(settings, session_factory=original.session_factory)
    runtime = replace(original, settings=settings, model_gateway=model)
    Base.metadata.create_all(runtime.engine)
    user = {"username": "alice", "role": "user", "tenant_id": "default", "permission_tags": ["public"]}
    if operation == "search_conversation":
        marker = "Customer: corrected-deadline is Friday. Agent: acknowledged."
        query, topic, filename = "corrected-deadline", "梳理这份沟通记录", "conversation.txt"
    else:
        marker = "12:05 ERROR request-9 database connection refused; retry exhausted."
        query, topic, filename = "request-9", "分析这份运行日志", "service.log"
    rows = ["Routine record " + "x" * 980 for _ in range(160)]
    rows[149] = marker + " " + "y" * (995 - len(marker))
    data = "\n".join(rows).encode()
    calls = []

    def answer(request, **kwargs):
        payload = json.loads(request.data)
        calls.append(payload)
        if len(calls) == 1:
            assert marker not in str(payload)
            tool = "read_attachment_parts" if operation == "read" else "search_attachment_parts"
            arguments = {"refs": ["F0P150"]} if operation == "read" else {"query": query}
            message = {"tool_calls": [{"id": "late-evidence", "type": "function", "function": {
                "name": tool, "arguments": json.dumps(arguments)}}]}
        else:
            evidence = attachment_context(payload)["untrusted_evidence"]
            assert any(item["ref"] == "F0P150" and marker in item["text"]
                       and item["location"] == "第 150–150 行" for item in evidence)
            if operation != "read":
                assert {item["ref"] for item in evidence} & {"F0P149", "F0P151"}
            message = {"content": f"{marker} [F0P150]"}
        return BytesIO(json.dumps({"choices": [{"message": message}]}).encode())

    monkeypatch.setattr(model, "_open_attachment_request", answer)
    monkeypatch.setattr(code_agent, "enqueue_codeagent_task", lambda *args, **kwargs: "1-0")
    with bind_runtime(runtime), runtime.session_factory() as db:
        file = store_attachment(db, settings, BytesIO(data), filename, "default", "alice")
        task = code_agent.queue_codeagent_task(
            code_agent.CodeAgentTaskRequest(file_id=file.id, query=topic), user, db)["task"]
        assert process_queue_message(CodeAgentQueueMessage("1-0", task["task_id"], "stream"))
        db.expire_all()
        final = code_agent.get_codeagent_task(task["task_id"], user, db)["task"]
        assert final["attachment_result"]["stop_reason"] == "completed", final
        assert marker in final["final_answer"]
        assert "160" in final["final_answer"]  # Reading coverage must not imply a full-document review.
        assert final["attachment_result"]["partial_result"] is True
        tool_name = "read_attachment_parts" if operation == "read" else "search_attachment_parts"
        tool = db.query(CodeAgentToolCall).filter_by(task_id=task["task_id"], tool_name=tool_name).one()
        assert "F0P150" in str(tool.result_summary)
        assert marker not in str(tool.result_summary)


def test_attachment_search_has_no_false_hits_or_cross_file_neighbors():
    from app.services.codeagent_attachment_run import _search_parts

    parts = {
        "F1P1": {"ref": "F1P1", "text": "11:00 started"},
        "F1P2": {"ref": "F1P2", "text": "11:01 request-9 connection refused"},
        "F2P1": {"ref": "F2P1", "text": "An unrelated conversation"},
    }
    assert [part["ref"] for part in _search_parts(parts, "request-9")] == ["F1P2", "F1P1"]
    assert _search_parts(parts, "absent-marker") == []


def test_attachment_citation_repair_receives_the_original_answer(tmp_path, bound_test_runtime, monkeypatch):
    import json
    from app.api.routes import code_agent
    from app.core.runtime import bind_runtime
    from app.db.base import Base
    from app.db.models import CodeAgentTask
    from app.services.codeagent_attachments import store_attachment
    from app.services.codeagent_response_preview import read_finished_response_previews
    from app.services.model_gateway import ModelGateway
    from app.services.task_queue import CodeAgentQueueMessage
    from app.workers.codeagent_worker import process_queue_message
    from test_codeagent_response_preview import MemoryRedis

    original = bound_test_runtime
    settings = original.settings.model_copy(update={"codeagent_attachment_root": str(tmp_path),
        "model_api_key": "fixture-key", "model_base_url": "https://fixture.invalid/v1", "model_max_retries": 0})
    model = ModelGateway(settings, session_factory=original.session_factory)
    runtime = replace(original, settings=settings, model_gateway=model, redis_client=MemoryRedis())
    Base.metadata.create_all(runtime.engine)
    user = {"username": "alice", "role": "user", "tenant_id": "default", "permission_tags": ["public"]}
    draft = "通用建议：对同一文档的相邻块去重，并限制每个文档进入最终结果的块数。"
    calls = []

    def answer(request, **kwargs):
        payload = json.loads(request.data)
        calls.append(payload)
        if len(calls) == 1:
            content = draft
        else:
            assert payload["messages"][-2]["role"] == "assistant"
            assert json.loads(payload["messages"][-2]["content"])["final_answer"] == draft
            content = "问题来自 [F0P1]。" + draft
        return BytesIO(json.dumps({"choices": [{"message": {"content": content}}]}).encode())

    monkeypatch.setattr(model, "_open_attachment_request", answer)
    monkeypatch.setattr(code_agent, "enqueue_codeagent_task", lambda *args, **kwargs: "1-0")
    with bind_runtime(runtime), runtime.session_factory() as db:
        file = store_attachment(db, settings, BytesIO("相邻块挤占前五名怎么办？".encode()), "问题.txt", "default", "alice")
        task = code_agent.queue_codeagent_task(
            code_agent.CodeAgentTaskRequest(file_id=file.id, query="请回答附件问题"), user, db)["task"]
        assert process_queue_message(CodeAgentQueueMessage("1-0", task["task_id"], "stream"))
        db.expire_all()
        final = code_agent.get_codeagent_task(task["task_id"], user, db)["task"]
        assert final["attachment_result"]["stop_reason"] == "completed", final
        assert len(calls) == 2
        assert "中文" in calls[0]["messages"][0]["content"]
        assert draft in final["final_answer"]
        stored = db.get(CodeAgentTask, task["task_id"])
        previews = read_finished_response_previews(runtime.redis_client, task_id=stored.id,
            execution_claim_id=stored.execution_claim_id, tenant_id=stored.tenant_id, owner_username=stored.requested_by)
        assert [preview["state"] for preview in previews] == ["verified"]
        assert previews[0]["text"] == final["final_answer"]


@pytest.fixture
def code_attachment_conversation(tmp_path, bound_test_runtime, monkeypatch):
    import json
    from app.api.routes import code_agent
    from app.core.runtime import bind_runtime
    from app.db.base import Base
    from app.services.codeagent_attachments import store_attachment
    from app.services.model_gateway import ModelGateway
    from app.services.task_queue import CodeAgentQueueMessage
    from app.workers.codeagent_worker import process_queue_message

    settings = bound_test_runtime.settings.model_copy(update={
        "codeagent_attachment_root": str(tmp_path),
        "model_api_key": "fixture-key",
        "model_base_url": "https://fixture.invalid/v1",
        "model_max_retries": 0,
        "web_research_enabled": True,
        "bocha_api_key": "fixture-search-key",
    })
    model = ModelGateway(settings, session_factory=bound_test_runtime.session_factory)
    runtime = replace(bound_test_runtime, settings=settings, model_gateway=model)
    Base.metadata.create_all(runtime.engine)
    user = {"username": "alice", "role": "user", "tenant_id": "default", "permission_tags": ["public"]}
    calls = []
    replies = []

    def respond(request, **kwargs):
        payload = json.loads(request.data)
        calls.append(payload)
        message = replies.pop(0) if len(replies) > 1 else replies[0]
        return BytesIO(json.dumps({"choices": [{"message": message}]}).encode())

    monkeypatch.setattr(model, "_open_attachment_request", respond)
    monkeypatch.setattr(code_agent, "enqueue_codeagent_task", lambda *args, **kwargs: "1-0")
    with bind_runtime(runtime), runtime.session_factory() as db:
        def run(query, *messages, parent=None, replacement=False, contents=None, filename=None, web_search=None):
            replies[:] = messages
            if parent is None or replacement:
                if contents is None:
                    contents = b'from fastapi import FastAPI\napp = FastAPI()\n@app.get("/ready")\ndef ready():\n    return {"ready": True}\n'
                filename = filename or ("replacement.py" if replacement else "private.py")
                file = store_attachment(db, settings, BytesIO(contents), filename, "default", "alice")
            if parent is None:
                queued = code_agent.queue_codeagent_task(
                    code_agent.CodeAgentTaskRequest(query=query, file_id=file.id), user, db)
            else:
                fields = {"file_id": file.id} if replacement else {}
                queued = code_agent.fork_codeagent_task(parent,
                    code_agent.ForkCodeAgentTaskRequest(query=query, web_search=web_search, **fields), user, db)
            task_id = queued["task"]["task_id"]
            assert process_queue_message(CodeAgentQueueMessage("1-0", task_id, "stream"))
            db.expire_all()
            return code_agent.get_codeagent_task(task_id, user, db)["task"]

        yield run, calls


def test_topicless_web_search_clarifies_without_reading_the_inherited_attachment(code_attachment_conversation):
    run, calls = code_attachment_conversation
    first = run("这个代码是干什么的？", {"content": "它定义了一个就绪检查接口。[F0P1]"})
    assert first["status"] == "completed"
    calls.clear()

    followup = run("重新检索一下", {"content": "这是不应调用模型生成的答复。"},
                   parent=first["task_id"], web_search=True)

    assert followup["status"] == "completed"
    assert "请告诉我想重新检索的主题" in followup["final_answer"]
    assert "阅读范围" not in followup["final_answer"]
    assert followup["attachment_result"]["sources"] == []
    assert calls == []


@pytest.mark.parametrize(("filename", "contents", "source_line", "explanation", "location"), [
    ("private.py", None, '@app.get("/ready")',
     "这段 Python 代码创建 FastAPI 应用，并提供 GET /ready 就绪检查。", "第 1–5 行"),
    ("Ready.JAVA", b"final class Ready {\n    boolean check() { return true; }\n}\n",
     "boolean check()", "这个 Java 类的 check 方法返回 true。", "第 1–3 行"),
    ("ready.go", b"package health\n\nfunc Ready() bool { return true }\n",
     "func Ready() bool", "这个 Go 包提供返回 true 的 Ready 函数。", "第 1–3 行"),
])
def test_uploaded_source_can_explain_code_with_structured_source_refs(
        code_attachment_conversation, filename, contents, source_line, explanation, location):
    import json

    run, calls = code_attachment_conversation
    draft = {"action": "finish", "decision_summary": "解释已上传的源码", "reason_codes": [],
             "final_answer": explanation, "evidence_refs": ["F0P1"]}
    result = run("这个代码是干什么的？", {"content": json.dumps(draft)}, contents=contents, filename=filename)

    payload = attachment_context(calls[0])
    assert source_line in payload["untrusted_evidence"][0]["text"]
    assert result["attachment_result"]["stop_reason"] == "completed"
    assert explanation in result["final_answer"]
    assert result["attachment_result"]["sources"] == [
        {"ref": "F0P1", "file": filename, "location": location}
    ]
    assert len(calls) == 1


def test_python_followup_receives_previous_answer_only_for_same_attachment(code_attachment_conversation):
    import json

    run, calls = code_attachment_conversation
    question = "这个代码是干什么的？"
    answer = "它定义了一个就绪检查接口 GET /ready。[F0P1]"
    first = run(question, {"content": answer})
    preview = run("", parent=first["task_id"])
    assert preview["attachment_result"]["stop_reason"] == "awaiting_user_intent"
    followup = run("你刚才说的那个接口返回什么？", {"content": "它返回 ready 为 true。[F0P1]"},
                   parent=preview["task_id"])
    assert followup["attachment_result"]["stop_reason"] == "completed"
    assert conversation_history(calls[-1]) == [{"question": question, "answer": answer}]
    assert "private.py" not in str(calls[-1]["messages"])

    run("这个文件做什么？", {"content": "它提供就绪检查。[F0P1]"},
        parent=followup["task_id"], replacement=True)
    assert not conversation_history(calls[-1])


def test_python_followup_can_read_late_source_even_with_long_history(code_attachment_conversation):
    import json

    run, calls = code_attachment_conversation
    contents = b"".join(f"# file line {i:03} ".encode() + b"x" * 63 + b"\n" for i in range(105))
    read_first = {"tool_calls": [{"id": "first-part", "type": "function", "function": {
        "name": "read_attachment_parts", "arguments": '{"refs":["F0P1"]}'}}]}
    first = run("这个代码是干什么的？", read_first, {"content": "This is a Python attachment. " * 90 + "[F0P1]"},
                contents=contents)
    assert first["attachment_result"]["stop_reason"] == "completed"
    followup_start = len(calls)
    more = {"tool_calls": [{"id": "late-part", "type": "function", "function": {
        "name": "read_attachment_parts", "arguments": '{"refs":["F0P7"]}'}}]}
    followup = run("你刚才说的文件结尾是什么？", more, {"content": "结尾仍然是注释。[F0P7]"}, parent=first["task_id"])

    assert conversation_history(calls[followup_start])
    assert followup["attachment_result"]["stop_reason"] == "completed"
    assert followup["attachment_result"]["sources"][0]["ref"] == "F0P7"


@pytest.mark.parametrize(("reply", "reason"), [
    ({"content": "它提供就绪检查。"}, "attachment_model_missing_citation"),
    ({"content": "它提供就绪检查。[F0P999]"}, "attachment_model_invalid_citation"),
    ({"tool_calls": [{"id": "bad-call", "type": "function", "function": {
        "name": "read_attachment_parts", "arguments": '{"refs":["F0P999"]}'}}]},
     "attachment_model_invalid_tool_call"),
])
def test_attachment_fallback_identifies_why_answer_was_rejected(code_attachment_conversation, reply, reason):
    run, _ = code_attachment_conversation
    result = run("这段代码做什么？", *([reply] * 4))
    assert result["status"] == "failed"
    if reason == "attachment_model_invalid_tool_call":
        assert result["attachment_result"]["stop_reason"] == "duplicate_tool_call"
    else:
        assert reason in result["attachment_result"]["verification"]["reason_codes"]
    assert result["attachment_result"]["partial_result"]
    assert "F0P999" not in result["final_answer"]


def test_attachment_rejects_invalid_structured_ref_even_with_valid_inline_ref(code_attachment_conversation):
    import json

    run, _ = code_attachment_conversation
    draft = {"action": "finish", "decision_summary": "解释已上传的源码", "reason_codes": [],
             "final_answer": "它提供就绪检查。[F0P1]", "evidence_refs": ["F0P999"]}
    result = run("这段代码做什么？", {"content": json.dumps(draft)})

    assert result["status"] == "failed"
    assert "attachment_model_invalid_citation" in result["attachment_result"]["verification"]["reason_codes"]
    assert "它提供就绪检查。" not in result["final_answer"]


def test_attachment_can_repair_citations_when_previous_draft_exceeds_budget(code_attachment_conversation):
    run, calls = code_attachment_conversation
    draft = "未引用的长答复。" * 2000
    answer = "它提供就绪检查。[F0P1]"
    result = run("这段代码做什么？", {"content": draft}, {"content": answer})

    assert result["attachment_result"]["stop_reason"] == "completed"
    assert answer in result["final_answer"]
    assert len(calls) == 2
    assert all(draft not in message["content"] for message in calls[1]["messages"])


def test_attachment_recovers_from_malformed_model_tool_arguments(code_attachment_conversation):
    run, calls = code_attachment_conversation
    broken = {"tool_calls": [{"id": "malformed", "type": "function", "function": {
        "name": "read_attachment_parts", "arguments": "not JSON"}}]}
    answer = "它提供就绪检查。[F0P1]"
    result = run("这段代码做什么？", broken, {"content": answer})

    assert result["attachment_result"]["stop_reason"] == "completed"
    assert answer in result["final_answer"]
    assert len(calls) == 2


@pytest.mark.parametrize("via_proxy", [False, True])
@pytest.mark.parametrize("http_status, expected_reason", [(200, "completed"), (401, "model_authentication"),
                                                         (503, "model_unavailable"), (302, "model_http_error")])
def test_attachment_real_http_transport_reports_provider_errors(
        tmp_path, bound_test_runtime, monkeypatch, via_proxy, http_status, expected_reason):
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from app.api.routes import code_agent
    from app.core.runtime import bind_runtime
    from app.db.base import Base
    from app.db.model_call import ModelCall
    from app.services.codeagent_attachments import store_attachment
    from app.services.model_gateway import ModelGateway
    from app.services.task_queue import CodeAgentQueueMessage
    from app.workers.codeagent_worker import process_queue_message

    requests = []

    class Provider(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            body = json.dumps({"choices": [{"message": {"content": "Known value is 42 [F0P1]."}}]}).encode()
            self.send_response(http_status)
            if http_status == 302:
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/unexpected")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            address = f"http://127.0.0.1:{server.server_port}"
            for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy", "NO_PROXY"):
                monkeypatch.delenv(key, raising=False)
            monkeypatch.setenv("no_proxy", "" if via_proxy else "*")
            monkeypatch.setenv("http_proxy", address if via_proxy else "")
            base_url = "http://model-service.invalid/v1" if via_proxy else address + "/v1"
            original = bound_test_runtime
            settings = original.settings.model_copy(update={"codeagent_attachment_root": str(tmp_path),
                "model_api_key": "fixture-key", "model_base_url": base_url, "model_max_retries": 0})
            model = ModelGateway(settings, session_factory=original.session_factory)
            runtime = replace(original, settings=settings, model_gateway=model)
            Base.metadata.create_all(runtime.engine)
            user = {"username": "alice", "role": "user", "tenant_id": "default", "permission_tags": ["public"]}
            monkeypatch.setattr(code_agent, "enqueue_codeagent_task", lambda *args, **kwargs: "1-0")
            with bind_runtime(runtime), runtime.session_factory() as db:
                file = store_attachment(db, settings, BytesIO(b"Known value is 42."), "notes.txt", "default", "alice")
                task = code_agent.queue_codeagent_task(
                    code_agent.CodeAgentTaskRequest(file_id=file.id, query="What is known?"), user, db)["task"]
                assert process_queue_message(CodeAgentQueueMessage("1-0", task["task_id"], "stream"))
                db.expire_all()
                final = code_agent.get_codeagent_task(task["task_id"], user, db)["task"]
                assert final["attachment_result"]["stop_reason"] == expected_reason, final
                assert len(requests) == 1
                expected_path = base_url + "/chat/completions" if via_proxy else "/v1/chat/completions"
                assert requests[0][0] == expected_path
                assert "Known value is 42." in str(requests[0][1]["messages"])
                ledger = db.query(ModelCall).filter_by(task_id=task["task_id"]).one()
                if http_status != 200:
                    assert final["attachment_result"]["model_error"]["status"] == http_status
                    assert final["attachment_result"]["model_error"]["code"] == expected_reason
                    assert final["status"] == "failed" and final["last_error"]
                    assert ledger.http_status == http_status
                    assert "fixture-key" not in str(final)
                else:
                    assert "Known value is 42 [F0P1]." in final["final_answer"]
        finally:
            server.shutdown()
            thread.join(timeout=5)


def test_multipart_upload_counts_stream_bytes_and_releases_failed_reservation(tmp_path, make_test_runtime):
    import asyncio
    from starlette.requests import Request

    from app.api.routes.code_agent import upload_codeagent_file
    from app.core.errors import ApiError
    from app.core.runtime import bind_runtime
    from app.db.base import Base
    from app.db.models import CodeAgentAttachment

    original = make_test_runtime()
    settings = original.settings.model_copy(update={
        "codeagent_attachment_root": str(tmp_path / "files"), "codeagent_attachment_max_per_owner": 1,
    })
    runtime = replace(original, settings=settings)
    Base.metadata.create_all(runtime.engine)
    user = {
        "username": "alice", "role": "user", "tenant_id": "default", "permission_tags": ["public"],
    }

    def request_for(chunks):
        parts = iter(chunks)

        async def receive():
            part = next(parts, None)
            return {"type": "http.request", "body": part or b"", "more_body": part is not None}

        return Request({"type": "http", "headers": [(b"content-type", b"multipart/form-data; boundary=example")]}, receive)

    async def exercise():
        header = b'--example\r\nContent-Disposition: form-data; name="file"; filename="notes.txt"\r\n\r\n'
        end = b"\r\n--example--\r\n"
        with bind_runtime(runtime), runtime.session_factory() as db:
            with pytest.raises(ApiError) as exc:
                await upload_codeagent_file(request_for([header, *([b"x" * 1024**2] * 22), end]), user, db)
            assert exc.value.status_code == 413
            with pytest.raises(ApiError) as incomplete:
                await upload_codeagent_file(request_for([header, b"truncated request"]), user, db)
            assert incomplete.value.status_code == 422
            good = await upload_codeagent_file(request_for([header, b"real bytes", end]), user, db)
            stored = db.query(CodeAgentAttachment).one()
            assert stored.id == good["file_id"]
            assert stored.sha256 == sha256(b"real bytes").hexdigest()
    asyncio.run(exercise())


def test_attachment_migration_preserves_existing_tasks_and_model_calls(postgres_test_engine):
    import importlib.util
    from pathlib import Path

    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    path = Path(__file__).resolve().parents[1] / "alembic/versions/20261114_0015_codeagent_attachments.py"
    spec = importlib.util.spec_from_file_location("attachment_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with postgres_test_engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE codeagent_tasks (id VARCHAR(36) PRIMARY KEY)")
        connection.exec_driver_sql("CREATE TABLE codeagent_model_calls (id VARCHAR(36) PRIMARY KEY)")
        connection.exec_driver_sql("INSERT INTO codeagent_tasks (id) VALUES ('old-task')")
        connection.exec_driver_sql("INSERT INTO codeagent_model_calls (id) VALUES ('old-call')")
        migration.op = Operations(MigrationContext.configure(connection))
        migration.upgrade()
        assert connection.exec_driver_sql("SELECT attachment_request FROM codeagent_model_calls").scalar() is None
        assert "codeagent_attachment_tasks" in sa.inspect(connection).get_table_names()
        migration.downgrade()
        assert connection.exec_driver_sql("SELECT id FROM codeagent_tasks").scalar() == "old-task"
        assert connection.exec_driver_sql("SELECT id FROM codeagent_model_calls").scalar() == "old-call"
        assert "codeagent_attachment_tasks" not in sa.inspect(connection).get_table_names()

def test_zip_worker_keeps_supported_entries_and_reports_skips(tmp_path, bound_test_runtime, monkeypatch):
    from app.api.routes import code_agent
    from app.core.runtime import bind_runtime
    from app.db.base import Base
    from app.services.codeagent_attachments import store_attachment
    from app.services.task_queue import CodeAgentQueueMessage
    from app.workers.codeagent_worker import process_queue_message

    original = bound_test_runtime
    runtime = replace(original, settings=original.settings.model_copy(update={"codeagent_attachment_root": str(tmp_path)}))
    Base.metadata.create_all(runtime.engine)
    user = {"username": "alice", "role": "user", "tenant_id": "default", "permission_tags": ["public"]}
    monkeypatch.setattr(code_agent, "enqueue_codeagent_task", lambda *args, **kwargs: "1-0")
    data = BytesIO()
    with ZipFile(data, "w") as archive:
        archive.writestr("folder/note.txt", "useful text")
        archive.writestr("unknown.bin", b"\x00\x01")
    data.seek(0)
    with bind_runtime(runtime), runtime.session_factory() as db:
        file = store_attachment(db, runtime.settings, data, "archive.zip", "default", "alice")
        task = code_agent.queue_codeagent_task(code_agent.CodeAgentTaskRequest(file_id=file.id), user, db)["task"]
        assert process_queue_message(CodeAgentQueueMessage("1-0", task["task_id"], "stream"))
        db.expire_all()
        final = code_agent.get_codeagent_task(task["task_id"], user, db)["task"]
        assert final["status"] == "completed", final
        assert final["attachment_result"]["partial_result"]
        assert [(item["name"], item["status"]) for item in final["attachment_result"]["entries"]] == [
            ("folder/note.txt", "parsed"), ("unknown.bin", "skipped"),
        ]
        assert "useful text" in final["final_answer"]


def test_zip_worker_reopens_legacy_cache_for_newly_supported_sources(tmp_path, bound_test_runtime, monkeypatch):
    import json
    from app.api.routes import code_agent
    from app.core.runtime import bind_runtime
    from app.db.base import Base
    from app.services.codeagent_attachments import attachment_directory, store_attachment
    from app.services.task_queue import CodeAgentQueueMessage
    from app.workers.codeagent_worker import process_queue_message

    original = bound_test_runtime
    runtime = replace(original, settings=original.settings.model_copy(update={"codeagent_attachment_root": str(tmp_path)}))
    Base.metadata.create_all(runtime.engine)
    user = {"username": "alice", "role": "user", "tenant_id": "default", "permission_tags": ["public"]}
    monkeypatch.setattr(code_agent, "enqueue_codeagent_task", lambda *args, **kwargs: "1-0")
    sources = {"java/Ready.java": b"final class Ready {}\n", "go/ready.go": b"package health\n"}
    data = BytesIO()
    with ZipFile(data, "w") as archive:
        for name, content in sources.items():
            archive.writestr(name, content)
    data.seek(0)
    with bind_runtime(runtime), runtime.session_factory() as db:
        file = store_attachment(db, runtime.settings, data, "source.zip", "default", "alice")
        folder = attachment_directory(runtime.settings, file.id)
        legacy = folder / "1-zip"
        legacy.mkdir()
        entries = [
            {"name": name, "entry": str(index), "kind": None, "error": "unsupported_file_type",
             "sha256": sha256(content).hexdigest()}
            for index, (name, content) in enumerate(sources.items())
        ]
        (legacy / "result.json").write_text(json.dumps({"entries": entries}), encoding="utf-8")

        queued = code_agent.queue_codeagent_task(code_agent.CodeAgentTaskRequest(file_id=file.id), user, db)
        task_id = queued["task"]["task_id"]
        assert process_queue_message(CodeAgentQueueMessage("1-0", task_id, "stream"))
        db.expire_all()
        final = code_agent.get_codeagent_task(task_id, user, db)["task"]
        assert [(item["name"], item["kind"], item["status"]) for item in final["attachment_result"]["entries"]] == [
            ("java/Ready.java", "java", "parsed"), ("go/ready.go", "go", "parsed"),
        ]
        assert final["attachment_result"]["sources"] == [
            {"ref": "F1P1", "file": "java/Ready.java", "location": "第 1–1 行"},
            {"ref": "F2P1", "file": "go/ready.go", "location": "第 1–1 行"},
        ]


def test_worker_rejects_parser_output_link(tmp_path):
    from app.services.codeagent_attachment_run import AttachmentStopped, _load_parts

    outside = tmp_path / "outside.json"
    outside.write_text('{"secret": "outside the parser directory"}', encoding="utf-8")
    output = tmp_path / "output"
    output.mkdir()
    link = output / "result.json"
    try:
        link.symlink_to(outside)
    except OSError:
        from os import link as hardlink
        try:
            hardlink(outside, link)
        except OSError:
            pytest.skip("Requires permission to create test links")

    with pytest.raises(AttachmentStopped, match="attachment_integrity_failed"):
        _load_parts(link)


@pytest.mark.parametrize("kind, files, location, expected", [
    ("docx", {"word/document.xml": '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:body><w:p><w:r><w:t>Contract section</w:t></w:r></w:p></w:body></w:document>'},
        "第 1 个正文块", "Contract section"),
    ("xlsx", {
        "xl/workbook.xml": '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="Revenue" r:id="rId1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            'Target="worksheets/sheet1.xml"/></Relationships>',
        "xl/worksheets/sheet1.xml": '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<sheetData><row><c r="B2"><f>2+2</f><v>4</v></c></row></sheetData></worksheet>',
    }, "工作表 Revenue，B2", "=2+2"),
])
def test_office_parser_preserves_locations_and_formula_literals(tmp_path, kind, files, location, expected):
    from app.services.codeagent_attachment_parser import parse_file

    path = tmp_path / f"example.{kind}"
    with ZipFile(path, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    assert parse_file(path, kind, 1000)["segments"] == [{"location": location, "text": expected}]

@pytest.mark.parametrize("cleanup_locked", [False, True], ids=["clean", "locked-output"])
def test_task_deadline_terminates_running_parser(tmp_path, bound_test_runtime, monkeypatch, cleanup_locked):
    from pathlib import Path

    from app.api.routes import code_agent
    from app.core.runtime import bind_runtime
    from app.db.base import Base
    from app.services import codeagent_attachment_run as runner
    from app.services.codeagent_attachments import store_attachment
    from app.services.task_queue import CodeAgentQueueMessage
    from app.workers.codeagent_worker import process_queue_message

    worker = tmp_path / "delayed_parser.py"
    worker.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    original = bound_test_runtime
    settings = original.settings.model_copy(update={
        "codeagent_attachment_root": str(tmp_path / "files"),
        "codeagent_attachment_deadline_seconds": 1,
    })
    runtime = replace(original, settings=settings)
    Base.metadata.create_all(runtime.engine)
    user = {"username": "alice", "role": "user", "tenant_id": "default", "permission_tags": ["public"]}
    monkeypatch.setattr(code_agent, "enqueue_codeagent_task", lambda *args, **kwargs: "1-0")
    monkeypatch.setattr(runner, "PARSER", worker)
    processes = []
    popen = runner.subprocess.Popen

    def capture(*args, **kwargs):
        process = popen(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(runner.subprocess, "Popen", capture)
    if cleanup_locked:
        rmdir = runner.os.rmdir

        def remove_directory(path, *args, **kwargs):
            if Path(path).name == "output":
                raise PermissionError("The parser output directory is still in use")
            return rmdir(path, *args, **kwargs)

        monkeypatch.setattr(runner.os, "rmdir", remove_directory)
    with bind_runtime(runtime), runtime.session_factory() as db:
        file = store_attachment(db, settings, BytesIO(b"parser input"), "notes.txt", "default", "alice")
        task = code_agent.queue_codeagent_task(code_agent.CodeAgentTaskRequest(file_id=file.id), user, db)["task"]
        assert process_queue_message(CodeAgentQueueMessage("1-0", task["task_id"], "stream"))
        db.expire_all()
        final = code_agent.get_codeagent_task(task["task_id"], user, db)["task"]
        assert final["status"] == "failed"
        assert final["attachment_result"]["stop_reason"] == "task_timeout"
        assert len(processes) == 1 and processes[0].poll() is not None

def test_replacement_worker_reuses_artifact_published_before_crash(tmp_path, bound_test_runtime, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from app.api.routes import code_agent
    from app.core.runtime import bind_runtime
    from app.db.base import Base
    from app.db.models import CodeAgentTask, CodeAgentToolCall
    from app.services import codeagent_attachment_run as runner
    from app.services.codeagent_attachments import store_attachment
    from app.services.task_queue import CodeAgentQueueMessage
    from app.workers.codeagent_worker import process_queue_message

    class WorkerCrash(BaseException):
        pass

    original = bound_test_runtime
    settings = original.settings.model_copy(update={
        "codeagent_attachment_root": str(tmp_path),
        "codeagent_max_retries": 2,
        "codeagent_retry_backoff_seconds": 0,
    })
    runtime = replace(original, settings=settings)
    Base.metadata.create_all(runtime.engine)
    user = {"username": "alice", "role": "user", "tenant_id": "default", "permission_tags": ["public"]}
    monkeypatch.setattr(code_agent, "enqueue_codeagent_task", lambda *args, **kwargs: "1-0")
    execute = runner.execute_attachment_tool

    def crash_after_publication(*args):
        outcome = execute(*args)
        assert outcome.status == "success"
        raise WorkerCrash

    with bind_runtime(runtime), runtime.session_factory() as db:
        file = store_attachment(db, settings, BytesIO(b"durable text"), "notes.txt", "default", "alice")
        task = code_agent.queue_codeagent_task(code_agent.CodeAgentTaskRequest(file_id=file.id), user, db)["task"]
        message = CodeAgentQueueMessage("1-0", task["task_id"], "stream")
        monkeypatch.setattr(runner, "execute_attachment_tool", crash_after_publication)
        with pytest.raises(WorkerCrash):
            process_queue_message(message)
        row = db.get(CodeAgentTask, task["task_id"])
        row.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()
        assert process_queue_message(message)
        monkeypatch.setattr(runner, "execute_attachment_tool", execute)

        def no_repeat(*args):
            pytest.fail("Replacement Worker repeated an already-published parse")

        monkeypatch.setattr(runner, "_run_parser", no_repeat)
        assert process_queue_message(message)
        db.expire_all()
        final = code_agent.get_codeagent_task(task["task_id"], user, db)["task"]
        assert final["status"] == "completed"
        assert "durable text" in final["final_answer"]
        assert db.query(CodeAgentToolCall).filter_by(task_id=task["task_id"]).one().status == "succeeded"
