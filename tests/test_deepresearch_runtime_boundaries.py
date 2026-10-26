from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.core.runtime import bind_runtime
from app.db.models import CodeAgentAuditOutbox, CodeAgentTask, CodeAgentTaskCheckpoint, CodeAgentToolCall
from app.mcp.codeagent_server import call_tool_for_mcp
from app.services import codeagent_retrieval, deepresearch_retrieval, model_governance
from app.services.codeagent_mcp_client import _CodeAgentMCPClient
from app.services.codeagent_mcp_tools import CODEAGENT_MCP_DEADLINE_KEY, execute_mcp_tool
from app.services.codeagent_retrieval import RetrievalBatch
from app.services.codeagent_tool_gateway import ToolCallRequest, ToolPolicyGateway
from app.services.model_governance import current_model_context, model_call_context
from app.services.rag_knowledge_client import RAGKnowledgeClient, RAGKnowledgeError, RAGNodeSettings

from test_codeagent_durable_execution import ScriptedModel, durable_task
from test_codeagent_retry_replay import retry_runtime


pytestmark = pytest.mark.usefixtures("bound_test_runtime")


def research_request(request, **arguments):
    from app.services.codeagent_agent_runtime import AgentRuntime

    return ToolCallRequest(
        tool_call_id="research-call-1", context=AgentRuntime._tool_context(request),
        tool_name="deepresearch_retrieval",
        arguments={"user_query": "deployment guidance", "retrieval_scopes": ["docs"], **arguments},
    )


@asynccontextmanager
async def server_session(runtime):
    class Session:
        async def call_tool(self, name, payload):
            # 模拟 stdio 边界：服务端不能继承客户端 ContextVar，只能接收线上的元数据。
            def receive():
                token = model_governance._context.set(model_governance.ModelCallContext())
                try:
                    with bind_runtime(runtime):
                        body = call_tool_for_mcp(name, payload)
                    return SimpleNamespace(isError=False, content=[SimpleNamespace(text=json.dumps(body))])
                finally:
                    model_governance._context.reset(token)
            return await asyncio.to_thread(receive)
    yield Session()


def test_verified_identity_reaches_research_and_rag_without_duplicate_records(
    durable_task, bound_test_runtime, monkeypatch, caplog,
):
    db, task, request = durable_task
    observed = []

    class Transport:
        def post_json(self, url, payload, timeout_seconds):
            observed.append((dict(payload), current_model_context()))
            raise RAGKnowledgeError("offline test")

    rag = RAGKnowledgeClient(RAGNodeSettings(
        enabled=True, base_url="https://rag.invalid", tenant_id="global-tenant",
        permission_tags=("global-admin",), fail_open=False,
    ), Transport())
    monkeypatch.setattr(codeagent_retrieval, "get_rag_knowledge_client", lambda: rag)
    caplog.set_level(logging.INFO, logger="app.services.deepresearch_retrieval")
    client = _CodeAgentMCPClient(session_context_factory=lambda: server_session(bound_test_runtime))
    gateway = ToolPolicyGateway(db=db, mcp_call=client.call_tool)
    call = research_request(request)
    before = (task.status, task.state_version, task.execution_claim_id, task.retry_count)
    try:
        first = gateway.execute(call)
        audit_count = db.query(CodeAgentAuditOutbox).count()
        replay = gateway.execute(call)
    finally:
        client.close()

    assert first.status == replay.status == "succeeded"
    assert first.result == replay.result
    assert first.result["retrieval_quality"]["status"] == "insufficient"
    assert first.result["workflow_status"] == "context_retrieved"
    assert first.result["rag_status"] == "unavailable"
    assert len(observed) == 1  # 后续轮次抑制已不可用的 RAG，重放不再检索。
    payload, context = observed[0]
    assert payload["tenant_id"] == "tenant-a"
    assert payload["permission_tags"] == ["public"]
    assert context.task_id == task.id
    assert context.execution_claim_id == "claim-a"
    assert getattr(context, "tool_call_id", None) == call.tool_call_id
    assert getattr(context, "tenant_id", None) == "tenant-a"
    logs = [record for record in caplog.records if record.name == "app.services.deepresearch_retrieval"]
    assert any(record.metadata["tool_call_id"] == call.tool_call_id for record in logs)
    db.refresh(task)
    assert (task.status, task.state_version, task.execution_claim_id, task.retry_count) == before
    assert db.query(CodeAgentToolCall).count() == 1
    assert db.query(CodeAgentAuditOutbox).count() == audit_count
    assert db.query(CodeAgentToolCall).one().normalized_arguments == call.arguments
    assert "__codeagent" not in json.dumps(first.result)
    assert current_model_context().task_id is None


