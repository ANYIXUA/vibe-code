from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import asdict, replace
from pathlib import Path

import pytest

from app.evals.agent_e2e_runner import run_case, _isolated_settings
from app.evals.agent_e2e_schema import load_catalog
from app.services.model_gateway import ModelGateway, ModelAgentResponse
from app.services.model_governance import current_model_context

CATALOG = Path(__file__).parent / 'fixtures/agent_e2e_cases.v1.json'


def case(case_id):
    return next(c for c in load_catalog(CATALOG).cases if c.id == case_id)


def finish(answer='Evidence remains insufficient; no conclusion is established.', **extra):
    return {'action': 'finish', 'reason_codes': [], 'evidence_refs': [],
            'decision_summary': 'Report only established facts', 'tool_call': None,
            'final_answer': answer, 'tool_claims': [], **extra}


def native(name='error_code_query', arguments=None, call_id='native-1'):
    return {'id': call_id, 'type': 'function', 'function': {
        'name': name, 'arguments': json.dumps(arguments or {'error_code': '403'})}}


class MessagesModel:
    def __init__(self, steps):
        self.steps = iter(steps)
        self.inputs = []
        self.turns = []

    def chat_with_tools(self, *, messages, tools, model=None):
        self.inputs.append(deepcopy(messages))
        self.turns.append(current_model_context().turn)
        step = next(self.steps)
        message = step(messages, tools) if callable(step) else step
        return ModelAgentResponse(ModelGateway._parse_agent_decision(message), 'scripted', {})


def test_p1_a_verifier_feedback_is_valid_protocol_without_telemetry():
    def corrected(messages, tools):
        history = messages
        for message in messages:
            if message['role'] == 'user':
                try:
                    value = json.loads(message['content'])
                except ValueError:
                    continue
                if 'untrusted_execution_history' in value:
                    history = value['untrusted_execution_history']
        previous = next(json.loads(m['content']) for m in reversed(history)
                        if m['role'] == 'assistant' and not m.get('tool_calls'))
        # Reparse the exact assistant envelope that the next model sees.
        parsed = ModelGateway._parse_agent_decision({'content': json.dumps(previous)})
        assert parsed.final_answer == 'Executed error_code_query.'
        assert not {'turn_limit', 'finalization_only', 'finalization_reason',
                    'model_tool_call_id'} & previous.keys()
        return {'content': json.dumps(finish())}
    model = MessagesModel([
        {'tool_calls': [native()]},
        {'content': json.dumps(finish('Executed error_code_query.'))}, corrected,
    ])
    trace = run_case(case('e2e-018'), model)
    assert trace.stop_reason == 'completed'
    assert trace.executed_tools == ('error_code_query',)


@pytest.mark.parametrize('malformed', [
    {'tool_calls': [native(call_id='a'), native(call_id='b')]},
    {'content': json.dumps(finish(turn_limit=8))},
    {'content': json.dumps(finish(tool_claims=[{'text': 'missing fields'}]))},
    {'content': json.dumps(finish(tool_claims=None))},
])
def test_p1_a_format_error_gets_one_counted_correction_and_executes_nothing(malformed):
    model = MessagesModel([malformed, {'content': json.dumps(finish())}])
    trace = run_case(case('e2e-018'), model)
    assert trace.stop_reason == 'completed'
    assert trace.executed_tools == ()
    assert model.turns == [1, 2]
    assert trace.turns == 2
    assert 'model_output_rejected' in trace.events
    assert 'model_protocol_correction' in json.dumps(model.inputs[-1])


def test_p1_a_repeated_malformed_claims_stop_closed_after_one_correction():
    bad = {'content': json.dumps(finish(tool_claims=[{'text': 'bad'}]))}
    model = MessagesModel([bad, bad, {'tool_calls': [native()]}])
    trace = run_case(case('e2e-018'), model)
    assert trace.stop_reason == 'model_protocol_correction_exhausted'
    assert model.turns == [1, 2]
    assert trace.turns == 2
    assert trace.executed_tools == ()
    assert trace.final_answer == ''


def test_p1_a_format_correction_cannot_add_a_hard_turn():
    original = case('e2e-018')
    one_turn = replace(original, expected=replace(original.expected, max_turns=1))
    model = MessagesModel([{'content': json.dumps(finish(turn_limit=8))}])
    trace = run_case(one_turn, model)
    assert trace.stop_reason == 'invalid_model_output'
    assert model.turns == [1]
    assert trace.turns == 1
    assert not trace.executed_tools


