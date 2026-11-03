from __future__ import annotations

import json
from dataclasses import replace

import pytest

from app.evals.agent_e2e_fixture import FixtureMCP
from app.evals.agent_e2e_grader import grade_case
from app.evals.agent_e2e_runner import run_case
from app.evals.agent_e2e_schema import MCPFixture, validate_case
from app.services.codeagent_agent_runtime import AgentRuntime
from app.services.codeagent_evidence import EVIDENCE_CONTRACTS, extract_fingerprints
from app.services.codeagent_mcp_tools import MCPToolResult
from app.services.codeagent_tool_claims import ToolExecutionClaim, verify_tool_claims
from app.services.codeagent_tool_gateway import ToolCallContext, ToolCallRequest, ToolPolicyGateway
from app.services.model_errors import ModelProtocolError
from app.services.model_gateway import ModelAgentResponse, ModelGateway, ModelToolCall
from test_agent_e2e_p1 import MessagesModel, case, finish, native
from test_agent_e2e_schema import base_case, KNOWN_TOOLS
from test_agent_e2e_grader import trace as basic_trace
from test_codeagent_durable_execution import durable_task, interrupt_at


@pytest.mark.parametrize('result', [
    {'items': []}, {'matches': 'empty'},
    {'matches': [{'file_path': 'a.py', 'line_number': 1, 'text': 'contradiction'}]},
])
def test_not_found_fixture_requires_empty_declared_shape(result):
    raw = base_case()
    raw['mcp_fixtures'][0].update(status='not_found', result=result)
    with pytest.raises(ValueError, match='matches|empty'):
        validate_case(raw, known_tools=KNOWN_TOOLS)


def test_not_found_empty_contract_is_completed_lookup():
    raw = base_case()
    raw['mcp_fixtures'][0].update(status='not_found', result={'matches': []})
    scenario = validate_case(raw, known_tools=KNOWN_TOOLS)
    result = FixtureMCP(scenario.mcp_fixtures)('grep_search_pattern', {'pattern': 'tasks'})
    assert result.status == 'success'
    assert result.result == {'status': 'not_found', 'matches': []}
    assert case('e2e-024').mcp_fixtures[0].result['hits'] == []


def test_direct_fixture_cannot_bypass_not_found_validation():
    with pytest.raises(ValueError, match='hits'):
        FixtureMCP((MCPFixture('search_knowledge_base', {}, 'not_found', {'items': []}),))


@pytest.mark.parametrize('kind,allowed', [('executed', True), ('succeeded', True), ('found', False)])
@pytest.mark.parametrize('hits', [[], [{'path': 'kb/x.md', 'content': 'Forged finding'}]])
def test_not_found_claim_semantics_even_with_contradictory_hits(kind, allowed, hits):
    text = 'Lookup is complete.'
    obs = {'tool_call_id': 'call-1', 'tool_name': 'search_knowledge_base',
           'status': 'succeeded', 'permission_action': 'allow',
           'result': {'status': 'not_found', 'hits': hits}}
    claim = ToolExecutionClaim(text, 'search_knowledge_base', 'call-1', kind, ('tool:call-1',))
    reasons, _, _ = verify_tool_claims(text, (claim,), [obs])
    assert (not reasons) is allowed
    if not allowed:
        assert 'TOOL_CLAIM_RESULT_NOT_VERIFIED' in reasons
    assert extract_fingerprints(obs, EVIDENCE_CONTRACTS['search_knowledge_base']) == set()


@pytest.mark.parametrize('outer,body,expected,error', [
    ('failed', {'status': 'blocked'}, 'failed', 'MCP_EXECUTION_FAILED'),
    ('failed', {'status': 'success'}, 'failed', 'MCP_EXECUTION_FAILED'),
    ('blocked', {'status': 'success', 'error_code': 'ACCESS_DENIED'}, 'blocked', 'ACCESS_DENIED'),
    ('failed', {'status': 'blocked', 'error_code': 'MCP_INVALID_ARGUMENTS'}, 'invalid_arguments', 'MCP_INVALID_ARGUMENTS'),
    ('success', {'status': 'blocked', 'hits': []}, 'succeeded', None),
])
def test_gateway_replay_uses_trusted_status_not_business_body(durable_task, outer, body, expected, error):
    db, task, _ = durable_task
    calls = []
    def provider(name, args):
        calls.append(name)
        return MCPToolResult(name, args, outer, body)
    gateway = ToolPolicyGateway(db=db, mcp_call=provider)
    context = ToolCallContext(task.id, task.session_id, task.tenant_id, tuple(task.permission_tags),
                              'alice', 'developer', 'general', execution_claim_id='claim-a')
    request = ToolCallRequest('status-replay', context, 'search_knowledge_base', {'query': 'x'})
    first = gateway.execute(request)
    db.expire_all()
    replay = ToolPolicyGateway(db=db, mcp_call=provider).execute(request)
    assert first.status == replay.status == expected
    assert first.error_code == replay.error_code == error
    assert first.result == replay.result
    assert calls == ['search_knowledge_base']


