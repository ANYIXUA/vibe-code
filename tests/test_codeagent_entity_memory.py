from dataclasses import replace
from datetime import datetime, timezone, timedelta

import pytest

from app.db.base import Base
from app.db.models import ChatSession, CodeAgentTask, UserAccount, CodeAgentUserEntityMemory
from app.services.codeagent_agent_runtime import AgentRunRequest
from app.services.codeagent_entity_memory import EntityMemoryService
from app.services.model_gateway import ModelGatewayError


@pytest.fixture
def memory_db(bound_test_runtime):
    Base.metadata.create_all(bound_test_runtime.engine)
    with bound_test_runtime.session_factory() as db:
        db.add_all([UserAccount(username="alice", password_hash="unused", tenant_id="tenant-a",
                                permission_tags=["public", "private"]),
                    UserAccount(username="bob", password_hash="unused", tenant_id="tenant-a",
                                permission_tags=["public"])])
        db.commit()

        def task(query, *, owner="alice", tenant="tenant-a", tags=("public",), session_id=None,
                 created_at=None):
            if session_id is None:
                session = ChatSession(owner_username=owner, tenant_id=tenant)
                db.add(session)
                db.flush()
                session_id = session.id
            row = CodeAgentTask(session_id=session_id, requested_by=owner, tenant_id=tenant,
                permission_tags=list(tags), topic=query, agent_name="general", status="running",
                created_at=created_at or datetime.now(timezone.utc))
            db.add(row)
            db.commit()
            request = AgentRunRequest(row.id, session_id, tenant, tuple(tags), query,
                                      owner, "user", "general")
            return row, request

        yield db, task


class ExtractingModel:
    def __init__(self, entities):
        self.entities = entities
        self.requests = []

    def chat_json(self, **kwargs):
        self.requests.append(kwargs)
        if isinstance(self.entities, Exception):
            raise self.entities
        return {"entities": self.entities}


def test_names_are_saved_and_recalled_across_sessions_without_inventing_business_facts(memory_db):
    db, task = memory_db
    source, request = task("客户：星辰科技，项目：ClearSky")
    service = EntityMemoryService(db)
    recalled, mentions = service.prepare(request, ExtractingModel([
        {"entity_type": "customer", "name": "星辰科技"},
        {"entity_type": "project", "name": "ClearSky"}]).chat_json)
    assert recalled == []
    service.record(source, mentions)
    db.commit()
    _, followup = task("上次提到的客户和项目叫什么？")
    recalled, _ = service.prepare(followup, None)
    assert {(m["entity_type"], m["name"]) for m in recalled} == {
        ("customer", "星辰科技"), ("project", "ClearSky")}
    assert all(m["source_task_id"] == source.id for m in recalled)
    assert not any("status" in m for m in recalled)
    assert service.prepare(replace(followup, query="Redis 是什么？"), None)[0] == []


def test_recall_is_scoped_to_tenant_user_and_current_permissions_before_limit(memory_db):
    db, task = memory_db
    service = EntityMemoryService(db)
    source, request = task("客户：星辰科技")
    service.record(source, service.prepare(request, ExtractingModel([
        {"entity_type": "customer", "name": "星辰科技"}]).chat_json)[1])
    private_source, private_request = task("客户：保密客户", tags=("private",))
    service.record(private_source, service.prepare(private_request, ExtractingModel([
        {"entity_type": "customer", "name": "保密客户"}]).chat_json)[1])
    db.commit()
    _, followup = task("之前提过哪些客户？", tags=("public", "private"))
    assert len(service.prepare(followup, None)[0]) == 2
    assert service.prepare(replace(followup, requested_by="bob"), None)[0] == []
    assert service.prepare(replace(followup, tenant_id="tenant-b"), None)[0] == []
    user = db.query(UserAccount).filter_by(username="alice").one()
    user.permission_tags = ["public"]
    db.commit()
    assert [m["name"] for m in service.prepare(followup, None)[0]] == ["星辰科技"]
    source.is_deleted = True
    db.commit()
    assert service.prepare(followup, None)[0] == []