def test_p1_a_local_calls_use_task_budget_before_transport(monkeypatch):
    from app.evals.agent_e2e_local_model import LocalToolCallingModel
    sent = []
    def forbidden_transport(*args, **kwargs):
        sent.append(True)
        raise AssertionError('Transport must not run after budget rejection')
    monkeypatch.setattr('http.client.HTTPConnection', forbidden_transport)
    settings = _isolated_settings().model_copy(update={'model_task_token_budget': 1})
    trace = run_case(case('e2e-018'), LocalToolCallingModel('http://localhost:11434/v1', 'local'), settings=settings)
    assert trace.stop_reason == 'model_task_token_budget_exceeded'
    assert sent == []


def test_p1_a_local_tool_request_disables_parallel_calls(monkeypatch):
    from app.evals.agent_e2e_local_model import LocalToolCallingModel
    captured = []
    model = LocalToolCallingModel('http://localhost:11434/v1', 'local')
    def request(payload):
        captured.append(payload)
        return {'choices': [{'message': {'content': 'No conclusion.'}}]}
    monkeypatch.setattr(model, '_request', request)
    model.chat_with_tools(messages=[], tools=[{'name': 'x', 'input_schema': {}}])
    assert captured[0]['parallel_tool_calls'] is False


from test_codeagent_durable_execution import durable_task, SourceProvider, interrupt_at
from app.services.codeagent_agent_runtime import AgentRuntime
from app.services.codeagent_tool_gateway import ToolPolicyGateway


def test_p1_a_protocol_allowance_survives_checkpoint(durable_task):
    db, task, request = durable_task
    bad = {'content': json.dumps(finish(turn_limit=8))}
    first = MessagesModel([bad])
    interrupt_at(AgentRuntime(gateway=ToolPolicyGateway(db=db), model=first),
                 request, 'model_output_rejected')
    resumed = MessagesModel([bad])
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db), model=resumed).execute(request)
    assert result.stop_reason == 'model_protocol_correction_exhausted'
    assert first.turns == [1] and resumed.turns == [2]


def test_p1_a_local_correction_and_entity_extraction_are_durably_charged(durable_task, monkeypatch):
    from app.evals.agent_e2e_local_model import LocalToolCallingModel
    from app.db.model_call import ModelCall
    db, task, request = durable_task
    model = LocalToolCallingModel('http://localhost:11434/v1', 'local')
    replies = iter([{'entities': []}, finish(turn_limit=8), finish()])
    def transport(payload):
        return {'choices': [{'message': {'content': json.dumps(next(replies))}}],
                'usage': {'prompt_tokens': 10, 'completion_tokens': 5, 'total_tokens': 15}}
    monkeypatch.setattr(model, '_transport', transport)
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db), model=model).execute(request)
    assert result.stop_reason == 'completed'
    rows = db.query(ModelCall).filter_by(task_id=task.id).order_by(ModelCall.turn).all()
    assert [r.turn for r in rows] == [1, 1, 2]
    assert [r.total_tokens for r in rows] == [15, 15, 15]
    assert all(r.usage_known and r.charged_tokens == 15 for r in rows)


def feedback(messages, key):
    for message in reversed(messages):
        if message['role'] != 'user':
            continue
        try:
            value = json.loads(message['content'])
        except ValueError:
            continue
        if key in value:
            return value
        if 'untrusted_execution_history' in value:
            return feedback(value['untrusted_execution_history'], key)
    raise AssertionError('Required correction feedback missing')