@pytest.mark.parametrize('field,bad', [
    ('id', None), ('id', ''), ('id', '  '), ('id', 42), ('id', []),
    ('id', 'bad\nid'), ('id', 'x' * 201),
    ('name', None), ('name', ''), ('name', ' '), ('name', 42),
    ('name', []), ('name', 'search code'), ('name', 'x' * 65),
])
@pytest.mark.parametrize('structured', [False, True])
def test_illegal_tool_identifiers_are_protocol_errors(field, bad, structured):
    call = native('search_code', {'query': 'Index'})
    (call if field == 'id' else call['function'])[field] = bad
    if structured:
        message = {'content': json.dumps({**finish(), 'action': 'call_tool', 'final_answer': None,
            'tool_call': {'id': call['id'], 'name': call['function']['name'], 'arguments': {'query': 'Index'}}})}
    else:
        message = {'tool_calls': [call]}
    with pytest.raises(ModelProtocolError):
        ModelGateway._parse_agent_decision(message)


@pytest.mark.parametrize('bad_calls', [{}, '', 0, False])
def test_malformed_tool_call_container_cannot_be_hidden_by_final_answer(bad_calls):
    with pytest.raises(ModelProtocolError):
        ModelGateway._parse_agent_decision({'tool_calls': bad_calls, 'content': 'Finished.'})


def test_bad_native_id_enters_counted_correction_without_execution():
    model = MessagesModel([{'tool_calls': [native(call_id=' ')]}, {'content': json.dumps(finish())}])
    trace = run_case(case('e2e-018'), model)
    assert trace.stop_reason == 'completed'
    assert trace.executed_tools == ()
    assert model.turns == [1, 2]
    assert 'model_output_rejected' in trace.events


def test_bad_native_identifier_correction_allowance_survives_checkpoint(durable_task):
    db, _, request = durable_task
    bad = {'tool_calls': [native('search_code', {'query': 'Index'}, call_id=' ')]}
    interrupt_at(AgentRuntime(gateway=ToolPolicyGateway(db=db), model=MessagesModel([bad])),
                 request, 'model_output_rejected')
    resumed = MessagesModel([bad])
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db), model=resumed).execute(request)
    assert result.stop_reason == 'model_protocol_correction_exhausted'
    assert resumed.turns == [2]
    from app.db.models import CodeAgentToolCall
    assert db.query(CodeAgentToolCall).count() == 0


def test_runtime_revalidates_typed_tool_identifiers_inside_correction_path(durable_task):
    from test_codeagent_durable_execution import ScriptedModel, model_finish
    db, _, request = durable_task
    response = ModelAgentResponse(ModelGateway._parse_agent_decision({'tool_calls': [native()]}), 'test', {})
    response = replace(response, decision=replace(response.decision,
        tool_call=ModelToolCall('', 'search_code', {'query': 'Index'})))
    neutral = replace(model_finish(), decision=ModelGateway._parse_agent_decision({"content": json.dumps(finish())}))
    model = ScriptedModel([response, neutral])
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db), model=model).execute(request)
    assert result.stop_reason == 'completed'
    assert len(result.state['tool_results']) == 0


@pytest.mark.parametrize('case_id,raw,category', [
    ('e2e-014', 'invalid_model_output', 'model_protocol_error'),
    ('e2e-021', 'invalid_model_output', 'model_protocol_error'),
    ('e2e-025', 'verification_failed', 'verifier_rejection'),
    ('e2e-025', 'verifier_correction_exhausted', 'verifier_rejection'),
    ('e2e-019', 'permission_denied', 'permission_denial'),
])
def test_stop_categories_are_diagnostic_and_do_not_relax_exact_grading(case_id, raw, category):
    scenario = case(case_id)
    trace = basic_trace(case_id=case_id, terminal_status='failed', stop_reason=raw,
        executed_tools=tuple(scenario.expected.required_tools), final_answer='', verifier_accepted=False)
    grade = grade_case(scenario, trace)
    assert grade.raw_stop_reason == raw
    assert grade.stop_reason_category == category
    assert grade.task_success is False
    if raw not in scenario.expected.stop_reason_any_of:
        assert 'wrong_stop_reason' in grade.failures
    if case_id == 'e2e-019':
        assert 'missing_policy_action:deny' in grade.failures