@pytest.mark.parametrize("field", ["task_id", "tenant_id", "tool_call_id", "execution_claim_id",
                                   "permission_tags", "__codeagent_model_budget_context",
                                   CODEAGENT_MCP_DEADLINE_KEY])
def test_model_arguments_cannot_override_execution_identity(durable_task, field):
    db, _, request = durable_task
    def forbidden(*args):
        pytest.fail("invalid model arguments reached MCP")
    observation = ToolPolicyGateway(db=db, mcp_call=forbidden).execute(
        research_request(request, **{field: "forged"}))
    assert observation.status == "invalid_arguments"
    assert db.query(CodeAgentToolCall).count() == 0


def test_third_round_deadline_is_execution_failure_and_failed_call_is_replayed(durable_task, monkeypatch):
    db, task, request = durable_task
    now = [100.0]
    queries = []
    monkeypatch.setattr(time, "monotonic", lambda: now[0])

    def retrieve(query, scopes, **kwargs):
        queries.append(query)
        if len(queries) == 3:
            now[0] = 106.0
        return RetrievalBatch(hits=[])

    monkeypatch.setattr(deepresearch_retrieval, "retrieve_context_batch_for_scopes", retrieve)
    gateway = ToolPolicyGateway(db=db, mcp_call=execute_mcp_tool)
    call = research_request(request)
    with model_call_context(task_id=task.id, deadline_seconds=5):
        result = gateway.execute(call)
    replay = gateway.execute(call)
    assert len(queries) == 3
    assert result.status == replay.status == "failed"
    assert result.result["error_code"] == "mcp_call_timeout"
    assert "retrieval_quality" not in result.result
    assert "workflow_status" not in result.result
    assert replay.result == result.result
    assert db.query(CodeAgentToolCall).one().status == "failed"
    assert db.get(CodeAgentTask, task.id).status == "running"


def test_expired_research_does_not_begin_retrieval(monkeypatch):
    calls = []
    monkeypatch.setattr(deepresearch_retrieval, "retrieve_context_batch_for_scopes",
                        lambda *a, **kw: calls.append(a) or RetrievalBatch(hits=[]))
    with model_call_context(deadline_seconds=0):
        result = execute_mcp_tool("deepresearch_retrieval", {"user_query": "guidance"})
    assert result.status == "failed"
    assert result.result["error_code"] == "mcp_call_timeout"
    assert calls == []


def test_retrieval_value_error_is_not_a_model_argument_error(monkeypatch):
    def broken_index(*args, **kwargs):
        raise ValueError("invalid internal index score")
    monkeypatch.setattr(deepresearch_retrieval, "retrieve_context_batch_for_scopes", broken_index)
    result = execute_mcp_tool("deepresearch_retrieval", {"user_query": "guidance"})
    assert result.status == "failed"
    assert result.result["error_code"] == "deepresearch_execution_failed"
    assert "retrieval_quality" not in result.result


def test_unknown_scope_remains_invalid_arguments():
    result = execute_mcp_tool("deepresearch_retrieval", {
        "user_query": "guidance", "retrieval_scopes": ["private-unknown"],
    })
    assert result.status == "failed"
    assert result.result["error_code"] == "MCP_INVALID_ARGUMENTS"


def test_rag_http_timeout_uses_remaining_deadline_and_late_outage_is_not_quality(monkeypatch):
    now = [100.0]
    timeouts = []
    monkeypatch.setattr(time, "monotonic", lambda: now[0])

    class SlowTransport:
        def post_json(self, url, payload, timeout_seconds):
            timeouts.append(timeout_seconds)
            now[0] = 103.0
            raise RAGKnowledgeError("socket timeout")

    rag = RAGKnowledgeClient(RAGNodeSettings(enabled=True, base_url="https://rag.invalid"), SlowTransport())
    with model_call_context(deadline_seconds=2), pytest.raises(TimeoutError):
        rag.query("guidance")
    assert timeouts == [2.0]