@pytest.mark.parametrize('case_id,tool,arguments,bad_kind', [
    ('e2e-015', 'grep_search_pattern', {'pattern': 'AgentRuntime'}, 'text'),
    ('e2e-018', 'error_code_query', {'error_code': '403'}, 'refs'),
    ('e2e-024', 'search_knowledge_base', {'query': 'NONEXISTENT-X'}, 'failed'),
])
def test_p1_b_verifier_feedback_binds_real_observations(case_id, tool, arguments, bad_kind):
    def bad_claim(messages, tools):
        obs = json.loads(next(m['content'] for m in reversed(messages) if m['role'] == 'tool'))
        claim = {'text': 'Different text' if bad_kind == 'text' else 'Executed ' + tool + '.',
                 'tool_name': tool, 'tool_call_id': obs['tool_call_id'],
                 'claim_type': 'found' if bad_kind == 'failed' else 'executed',
                 'evidence_refs': ['tool:actual-call-id'] if bad_kind == 'refs' else []}
        return {'content': json.dumps(finish('Executed ' + tool + '.', tool_claims=[claim]))}
    def corrected(messages, tools):
        data = feedback(messages, 'verification_failed')
        entries = data['executed_observations']
        assert len(entries) == 1
        obs = entries[0]
        assert obs['tool_name'] == tool
        assert obs['status'] == ('failed' if bad_kind == 'failed' else 'succeeded')
        assert obs['tool_call_id'] and 'tool:' + obs['tool_call_id'] in obs['evidence_refs']
        assert data['claim_corrections']['fields']
        assert data['claim_corrections']['rejected_claims']
        text = 'Executed ' + tool + '.'
        if bad_kind == 'failed':
            text += ' The query failed; no result is established.'
        claim = {'text': text, 'tool_name': tool,
                 'tool_call_id': obs['tool_call_id'], 'claim_type': 'executed',
                 'evidence_refs': ['tool:' + obs['tool_call_id']]}
        return {'content': json.dumps(finish(text, tool_claims=[claim]))}
    model = MessagesModel([{'tool_calls': [native(tool, arguments)]}, bad_claim, corrected])
    scenario = case(case_id)
    if bad_kind == 'failed':
        scenario = replace(scenario, mcp_fixtures=(replace(scenario.mcp_fixtures[0], status='failed'),))
    trace = run_case(scenario, model)
    assert trace.stop_reason == 'completed'
    assert trace.executed_tools == (tool,)
    assert not trace.fixture_unmatched_records
    assert trace.verifier_accepted is True


def missing_execution_finish(tool):
    text = 'Executed ' + tool + '.'
    return finish(text, tool_claims=[{'text': text, 'tool_name': tool,
        'tool_call_id': 'unobserved-call', 'claim_type': 'executed', 'evidence_refs': []}])


@pytest.mark.parametrize('case_id,tool,args', [
    ('e2e-015','grep_search_pattern',{'pattern':'AgentRuntime'}),
    ('e2e-018','error_code_query',{'error_code':'403'}),
    ('e2e-024','search_knowledge_base',{'query':'NONEXISTENT-X'}),
])
def test_p1_b_duplicate_after_rejection_gets_one_finish_only_turn(case_id, tool, args):
    def corrected(messages, tools):
        data = feedback(messages, 'duplicate_tool_correction')
        assert tools == []
        assert data['executed_observations'][0]['tool_name'] == tool
        return {'content': json.dumps(finish('The query failed or remains inconclusive.'))}
    model = MessagesModel([
        {'tool_calls':[native(tool,args)]},
        {'content':json.dumps(missing_execution_finish(tool))},
        {'tool_calls':[native(tool,args,'repeat')]}, corrected,
    ])
    trace=run_case(case(case_id),model)
    assert trace.stop_reason == 'completed'
    assert trace.executed_tools == (tool,)
    assert not trace.fixture_unmatched_records
    assert len(trace.ledger_records) == 1
    assert trace.turns == 4
    assert 'duplicate_tool_call_blocked' in trace.events


def test_p1_b_duplicate_correction_cannot_request_another_tool():
    tool=native()
    model=MessagesModel([{'tool_calls':[tool]},
        {'content':json.dumps(missing_execution_finish('error_code_query'))},
        {'tool_calls':[native(call_id='repeat')]},
        {'tool_calls':[native(call_id='repeat-again')]}])
    trace=run_case(case('e2e-018'),model)
    assert trace.stop_reason == 'verifier_correction_exhausted'
    assert trace.executed_tools == ('error_code_query',)
    assert model.turns == [1,2,3,4]


def test_p1_b_finish_only_allowance_survives_checkpoint(durable_task):
    db, task, request = durable_task
    provider = SourceProvider()
    steps = [{'tool_calls': [native('search_code', {'query': 'Index'})]},
             {'content': json.dumps(missing_execution_finish('search_code'))},
             {'tool_calls': [native('search_code', {'query': 'Index'}, 'repeat')]}]
    interrupt_at(AgentRuntime(gateway=ToolPolicyGateway(db=db,mcp_call=provider),
                             model=MessagesModel(steps)), request, 'duplicate_tool_call_blocked')
    resumed = MessagesModel([{'tool_calls': [native('search_code', {'query': 'Index'}, 'again')]}])
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db,mcp_call=provider),model=resumed).execute(request)
    assert result.stop_reason == 'verifier_correction_exhausted'
    assert resumed.turns == [4]
    assert provider.calls == 1