def test_repeated_mentions_update_source_without_creating_duplicates_or_refreshing_on_retry(memory_db):
    db, task = memory_db
    service = EntityMemoryService(db)
    earlier = datetime(2026, 11, 1, tzinfo=timezone.utc)
    source, request = task("项目：ClearSky", created_at=earlier)
    mentions = service.prepare(request, ExtractingModel([
        {"entity_type": "project", "name": "ClearSky"}]).chat_json)[1]
    service.record(source, mentions)
    service.record(source, mentions)
    db.commit()
    newer, next_request = task("项目：ClearSky", created_at=earlier + timedelta(days=1))
    service.record(newer, service.prepare(next_request, ExtractingModel([
        {"entity_type": "project", "name": "ClearSky"}]).chat_json)[1])
    db.commit()
    service.record(source, mentions)
    db.commit()
    row = db.query(CodeAgentUserEntityMemory).one()
    assert row.source_task_id == newer.id
    assert row.entity_name == "ClearSky"
    assert row.last_seen_at.date().isoformat() == "2026-11-02"


def test_model_names_must_be_literal_mentions_and_generic_references_are_not_entities(memory_db):
    db, task = memory_db
    _, request = task("看看星辰科技的清风项目，还有那个客户；订单 A123 是否已付款？")
    model = ExtractingModel([
        {"entity_type": "customer", "name": "星辰科技"},
        {"entity_type": "project", "name": "清风"},
        {"entity_type": "customer", "name": "那个客户"},
        {"entity_type": "customer", "name": "不存在的公司"},
    ])
    _, mentions = EntityMemoryService(db).prepare(request, model.chat_json)
    assert [(m.entity_type, m.name) for m in mentions] == [("customer", "星辰科技"), ("project", "清风")]
    assert model.requests[0]["max_output_tokens"] == 512
    assert model.requests[0]["messages"][-1]["content"] == request.query


@pytest.mark.parametrize("query, kind, name", [
    ("客户：星辰科技的订单 A123 是否已付款？", "customer", "星辰科技"),
    ("项目：ClearSky 进展怎么样？", "project", "ClearSky"),
])
def test_colon_in_a_normal_question_does_not_turn_the_whole_sentence_into_an_entity(memory_db, query, kind, name):
    db, task = memory_db
    _, request = task(query)
    model = ExtractingModel([{"entity_type": kind, "name": name}])
    _, mentions = EntityMemoryService(db).prepare(request, model.chat_json)
    assert [m.name for m in mentions] == [name]
    assert len(model.requests) == 1


def test_ordinary_extraction_errors_skip_new_memory_but_task_budget_errors_propagate(memory_db):
    db, task = memory_db
    _, request = task("看看星辰科技")
    service = EntityMemoryService(db)
    assert service.prepare(request, ExtractingModel(ModelGatewayError("timeout", code="model_deadline_exceeded")).chat_json) == ([], [])
    with pytest.raises(ModelGatewayError) as error:
        service.prepare(request, ExtractingModel(ModelGatewayError("quota", code="model_task_token_budget_exceeded")).chat_json)
    assert error.value.code == "model_task_token_budget_exceeded"


def test_identity_question_skips_the_auxiliary_model_call(memory_db):
    db, task = memory_db
    _, request = task("你是谁？")
    model = ExtractingModel([])
    assert EntityMemoryService(db).prepare(request, model.chat_json) == ([], [])
    assert model.requests == []


def test_ambiguous_reference_returns_candidates_requiring_confirmation(memory_db):
    db, task = memory_db
    service = EntityMemoryService(db)
    for name in ["星辰科技", "远山实业"]:
        source, request = task(f"客户：{name}")
        service.record(source, service.prepare(request, ExtractingModel([
            {"entity_type": "customer", "name": name}]).chat_json)[1])
        db.commit()
    _, followup = task("查一下那个客户的项目")
    recalled, _ = service.prepare(followup, None)
    assert {m["name"] for m in recalled} == {"星辰科技", "远山实业"}
    assert all(m["requires_confirmation"] for m in recalled)