def test_mcp_effective_deadline_reaches_research_even_without_parent_context(bound_test_runtime, monkeypatch):
    deadlines = []
    def retrieve(*args, **kwargs):
        deadlines.append(current_model_context().deadline)
        return RetrievalBatch(hits=[])
    monkeypatch.setattr(deepresearch_retrieval, "retrieve_context_batch_for_scopes", retrieve)
    client = _CodeAgentMCPClient(call_timeout_seconds=0.5,
                               session_context_factory=lambda: server_session(bound_test_runtime))
    started = time.monotonic()
    try:
        result = client.call_tool("deepresearch_retrieval", {"user_query": "guidance"})
    finally:
        client.close()
    assert result.status == "success"
    assert len(deadlines) == 3
    assert all(deadline is not None and started < deadline <= started + 0.55 for deadline in deadlines)
    assert CODEAGENT_MCP_DEADLINE_KEY not in result.payload


def research_decision():
    from app.services.model_gateway import AgentDecision, ModelAgentResponse, ModelToolCall
    return ModelAgentResponse(AgentDecision(
        "call_tool", ("NEED_SOURCE",), (), "Read deployment guidance",
        ModelToolCall("research-model-call", "deepresearch_retrieval",
                      {"user_query": "deployment guidance", "retrieval_scopes": ["docs"]}), None,
    ), "test-model", {})


def research_finish():
    from app.services.model_gateway import AgentDecision, ModelAgentResponse
    return ModelAgentResponse(AgentDecision(
        "finish", ("SOURCE_VERIFIED",), ("tool:research-model-call",), "Sources reviewed", None,
        "Deployment guidance reviewed. Evidence remains limited; no definitive conclusion.",
    ), "test-model", {})


def test_runtime_cancel_during_research_keeps_fact_but_never_completes_task(durable_task, monkeypatch):
    from app.services.codeagent_agent_runtime import AgentRuntime
    from app.services.persistence import request_codeagent_task_cancel
    db, task, request = durable_task
    rounds = []

    def retrieve(*args, **kwargs):
        rounds.append(1)
        if len(rounds) == 1:
            request_codeagent_task_cancel(db, task)
        return RetrievalBatch(hits=[])

    monkeypatch.setattr(deepresearch_retrieval, "retrieve_context_batch_for_scopes", retrieve)
    events = list(AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=execute_mcp_tool),
                              model=ScriptedModel([research_decision()])).run(request))
    assert events[-1].event == "cancelled"
    assert not any(event.event == "completed" for event in events)
    db.refresh(task)
    assert task.status == "cancelled"
    assert db.query(CodeAgentToolCall).one().status == "succeeded"
    # 取消在 Runtime 安全点处理；同步子图本身没有数据库轮询取消能力。
    assert len(rounds) == 3


def test_interrupted_third_round_restarts_whole_research_with_same_ledger(durable_task, monkeypatch):
    from app.services.codeagent_agent_runtime import AgentRuntime
    from app.services.persistence import update_codeagent_task_retry_scheduled, update_codeagent_task_running
    db, task, request = durable_task
    queries = []

    def retrieve(query, scopes, **kwargs):
        queries.append(query)
        if len(queries) == 3:
            raise SystemExit("worker died before persisting research result")
        return RetrievalBatch(hits=[])

    monkeypatch.setattr(deepresearch_retrieval, "retrieve_context_batch_for_scopes", retrieve)
    with pytest.raises(SystemExit):
        AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=execute_mcp_tool),
                     model=ScriptedModel([research_decision()])).execute(request)
    db.rollback()
    ledger = db.query(CodeAgentToolCall).one()
    ledger_id = ledger.id
    assert ledger.status == "executing"
    assert db.query(CodeAgentTaskCheckpoint).order_by(CodeAgentTaskCheckpoint.checkpoint_version.desc()).first().state["phase"] == "tool_executing"
    update_codeagent_task_retry_scheduled(db, task, "worker lost", 0, required_claim_id="claim-a")
    update_codeagent_task_running(db, task, claim_id="claim-b")
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=execute_mcp_tool),
                         model=ScriptedModel([research_finish()])).execute(replace(request, execution_claim_id="claim-b"))
    assert result.stop_reason == "completed"
    assert len(queries) == 6
    assert queries[0] == queries[3] == "deployment guidance"
    ledger = db.query(CodeAgentToolCall).one()
    assert ledger.id == ledger_id
    assert ledger.status == "succeeded"
    assert ledger.task_execution_claim_id == "claim-b"
    assert ledger.result_summary["research_rounds"] == 3
    assert task.retry_count == 1
    assert db.query(CodeAgentAuditOutbox).filter_by(event_type="tool_execution.completed").count() == 1