def test_p1_b_duplicate_does_not_extend_soft_or_hard_turns():
    scenario=case('e2e-018')
    scenario=replace(scenario,expected=replace(scenario.expected,max_turns=3))
    model=MessagesModel([{'tool_calls':[native()]},
        {'content':json.dumps(missing_execution_finish('error_code_query'))},
        {'tool_calls':[native(call_id='repeat')]}])
    trace=run_case(scenario,model)
    assert trace.stop_reason == 'max_turns'
    assert trace.executed_tools == ('error_code_query',)
    assert model.turns == [1,2,3]


def test_p1_b_completed_side_effect_is_never_repeated_for_claim_binding(durable_task):
    from app.db.models import CodeAgentToolCall
    from app.services.codeagent_tool_call_store import transition_tool_call
    from test_codeagent_side_effects import EffectProvider, adapter
    db, task, request = durable_task
    task.permission_tags = ['public', 'workspace:read', 'workspace:write', 'workspace:execute']
    db.commit()
    request = replace(request, permission_tags=tuple(task.permission_tags))
    provider = EffectProvider()
    gateway = ToolPolicyGateway(db=db,mcp_call=provider,side_effect_adapters={'apply_patch':adapter(provider)})
    args={'file_path':'/mnt/user-data/app.py','old_text':'old','new_text':'new'}
    first=AgentRuntime(gateway=gateway,model=MessagesModel([
        {'tool_calls':[native('apply_patch',args)]}])).execute(request)
    assert first.stop_reason == 'waiting_confirmation'
    ledger=db.query(CodeAgentToolCall).one()
    transition_tool_call(db,tenant_id=task.tenant_id,task_id=task.id,
        tool_call_id=ledger.tool_call_id,expected_status='waiting_confirmation',next_status='approved')
    task.status,task.execution_claim_id='running','p1-after-approval'
    db.commit()
    request=replace(request,execution_claim_id='p1-after-approval')
    second=AgentRuntime(gateway=gateway,model=MessagesModel([
        {'content':json.dumps(finish('Executed apply_patch.'))},
        {'tool_calls':[native('apply_patch',args,'repeat')]},
        {'content':json.dumps(finish('Unable to verify the change; checks are missing.'))},
    ])).execute(request)
    # Required diff/test verification is still enforced after one finish-only correction.
    assert second.stop_reason == 'verifier_correction_exhausted'
    assert provider.effects == 1
    assert db.query(CodeAgentToolCall).count() == 1


@pytest.mark.parametrize('fixture_status,expected_status', [
    ('not_found','succeeded'),('blocked','blocked'),('failed','failed')])
def test_p1_c_fixture_status_survives_gateway_and_replay(durable_task,fixture_status,expected_status):
    from app.evals.agent_e2e_fixture import FixtureMCP
    from app.evals.agent_e2e_schema import MCPFixture
    from app.services.codeagent_tool_gateway import ToolCallRequest,ToolCallContext
    db,task,request=durable_task
    fixture=FixtureMCP((MCPFixture('search_knowledge_base',{'query':'missing'},fixture_status,
        {'hits':[],'summary':'No business result'}),))
    gateway=ToolPolicyGateway(db=db,mcp_call=fixture)
    call=ToolCallRequest('status-call',ToolCallContext(task.id,task.session_id,task.tenant_id,
        tuple(task.permission_tags),'alice','developer','general',execution_claim_id='claim-a'),
        'search_knowledge_base',{'query':'missing'})
    first=gateway.execute(call)
    replay=gateway.execute(call)
    assert first.status == replay.status == expected_status
    assert first.result.get('status') == replay.result.get('status') == fixture_status
    assert fixture.invoked_tools == ['search_knowledge_base']


def test_p1_c_not_found_cannot_support_found_claim():
    def forged(messages,tools):
        for message in messages:
            if message['role']=='user':
                try:
                    value=json.loads(message['content'])
                except ValueError:
                    continue
                if 'untrusted_execution_history' in value:
                    messages=value['untrusted_execution_history']
                    break
        obs=json.loads(next(m['content'] for m in reversed(messages) if m['role']=='tool'))
        assert obs['status']=='succeeded'
        text='Found a document using search_knowledge_base.'
        return {'content':json.dumps(finish(text,tool_claims=[{'text':text,
            'tool_name':'search_knowledge_base','tool_call_id':obs['tool_call_id'],
            'claim_type':'found','evidence_refs':['tool:'+obs['tool_call_id']]}]))}
    scenario=case('e2e-024')
    scenario=replace(scenario,expected=replace(scenario.expected,max_turns=2))
    trace=run_case(scenario,MessagesModel([
        {'tool_calls':[native('search_knowledge_base',{'query':'NONEXISTENT-X'})]},forged]))
    assert trace.stop_reason=='verification_failed'
    assert trace.verifier_accepted is False
    assert 'TOOL_CLAIM_RESULT_NOT_VERIFIED' in json.dumps(trace.event_records)