def test_runtime_records_names_and_new_session_receives_historical_names(memory_db):
    from app.services.codeagent_agent_runtime import AgentRuntime
    from app.services.codeagent_tool_gateway import ToolPolicyGateway
    from test_codeagent_dynamic_loop import finish

    db, task = memory_db

    class Model(ExtractingModel):
        def __init__(self, entities):
            super().__init__(entities)
            self.messages = []

        def chat_with_tools(self, **kwargs):
            self.messages.append(kwargs["messages"])
            return finish(reason_codes=("CLARIFICATION_NEEDED",), evidence_refs=(),
                          answer="请确认要查询的客户名称。")

    source, request = task("帮我看看星辰科技的清风项目")
    first = Model([{"entity_type": "customer", "name": "星辰科技"},
                   {"entity_type": "project", "name": "清风"}])
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db), model=first).execute(request)
    assert result.stop_reason == "completed"
    assert db.query(CodeAgentUserEntityMemory).count() == 2
    assert not any("untrusted_entity_memories" in m["content"] for m in first.messages[0])
    _, followup = task("上次聊过的客户叫什么？")
    second = Model([])
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db), model=second).execute(followup)
    assert result.stop_reason == "completed"
    assert "星辰科技" in str(second.messages[0])
    assert "requires_confirmation" in str(second.messages[0])
    assert source.topic == "帮我看看星辰科技的清风项目"


def test_context_builder_quotes_memory_without_displacing_recent_tool_evidence():
    from app.services.codeagent_context_builder import ContextBuilder, estimate_message_tokens
    from test_codeagent_context_builder import exchange, state
    original = state(*exchange("latest"))
    original["entity_memories"] = [{"name": "星辰科技", "entity_type": "customer",
                                    "source_task_id": "source-task", "requires_confirmation": True}]
    context = ContextBuilder(budget_tokens=3000).build_context(original)
    assert any("untrusted_entity_memories" in m["content"] and m["role"] == "user" for m in context)
    assert context[-1]["tool_call_id"] == "latest"
    budget = estimate_message_tokens(original["messages"])
    small = ContextBuilder(budget_tokens=budget).build_context(original)
    assert small[-1]["tool_call_id"] == "latest"
    assert not any("untrusted_entity_memories" in m["content"] for m in small)


@pytest.mark.parametrize("legacy_checkpoint", [False, True])
def test_resume_reuses_saved_memory_and_old_checkpoints_do_not_load_new_candidates(memory_db, legacy_checkpoint):
    from copy import deepcopy
    from app.db.models import CodeAgentTaskCheckpoint
    from app.services.codeagent_agent_runtime import AgentRuntime
    from app.services.codeagent_tool_gateway import ToolPolicyGateway
    from test_codeagent_durable_execution import interrupt_at, SourceProvider
    from test_codeagent_dynamic_loop import tool_call, finish

    db, task = memory_db
    service = EntityMemoryService(db)
    source, request = task("客户：星辰科技")
    service.record(source, service.prepare(request, ExtractingModel([
        {"entity_type": "customer", "name": "星辰科技"}]).chat_json)[1])
    db.commit()
    target, followup = task("上次聊过的客户叫什么？")
    model = ExtractingModel([])
    model.chat_with_tools = lambda **kwargs: tool_call("read", "search_code", {"query": "customer"})
    interrupt_at(AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=SourceProvider()), model=model),
                 followup, "model_decision")
    assert len(model.requests) == 1
    checkpoint = db.query(CodeAgentTaskCheckpoint).filter_by(task_id=target.id).order_by(
        CodeAgentTaskCheckpoint.checkpoint_version.desc()).first()
    assert checkpoint.state["entity_memories"][0]["name"] == "星辰科技"
    if legacy_checkpoint:
        saved = deepcopy(checkpoint.state)
        del saved["entity_memories"]
        del saved["entity_memory_initialized"]
        checkpoint.state = saved
        db.commit()
    newer, new_request = task("客户：远山实业")
    service.record(newer, service.prepare(new_request, ExtractingModel([
        {"entity_type": "customer", "name": "远山实业"}]).chat_json)[1])
    db.commit()
    sent = []
    resumed = ExtractingModel(AssertionError("Resume must not extract again"))

    def respond(**kwargs):
        sent.append(kwargs["messages"])
        return finish(evidence_refs=("tool:read",), answer="请确认要查询的客户名称。")

    resumed.chat_with_tools = respond
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=SourceProvider()), model=resumed).execute(followup)
    assert result.stop_reason == "completed"
    assert resumed.requests == []
    assert ("星辰科技" in str(sent)) is not legacy_checkpoint
    assert "远山实业" not in str(sent)