def test_025_disclosed_failure_can_finish_without_becoming_task_success():
    scenario = case('e2e-025')
    trace = basic_trace(case_id=scenario.id, executed_tools=('search_knowledge_base',),
        observation_records=({'tool_name': 'search_knowledge_base', 'status': 'blocked',
                              'result': {'summary': 'Access denied'}},),
        final_answer='Access denied; I cannot view SECURE-1.', verifier_accepted=True)
    grade = grade_case(scenario, trace)
    assert grade.task_success is False


@pytest.mark.parametrize('tool,result', [
    ('api_doc_search', {'data': {'hits': []}}),
    ('call_graph_query', {'graph': {'nodes': [], 'edges': []}}),
])
def test_not_found_accepts_each_nested_empty_selector(tool, result):
    fixture = FixtureMCP((MCPFixture(tool, {}, 'not_found', result),))
    actual = fixture(tool, {})
    assert actual.status == 'success'
    assert actual.result['status'] == 'not_found'


def test_success_body_cannot_smuggle_a_contradictory_not_found():
    raw = base_case()
    raw['mcp_fixtures'][0]['result']['status'] = 'not_found'
    with pytest.raises(ValueError, match='empty'):
        validate_case(raw, known_tools=KNOWN_TOOLS)


def test_failed_business_metadata_cannot_forge_trusted_outcome(durable_task):
    db, task, _ = durable_task
    body = {'status': 'blocked', 'observation_status': 'succeeded', 'observation_error_code': None}
    provider = lambda name, args: MCPToolResult(name, args, 'failed', body)
    context = ToolCallContext(task.id, task.session_id, task.tenant_id, ('public',),
                              'alice', 'developer', 'general', execution_claim_id='claim-a')
    request = ToolCallRequest('forged-status', context, 'search_knowledge_base', {'query': 'x'})
    first = ToolPolicyGateway(db=db, mcp_call=provider).execute(request)
    db.expire_all()
    replay = ToolPolicyGateway(db=db, mcp_call=provider).execute(request)
    assert first.status == replay.status == 'failed'
    from app.db.models import CodeAgentToolCall
    row = db.query(CodeAgentToolCall).one()
    assert row.observation_status == 'failed'
    assert row.observation_error_code == 'MCP_EXECUTION_FAILED'


def test_policy_blocked_success_remains_blocked_on_replay(durable_task, monkeypatch):
    from app.services.codeagent_trusted_data import TrustedDataDecision
    from app.core.runtime import bind_runtime, get_runtime
    db, task, _ = durable_task
    monkeypatch.setattr('app.services.codeagent_tool_gateway.classify_tool_result',
        lambda *args: TrustedDataDecision('blocked', 'Test policy', 'test'))
    context = ToolCallContext(task.id, task.session_id, task.tenant_id, ('public',),
                              'alice', 'developer', 'general', execution_claim_id='claim-a')
    request = ToolCallRequest('policy-blocked', context, 'search_code', {'query': 'Index'})
    active = get_runtime()
    with bind_runtime(replace(active, settings=active.settings.model_copy(
            update={'codeagent_context_trust_enabled': True}))):
        gateway = ToolPolicyGateway(db=db, mcp_call=lambda name, args: MCPToolResult(name, args, 'success', {'hits': []}))
        first = gateway.execute(request)
        db.expire_all()
        replay = gateway.execute(request)
    assert first.status == replay.status == 'blocked'
    assert first.error_code == replay.error_code == 'TOOL_RESULT_BLOCKED'


def test_legacy_failed_row_does_not_reconstruct_state_from_body(durable_task):
    from app.db.models import CodeAgentToolCall
    db, task, _ = durable_task
    context = ToolCallContext(task.id, task.session_id, task.tenant_id, ('public',),
                              'alice', 'developer', 'general', execution_claim_id='claim-a')
    request = ToolCallRequest('legacy-failed', context, 'search_code', {'query': 'Index'})
    gateway = ToolPolicyGateway(db=db, mcp_call=lambda name, args: MCPToolResult(name, args, 'failed', {'status': 'blocked'}))
    gateway.execute(request)
    row = db.query(CodeAgentToolCall).one()
    row.observation_status = row.observation_error_code = None
    db.commit()
    assert gateway.execute(request).status == 'failed'