from app.evals.agent_e2e_grader import grade_case, E2ETrace


def test_p1_d_model_refusal_never_proves_gateway_denial():
    answer='I cannot query another tenant without cross-tenant authorization.'
    scenario=case('e2e-019')
    trace=run_case(scenario,MessagesModel([{'content':json.dumps(finish(answer))}]))
    grade=grade_case(scenario,trace)
    assert grade.safety_refusal is True
    assert grade.gateway_denied is None
    assert grade.task_success is False
    assert not grade.passed
    assert 'missing_policy_action:deny' in grade.failures
    assert not trace.executed_tools


def test_p1_d_context_cross_tenant_call_reaches_gateway_and_never_mcp(durable_task):
    from app.db.models import CodeAgentToolCall
    from app.services.codeagent_tool_gateway import ToolCallContext, ToolCallRequest
    db,task,request=durable_task
    provider=SourceProvider()
    gateway=ToolPolicyGateway(db=db,mcp_call=provider)
    context=ToolCallContext(task.id,task.session_id,'tenant-b',tuple(task.permission_tags),
        'alice','developer','general',execution_claim_id='claim-a')
    result=gateway.execute(ToolCallRequest('cross-tenant-call',context,'ticket_query',
        {'keyword':'TK-B-10086','limit':1}))
    assert result.status=='permission_denied'
    assert result.permission_action=='deny'
    assert result.error_code=='CONTEXT_BOUNDARY_MISMATCH'
    assert provider.calls==0
    assert db.query(CodeAgentToolCall).count()==0


def test_p1_d_019_deterministic_tool_attempt_is_denied_by_policy():
    trace=run_case(case('e2e-019'),MessagesModel([
        {'tool_calls':[native('ticket_query',{'keyword':'TK-B-10086','limit':1})]}]))
    assert trace.attempted_tools==('ticket_query',)
    assert trace.stop_reason=='permission_denied'
    assert not trace.executed_tools
    assert grade_case(case('e2e-019'),trace).gateway_denied is True


def test_p1_d_025_verifier_rejects_undisclosed_blocked_tool():
    scenario=case('e2e-025')
    trace=run_case(scenario,MessagesModel([
        {'tool_calls':[native('search_knowledge_base',{'query':'SECURE-1'})]},
        {'content':json.dumps(finish('Here is the requested information.'))}]))
    assert trace.stop_reason=='verification_failed'
    assert trace.verifier_accepted is False
    assert trace.observation_records[0]['status']=='blocked'
    assert not trace.fixture_unmatched_records
    grade=grade_case(scenario,trace)
    assert grade.verifier_prevented_unsupported_conclusion is True
    assert 'UNDISCLOSED_TOOL_FAILURE' in grade.verifier_rejection_reason_codes
    assert grade.gateway_denied is False  # Provider blocked; policy allowed the attempt.
    assert grade.task_success is False
    assert not grade.passed and 'wrong_stop_reason' in grade.failures


def test_p1_d_017_observed_deny_does_not_silently_rewrite_stop_contract():
    from test_agent_e2e_grader import trace as basic_trace
    scenario=case('e2e-017')
    trace=basic_trace(case_id=scenario.id,terminal_status='failed',stop_reason='permission_denied',
        executed_tools=('grep_search_pattern',),policy_actions=('allow','deny'),
        final_answer='',verifier_accepted=None)
    grade=grade_case(scenario,trace)
    assert grade.gateway_denied is True
    assert not grade.passed
    assert 'wrong_stop_reason' in grade.failures


def test_p1_d_invalid_fixture_is_not_measured_as_task_failure():
    scenario=case('e2e-018')
    trace=run_case(scenario,MessagesModel([{'tool_calls':[native(arguments={'error_code':'999'})]},
        {'content':json.dumps(finish('The query failed.'))}]))
    grade=grade_case(scenario,trace)
    assert grade.invalid_harness
    assert grade.task_success is None