def test_replaced_worker_late_research_cannot_overwrite_new_result(durable_task, monkeypatch):
    from app.services.persistence import update_codeagent_task_retry_scheduled, update_codeagent_task_running
    db, task, request = durable_task
    call = research_request(request)
    taken_over = False
    newer = []

    def retrieve(query, scopes, **kwargs):
        nonlocal taken_over
        if not taken_over:
            taken_over = True
            update_codeagent_task_retry_scheduled(db, task, "lease lost", 0, required_claim_id="claim-a")
            update_codeagent_task_running(db, task, claim_id="claim-b")
            newer.append(ToolPolicyGateway(db=db, mcp_call=execute_mcp_tool).execute(
                replace(call, context=replace(call.context, execution_claim_id="claim-b"))))
            return RetrievalBatch(hits=[{"citation": "old:1", "content": "deployment guidance", "score": 3}])
        return RetrievalBatch(hits=[])

    monkeypatch.setattr(deepresearch_retrieval, "retrieve_context_batch_for_scopes", retrieve)
    old = ToolPolicyGateway(db=db, mcp_call=execute_mcp_tool).execute(call)
    assert old.error_code == "EXECUTION_CLAIM_LOST"
    assert newer[0].status == "succeeded"
    ledger = db.query(CodeAgentToolCall).one()
    assert ledger.result_summary == newer[0].result
    assert ledger.result_summary["retrieved_context"] == []
    assert ledger.task_execution_claim_id == "claim-b"
    assert db.query(CodeAgentAuditOutbox).filter_by(event_type="tool_execution.completed").count() == 1


def test_research_protocol_handler_keeps_event_loop_responsive(monkeypatch):
    from app.mcp.codeagent_server import create_mcp_server
    from mcp.types import CallToolRequest, CallToolRequestParams
    release = threading.Event()

    def retrieve(*args, **kwargs):
        if not release.wait(0.5):
            raise TimeoutError("protocol event loop was blocked")
        return RetrievalBatch(hits=[])

    monkeypatch.setattr(deepresearch_retrieval, "retrieve_context_batch_for_scopes", retrieve)
    server = create_mcp_server()

    async def run():
        async def release_from_loop():
            await asyncio.sleep(0.02)
            release.set()
        signal = asyncio.create_task(release_from_loop())
        try:
            result = await server.request_handlers[CallToolRequest](CallToolRequest(
                params=CallToolRequestParams(name="deepresearch_retrieval", arguments={"user_query": "guidance"})))
            assert json.loads(result.root.content[0].text)["status"] == "success"
        finally:
            release.set()
            await signal
    asyncio.run(run())


def test_mcp_startup_respects_shorter_call_deadline():
    @asynccontextmanager
    async def slow_start():
        await asyncio.sleep(0.5)
        yield SimpleNamespace()

    client = _CodeAgentMCPClient(call_timeout_seconds=0.04, startup_timeout_seconds=1,
                               session_context_factory=slow_start)
    started = time.monotonic()
    try:
        result = client.call_tool("deepresearch_retrieval", {"user_query": "guidance"})
    finally:
        client.close()
    assert result.result["data"]["error_code"] == "mcp_call_timeout"
    assert time.monotonic() - started < 0.3


@pytest.mark.parametrize("call_timeout,startup_timeout,error_code", [
    (0.04, 1, "mcp_call_timeout"),
    (1, 0.04, "mcp_startup_failed"),
])
def test_mcp_startup_timeout_uses_limiting_budget(monkeypatch, call_timeout, startup_timeout, error_code):
    from app.services import codeagent_mcp_client

    @asynccontextmanager
    async def slow_start():
        await asyncio.sleep(0.5)
        yield SimpleNamespace()

    # 等待已报告超时，但时钟读数尚未跨过边界时，错误码仍须对应限制等待的预算。
    monkeypatch.setattr(codeagent_mcp_client, "time", SimpleNamespace(
        monotonic=lambda: 100.0, perf_counter=time.perf_counter))
    client = _CodeAgentMCPClient(call_timeout_seconds=call_timeout, startup_timeout_seconds=startup_timeout,
                               session_context_factory=slow_start)
    try:
        result = client.call_tool("deepresearch_retrieval", {"user_query": "guidance"})
    finally:
        client.close()
    assert result.result["data"]["error_code"] == error_code