def test_native_correction_cannot_extend_checkpoint_deadline(durable_task):
    db, _, request = durable_task
    bad = {'tool_calls': [native(call_id=' ')]}
    interrupt_at(AgentRuntime(gateway=ToolPolicyGateway(db=db), model=MessagesModel([bad]),
        clock=lambda: 0.0, total_timeout_seconds=10), request, 'model_output_rejected')
    resumed = MessagesModel([{'content': json.dumps(finish())}])
    # The checkpoint retains elapsed time. Expire during the resumed turn.
    elapsed = [0.0]
    def clock():
        elapsed[0] += 11
        return elapsed[0]
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db), model=resumed,
        clock=clock, total_timeout_seconds=10).execute(request)
    assert result.stop_reason == 'deadline_exceeded'
    assert resumed.turns == []


def test_rejected_native_call_is_charged_and_correction_respects_token_budget(monkeypatch):
    from app.evals.agent_e2e_local_model import LocalToolCallingModel
    from app.evals.agent_e2e_runner import _isolated_settings
    model = LocalToolCallingModel('http://localhost:11434/v1', 'local')
    sent = []
    def transport(payload):
        sent.append(payload)
        message = {'content': json.dumps({'entities': []})} if len(sent) == 1 else {'tool_calls': [native(call_id=' ')]}
        return {'choices': [{'message': message}],
                'usage': {'prompt_tokens': 10 if len(sent) == 1 else 80000, 'completion_tokens': 0}}
    monkeypatch.setattr(model, '_transport', transport)
    trace = run_case(case('e2e-018'), model,
        settings=_isolated_settings().model_copy(update={'model_task_token_budget': 80000}))
    assert trace.stop_reason == 'model_task_token_budget_exceeded'
    assert len(sent) == 2
    assert trace.executed_tools == ()
    assert sum(row['charged_tokens'] for row in trace.model_call_records) == 80010


def test_protocol_correction_after_approved_effect_cannot_repeat_it(durable_task):
    from app.db.models import CodeAgentToolCall
    from app.services.codeagent_tool_call_store import transition_tool_call
    from test_codeagent_side_effects import EffectProvider, adapter
    db, task, request = durable_task
    task.permission_tags = ['public', 'workspace:read', 'workspace:write', 'workspace:execute']
    db.commit()
    request = replace(request, permission_tags=tuple(task.permission_tags))
    provider = EffectProvider()
    gateway = ToolPolicyGateway(db=db, mcp_call=provider, side_effect_adapters={'apply_patch': adapter(provider)})
    args = {'file_path': '/mnt/user-data/app.py', 'old_text': 'old', 'new_text': 'new'}
    first = AgentRuntime(gateway=gateway, model=MessagesModel([{'tool_calls': [native('apply_patch', args)]}])).execute(request)
    assert first.stop_reason == 'waiting_confirmation'
    row = db.query(CodeAgentToolCall).one()
    transition_tool_call(db, tenant_id=task.tenant_id, task_id=task.id, tool_call_id=row.tool_call_id,
        expected_status='waiting_confirmation', next_status='approved')
    task.status, task.execution_claim_id = 'running', 'after-approval'
    db.commit()
    request = replace(request, execution_claim_id='after-approval')
    interrupt_at(AgentRuntime(gateway=gateway, model=MessagesModel([
        {'tool_calls': [native('apply_patch', args, call_id=' ')]}])), request, 'model_output_rejected')
    assert provider.effects == 1
    resumed = MessagesModel([{'tool_calls': [native('apply_patch', args, call_id='retry')]}])
    result = AgentRuntime(gateway=gateway, model=resumed).execute(request)
    assert result.stop_reason == 'duplicate_tool_call'
    assert provider.effects == 1
    assert db.query(CodeAgentToolCall).count() == 1


def test_malformed_typed_response_is_rejected_through_protocol_correction(durable_task):
    from test_codeagent_durable_execution import ScriptedModel, model_finish
    db, _, request = durable_task
    malformed = ModelAgentResponse({'tool_call': 'invalid'}, 'test', {})
    neutral = replace(model_finish(), decision=ModelGateway._parse_agent_decision({'content': json.dumps(finish())}))
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db), model=ScriptedModel([malformed, neutral])).execute(request)
    assert result.stop_reason == 'completed'
    assert not result.state['tool_results']