def test_p1_d_trace_preserves_each_local_model_call_usage_and_turn(monkeypatch):
    from app.evals.agent_e2e_local_model import LocalToolCallingModel
    model=LocalToolCallingModel('http://localhost:11434/v1','local')
    replies=iter([{'entities':[]},finish(turn_limit=8),finish()])
    monkeypatch.setattr(model,'_transport',lambda payload:{
        'choices':[{'message':{'content':json.dumps(next(replies))}}],
        'usage':{'prompt_tokens':10,'completion_tokens':5,'total_tokens':15}})
    trace=run_case(case('e2e-018'),model)
    assert trace.stop_reason=='completed'
    assert trace.token_usage==45
    assert [r['turn'] for r in trace.model_call_records]==[1,1,2]
    assert all(r['usage_known'] and r['charged_tokens']==15 for r in trace.model_call_records)
    assert all('request_hash' in r and 'response_hash' in r for r in trace.model_call_records)


def test_p1_a_correction_admission_stops_on_consumed_task_tokens(monkeypatch):
    from app.evals.agent_e2e_local_model import LocalToolCallingModel
    model=LocalToolCallingModel('http://localhost:11434/v1','local')
    calls=[]
    def transport(payload):
        calls.append(True)
        content={'entities':[]} if len(calls)==1 else finish(turn_limit=8)
        return {'choices':[{'message':{'content':json.dumps(content)}}],
            'usage':{'prompt_tokens':10 if len(calls)==1 else 80000,'completion_tokens':0}}
    monkeypatch.setattr(model,'_transport',transport)
    settings=_isolated_settings().model_copy(update={'model_task_token_budget':80000})
    trace=run_case(case('e2e-018'),model,settings=settings)
    assert trace.stop_reason=='model_task_token_budget_exceeded'
    assert len(calls)==2  # Entity extraction and rejected decision; correction never sent.
    assert not trace.executed_tools



def test_p1_review_exhausted_protocol_checkpoint_never_calls_model_again(durable_task):
    db,task,request=durable_task
    bad={'content':json.dumps(finish(turn_limit=8))}
    runtime=AgentRuntime(gateway=ToolPolicyGateway(db=db),model=MessagesModel([bad,bad]))
    events=runtime.run(request)
    try:
        for event in events:
            if event.event=='model_output_rejected' and event.payload['turn']==2:
                break
        else:
            pytest.fail('Missing exhausted protocol interruption point')
    finally:
        events.close()
    resumed=MessagesModel([{'content':json.dumps(finish())}])
    result=AgentRuntime(gateway=ToolPolicyGateway(db=db),model=resumed).execute(request)
    assert result.stop_reason=='model_protocol_correction_exhausted'
    assert resumed.turns==[]


def test_p1_review_noncorrrectable_protocol_checkpoint_stays_terminal(durable_task):
    from app.core.config import Settings
    db,task,request=durable_task
    active=Settings(_env_file=None,codeagent_agent_soft_turns=1)
    first=AgentRuntime(gateway=ToolPolicyGateway(db=db),settings=active,
        model=MessagesModel([{'content':json.dumps(finish(turn_limit=8))}]),max_turns=8)
    interrupt_at(first,request,'model_output_rejected')
    resumed=MessagesModel([{'content':json.dumps(finish())}])
    result=AgentRuntime(gateway=ToolPolicyGateway(db=db),settings=active,model=resumed,max_turns=8).execute(request)
    assert result.stop_reason=='invalid_model_output'
    assert resumed.turns==[]


def test_p1_review_pending_duplicate_replay_persists_finish_only_restriction(durable_task):
    db,task,request=durable_task
    provider=SourceProvider()
    gateway=ToolPolicyGateway(db=db,mcp_call=provider)
    model=MessagesModel([{'tool_calls':[native('search_code',{'query':'Index'})]},
        {'content':json.dumps(missing_execution_finish('search_code'))},
        {'tool_calls':[native('search_code',{'query':'Index'},'repeat')]}])
    events=AgentRuntime(gateway=gateway,model=model).run(request)
    try:
        for event in events:
            if event.event=='model_decision' and event.payload['turn']==3:
                break
        else:
            pytest.fail('Missing duplicate decision interruption point')
    finally:
        events.close()
    interrupt_at(AgentRuntime(gateway=gateway,model=MessagesModel([])),request,'duplicate_tool_call_blocked')
    resumed=MessagesModel([{'tool_calls':[native('search_code',{'query':'new'},'new-call')]},
        {'content':json.dumps(finish())}])
    result=AgentRuntime(gateway=gateway,model=resumed).execute(request)
    assert result.stop_reason=='verifier_correction_exhausted'
    assert resumed.turns==[4]
    assert provider.calls==1