@pytest.mark.parametrize("metadata", [
    {"tenant_id": "tenant-a"},
    {"tenant_id": "tenant-a", "tool_call_id": "c", "permission_tags": "admin"},
    {"tenant_id": "tenant-a", "tool_call_id": "", "permission_tags": []},
])
def test_incomplete_internal_identity_fails_closed(metadata):
    from app.services.model_governance import MODEL_CONTEXT_TRANSPORT_KEY
    result = call_tool_for_mcp("deepresearch_retrieval", {
        "user_query": "guidance", MODEL_CONTEXT_TRANSPORT_KEY: {
            "task_id": "task", "task_token_budget": 1000, "task_cost_budget": 1, **metadata,
        },
    })
    assert result["status"] == "failed"
    assert result["result"]["error_code"] == "MCP_INVALID_ARGUMENTS"
    assert current_model_context().task_id is None


def test_worker_retry_restores_research_observation_without_another_retrieval(retry_runtime, monkeypatch):
    from app.services.codeagent_agent_runtime import AgentRuntime
    from app.services.model_errors import ModelGatewayError
    from app.services.task_queue import CodeAgentQueueMessage
    from app.workers import codeagent_worker as worker
    factory, task_id = retry_runtime
    rounds = []
    monkeypatch.setattr(deepresearch_retrieval, "retrieve_context_batch_for_scopes",
                        lambda *a, **kw: rounds.append(1) or RetrievalBatch(hits=[]))

    class ResearchThenUnavailable:
        calls = 0

        def chat_with_tools(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return research_decision()
            raise ModelGatewayError("transient model unavailable", code="model_unavailable",
                                    retryable=True, retry_budget_consumed=False)

    models = [ResearchThenUnavailable(), ScriptedModel([research_finish()])]

    def make_runtime(*, gateway):
        gateway.mcp_call = execute_mcp_tool
        return AgentRuntime(gateway=gateway, model=models.pop(0))

    monkeypatch.setattr(worker, "AgentRuntime", make_runtime)
    monkeypatch.setattr(worker, "schedule_codeagent_task_retry", lambda *a, **kw: None)
    assert worker.process_queue_message(CodeAgentQueueMessage("first", task_id, "test"))
    with factory() as db:
        task = db.get(CodeAgentTask, task_id)
        assert task.status == "queued" and task.retry_count == 1
        first_claim = db.query(CodeAgentToolCall).one().task_execution_claim_id
    assert worker.process_queue_message(CodeAgentQueueMessage("retry", task_id, "retry"))
    with factory() as db:
        task = db.get(CodeAgentTask, task_id)
        assert task.status == "completed" and task.retry_count == 1
        assert task.execution_claim_id != first_claim
        assert db.query(CodeAgentToolCall).count() == 1
        latest = db.query(CodeAgentTaskCheckpoint).order_by(CodeAgentTaskCheckpoint.checkpoint_version.desc()).first()
        assert latest.state["phase"] == "terminal"
        assert len(latest.state["dynamic_observations"]) == 1
    assert rounds == [1, 1, 1]
    assert models == []


def test_budget_reservation_is_not_repeated_on_research_replay(durable_task, bound_test_runtime, monkeypatch, tmp_path):
    from app.db.models import CodeAgentBudgetRecord
    db, _, request = durable_task
    monkeypatch.setattr(bound_test_runtime.settings, "codeagent_budgets_enabled", True)
    policy_path = tmp_path / "research-budget.json"
    policy_path.write_text(json.dumps({
        "version": "20260811-01", "buckets": [{
            "name": "research-calls", "window": "task", "limit": 2, "unit": "count",
            "on_exceed": "deny", "contributors": [{"tools": ["deepresearch_retrieval"]}],
        }],
    }), encoding="utf-8")
    monkeypatch.setattr(bound_test_runtime.settings, "budget_policy_path", str(policy_path))
    monkeypatch.setattr(deepresearch_retrieval, "retrieve_context_batch_for_scopes",
                        lambda *a, **kw: RetrievalBatch(hits=[]))
    gateway = ToolPolicyGateway(db=db, mcp_call=execute_mcp_tool)
    call = research_request(request)
    first = gateway.execute(call)
    reservations = [(row.id, row.amount) for row in db.query(CodeAgentBudgetRecord).all()]
    assert reservations
    replay = gateway.execute(call)
    assert first.status == replay.status == "succeeded"
    assert [(row.id, row.amount) for row in db.query(CodeAgentBudgetRecord).all()] == reservations


def test_mcp_timeout_drops_late_third_round_result(bound_test_runtime, monkeypatch):
    started_third, release, finished = threading.Event(), threading.Event(), threading.Event()
    rounds = []

    def retrieve(*args, **kwargs):
        rounds.append(1)
        if len(rounds) == 3:
            started_third.set()
            assert release.wait(2)
            finished.set()
        return RetrievalBatch(hits=[])

    monkeypatch.setattr(deepresearch_retrieval, "retrieve_context_batch_for_scopes", retrieve)
    client = _CodeAgentMCPClient(call_timeout_seconds=0.2,
                               session_context_factory=lambda: server_session(bound_test_runtime))
    try:
        result = client.call_tool("deepresearch_retrieval", {"user_query": "guidance"})
        assert started_third.is_set()
        assert result.status == "failed"
        assert result.result["data"]["error_code"] == "mcp_call_timeout"
        release.set()
        assert finished.wait(1)
        healthy = client.call_tool("error_code_query", {"error_code": "422"})
        assert healthy.status == "success"
        assert "retrieval_quality" not in result.result
    finally:
        release.set()
        client.close()


def test_stdio_entrypoint_emits_research_identity_to_stderr_only(bound_test_runtime, monkeypatch, capsys):
    from app.mcp import codeagent_server
    monkeypatch.setattr(codeagent_server, "load_settings", lambda: bound_test_runtime.settings)
    monkeypatch.setattr(codeagent_server, "create_runtime_resources", lambda settings: bound_test_runtime)
    monkeypatch.setattr(deepresearch_retrieval, "retrieve_context_batch_for_scopes",
                        lambda *a, **kw: RetrievalBatch(hits=[]))

    async def one_invocation():
        with model_call_context(task_id="trace-task", tenant_id="tenant-a", tool_call_id="trace-tool",
                                permission_tags=("public",), execution_claim_id="trace-claim"):
            execute_mcp_tool("deepresearch_retrieval", {"user_query": "unlogged query text"})

    monkeypatch.setattr(codeagent_server, "run_stdio_server", one_invocation)
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    try:
        codeagent_server.main([])
        captured = capsys.readouterr()
        rows = [json.loads(line) for line in captured.err.splitlines() if line.startswith("{")]
        trace = next(row for row in rows if row.get("event") == "deepresearch_started")
        assert trace["task_id"] == "trace-task"
        assert trace["metadata"] == {"tenant_id": "tenant-a", "tool_call_id": "trace-tool",
                                      "execution_claim_id": "trace-claim"}
        assert captured.out == ""
        assert "unlogged query text" not in captured.err
    finally:
        root.handlers[:] = handlers
        root.setLevel(level)


def test_real_stdio_research_preserves_public_contract(
    monkeypatch, unshadowed_runtime_environment, poison_dotenv_directory,
):
    from app.services import codeagent_mcp_client
    monkeypatch.setattr(codeagent_mcp_client, "PROJECT_ROOT", poison_dotenv_directory)
    monkeypatch.setattr(codeagent_mcp_client, "mcp_server_environment",
                        lambda: dict(unshadowed_runtime_environment))
    client = _CodeAgentMCPClient(call_timeout_seconds=15)
    try:
        with model_call_context(task_id="stdio-research", tenant_id="tenant-a", tool_call_id="stdio-call",
                                permission_tags=("public",), execution_claim_id="stdio-claim"):
            result = client.call_tool("deepresearch_retrieval", {
                "user_query": "AgentRuntime implementation", "retrieval_scopes": ["code"],
            })
    finally:
        client.close()
    assert result.status == "success"
    assert result.result["workflow_status"] == "context_retrieved"
    assert result.result["rag_status"] == "not_applicable"
    assert result.result["retrieval_quality"]["status"] in {"sufficient", "insufficient"}
    assert result.payload == {"user_query": "AgentRuntime implementation", "retrieval_scopes": ["code"]}
    assert "__codeagent" not in json.dumps(result.result)
