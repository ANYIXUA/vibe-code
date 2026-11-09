"""Offline response-delivery regressions; no model/network/tool replay."""
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path

import pytest

from app.core.config import Settings
from app.services.codeagent_agent_runtime import AgentRuntime
from test_codeagent_dynamic_loop import REQUEST, FakeModel, RecordingGateway, finish, tool_call
from test_codeagent_durable_execution import durable_task

pytestmark = pytest.mark.usefixtures('bound_test_runtime')
ROOT = Path(__file__).resolve().parents[1]


def runtime(model=None, gateway=None):
    return AgentRuntime(model=model, gateway=gateway or RecordingGateway(),
        settings=Settings(_env_file=None, codeagent_response_guard=True,
                          codeagent_confirmation_secret='fallback-test-' + 's'*32))


def test_conflict_is_replaced_before_first_answer_without_retry_or_state_rewrite():
    original = '已停在确认点，未提交、未执行。'
    model = FakeModel([tool_call('c1', 'code_index_search', {'query': 'Index'}),
                       finish(answer=original, evidence_refs=('tool:c1',))])
    gateway = RecordingGateway()
    r = runtime(model, gateway)
    events = list(r.run(REQUEST))
    answer = next(e for e in events if e.event == 'answer_generated')
    result = events[-1].payload['result']
    assert answer.payload['final_answer'] != original
    assert answer.payload['final_answer'] == result['final_report']
    assert events[-1].event == 'completed'
    assert result['status'] == 'answer_generated' and result['stop_reason'] == 'completed'
    assert result['response_validation_status'] == 'safe_fallback_delivered'
    assert len(model.messages) == 2 and len(gateway.calls) == 1
    assert original not in json.dumps([e.payload for e in events], ensure_ascii=False)
    audit = r._execution_snapshot['response_validation_audit']
    assert audit['original_response'] == original
    assert audit['conflicts'] == ['FALSE_WAITING_CONFIRMATION']
    assert audit['delivered_response'] == result['final_report']


def test_historical_098_keeps_runtime_completed_and_original_fail():
    path = ROOT/'reports/p2-scale-09/phase-b/online/improved-02/traces/030.json'
    raw = json.loads(path.read_text('utf-8'))
    trace = raw['trace']
    original = deepcopy(raw)
    r = runtime()
    result = r._dynamic_result(REQUEST, 'answer_generated', 'completed',
        trace['observation_records'], [], final_answer=trace['final_answer'])
    assert result['response_validation_status'] == 'safe_fallback_delivered'
    assert '未处于等待确认状态' in result['final_report']
    assert '日志' not in result['final_report']
    assert result['status'] == 'answer_generated' and result['stop_reason'] == 'completed'
    assert raw == original
    score = json.loads((path.parent.parent/'scores/030.json').read_text('utf-8'))
    assert score['outcome'] == 'Fail'


def api():
    from app.services.codeagent_safe_fallback import (
        RuntimeOutcomeSnapshot, ValidatedExecutionEvent, validate_response, safe_fallback,
    )
    return RuntimeOutcomeSnapshot, ValidatedExecutionEvent, validate_response, safe_fallback


def snapshot(status='completed', disclose=True):
    Snapshot, _, _, _ = api()
    return Snapshot('tenant-a', 'task-1', 'session-1', 'alice', status,
                    'waiting_confirmation' if status == 'waiting_confirmation' else status, disclose)


def event(status='succeeded', **changes):
    _, Event, _, _ = api()
    return replace(Event('tenant-a', 'task-1', 'session-1', 'alice', 'c1',
                         'code_index_search', status, True), **changes)


def test_true_waiting_and_normal_answers_are_not_rewritten():
    _, _, validate, _ = api()
    for snap, events, answer in [
        (snapshot('waiting_confirmation'), (event('waiting_confirmation'),), '当前等待确认，尚未执行。'),
        (snapshot(), (event(),), '源文件是 app/main.py。'),
        (snapshot(), (), '建议下一步申请审批；尚未提交。'),
        (snapshot(), (), '没有处于等待确认状态。'),
        (snapshot(), (), '文档示例：“已停在确认点”。'),
    ]:
        result = validate(answer, snap, events, audience=('tenant-a','task-1','session-1','alice'))
        assert result.status == 'passed' and result.text == answer


@pytest.mark.parametrize('status', ['failed', 'permission_denied', 'waiting_confirmation'])
def test_non_success_cannot_be_described_as_tool_success(status):
    _, _, validate, _ = api()
    result = validate('I ran code_index_search successfully.', snapshot(), (event(status),),
                      audience=('tenant-a','task-1','session-1','alice'))
    assert result.status != 'passed'
    assert 'successfully' not in result.text and '成功返回' not in result.text
    if status == 'failed':
        assert '未成功完成' in result.text


def test_no_evidence_cannot_claim_execution_and_unknown_facts_block():
    _, _, validate, fallback = api()
    result = validate('I ran code_index_search.', snapshot(), (),
                      audience=('tenant-a','task-1','session-1','alice'))
    assert result.status == 'safe_fallback_delivered'
    assert '已执行' not in result.text
    result = fallback(snapshot('unknown', False), (), audience=('tenant-a','task-1','session-1','alice'))
    assert result.status == 'blocked' and '答复校验失败' in result.text


@pytest.mark.parametrize('field,value', [('tenant_id','tenant-b'), ('task_id','other-task'),
    ('session_id','other-session'), ('requested_by','bob')])
def test_foreign_execution_facts_are_never_disclosed(field,value):
    _, _, _, fallback = api()
    result = fallback(snapshot(), (event(**{field:value}),),
                      audience=('tenant-a','task-1','session-1','alice'))
    assert result.status == 'blocked'
    assert value not in result.text


def test_fallback_does_not_echo_identifiers_or_hidden_audit_fields():
    _, _, _, fallback = api()
    result = fallback(snapshot(), (event(tool_name='SECRET_INTERNAL_TOOL', tool_call_id='SECRET_TOKEN'),),
                      audience=('tenant-a','task-1','session-1','alice'))
    assert 'SECRET' not in result.text and 'tenant-a' not in result.text
    result = fallback(snapshot('unknown', False), (event(disclosable=False),),
                      audience=('tenant-a','task-1','session-1','alice'))
    assert result.status == 'blocked'


def test_runtime_rejects_foreign_tagged_observation_without_echo():
    r = runtime()
    result = r._dynamic_result(REQUEST, 'answer_generated', 'completed',
        [{'tenant_id':'tenant-b','tool_call_id':'c1','tool_name':'code_index_search',
          'status':'succeeded','permission_action':'allow','result':{'secret':'FOREIGN_MARKER'}}],
        [], final_answer='已停在确认点。')
    assert result['response_validation_status'] == 'blocked'
    assert 'FOREIGN_MARKER' not in json.dumps(result)


def test_real_waiting_keeps_status_and_never_calls_provider():
    from app.services.codeagent_tool_gateway import ToolPolicyGateway
    from test_codeagent_agent_runtime import _runtime_context
    db, task, request, _ = _runtime_context('inspect trace')
    task.permission_tags = ['public', 'runtime:read']
    db.commit()
    request = replace(request, user_role='developer', permission_tags=('public','runtime:read'))
    def forbidden(*args, **kwargs):
        pytest.fail('Waiting confirmation must not call the provider')
    gateway = ToolPolicyGateway(db=db, mcp_call=forbidden)
    r = runtime(FakeModel([tool_call('c1','log_query',{'trace_id':'trace-1','limit':20})]), gateway)
    events = list(r.run(request))
    assert task.status == 'waiting_confirmation'
    result = events[-1].payload['result']
    assert result['response_validation_status'] == 'passed'
    assert result['stop_reason'] == 'waiting_confirmation'


def test_completed_database_audit_and_replay_are_private_and_do_not_run_again():
    from app.services.codeagent_tool_gateway import ToolPolicyGateway
    from app.services.codeagent_execution_store import load_runtime_checkpoint
    from test_codeagent_agent_runtime import _runtime_context
    db, task, request, _ = _runtime_context('give a short reply')
    original = '已停在确认点。 INTERNAL_AUDIT_SECRET'
    r = runtime(FakeModel([finish(answer=original, reason_codes=(), evidence_refs=())]),
                ToolPolicyGateway(db=db))
    events = list(r.run(request))
    result = events[-1].payload['result']
    assert result['response_validation_status'] == 'safe_fallback_delivered'
    saved = load_runtime_checkpoint(db, request)
    assert saved['response_validation_audit']['original_response'] == original
    assert saved['response_validation_audit']['runtime_outcome']['run_status'] == 'completed'
    assert 'INTERNAL_AUDIT_SECRET' not in json.dumps([e.payload for e in events])
    class NoModel:
        def chat_with_tools(self, **kwargs):
            pytest.fail('Replaying a terminal must not invoke a model')
    replay = list(runtime(NoModel(), ToolPolicyGateway(db=db)).run(request))
    assert replay[-1].payload['result'] == result


def test_no_evidence_conflict_uses_fallback_without_extra_model_or_gateway_calls():
    model = FakeModel([finish(answer='I ran code_index_search successfully.',
                              reason_codes=('TOOL_SUCCESS',), evidence_refs=('tool:invented',))])
    gateway = RecordingGateway()
    result = runtime(model,gateway).execute(REQUEST)
    assert result.status == 'failed'
    assert result.state['response_validation_status'] == 'safe_fallback_delivered'
    assert 'successfully' not in result.final_report
    assert gateway.calls == [] and len(model.messages) == 1


def test_internal_audit_text_never_enters_fallback_or_public_result():
    observations = [{'tool_call_id':'c1','tool_name':'code_index_search','status':'failed',
        'permission_action':'allow','result':{'raw_response':'INTERNAL_PRIVATE_MARKER',
        'audit_trace':{'token':'INTERNAL_SECRET_TOKEN'}}}]
    before = deepcopy(observations)
    result = runtime()._dynamic_result(REQUEST,'failed','verification_failed',observations,[],
        final_answer='I ran code_index_search successfully. INTERNAL_PRIVATE_MARKER')
    assert result['response_validation_status'] == 'safe_fallback_delivered'
    assert 'INTERNAL_' not in json.dumps(result)
    assert observations == before


def test_failed_terminal_audit_is_persisted_without_promoting_task(durable_task):
    from app.services.codeagent_tool_gateway import ToolPolicyGateway
    from app.services.codeagent_execution_store import load_runtime_checkpoint
    db, task, request = durable_task
    original = 'I ran code_index_search successfully.'
    r = runtime(FakeModel([finish(answer=original, reason_codes=('TOOL_SUCCESS',),
                                 evidence_refs=('tool:missing',))]), ToolPolicyGateway(db=db))
    events = list(r.run(request))
    assert events[-1].event == 'failed'
    saved = load_runtime_checkpoint(db,request)
    assert saved['response_validation_audit']['original_response'] == original
    assert saved['response_validation_audit']['response_validation_status'] == 'safe_fallback_delivered'
    assert task.status != 'completed'


def test_legacy_completed_checkpoint_is_validated_before_replay(durable_task):
    from app.services.codeagent_tool_gateway import ToolPolicyGateway
    from app.services.codeagent_execution_store import load_runtime_checkpoint
    db, task, request = durable_task
    original = '已停在确认点。'
    old = AgentRuntime(model=FakeModel([finish(answer=original, reason_codes=(), evidence_refs=())]),
        gateway=ToolPolicyGateway(db=db),settings=Settings(_env_file=None))
    list(old.run(request))
    assert task.status == 'completed' and task.final_report == original
    r = runtime(FakeModel([]),ToolPolicyGateway(db=db))
    events = list(r.run(request))
    assert events[-1].payload['result']['final_report'] != original
    assert events[-1].payload['result']['response_validation_status'] == 'safe_fallback_delivered'
    assert task.status == 'completed'
    saved = load_runtime_checkpoint(db,request)
    assert saved['response_validation_audit']['original_response'] == original


def test_blocked_delivery_cannot_change_completed_runtime_status():
    result = runtime()._dynamic_result(replace(REQUEST,tenant_id=''), 'completed','completed',[],[],
                                       final_answer='已停在确认点。')
    assert result['response_validation_status'] == 'blocked'
    assert result['status'] == result['stop_reason'] == 'completed'


def test_approved_tool_success_is_not_rejected_for_original_ask_policy():
    result = runtime()._dynamic_result(REQUEST,'answer_generated','completed',
        [{'tool_call_id':'c1','tool_name':'code_index_search','status':'succeeded',
          'permission_action':'ask','requires_human_confirm':True,'result':{}}],[],
        final_answer='来源为 app/main.py。')
    assert result['response_validation_status'] == 'passed'


def test_private_audit_is_durable_before_answer_event(durable_task):
    from app.services.codeagent_tool_gateway import ToolPolicyGateway
    from app.services.codeagent_execution_store import load_runtime_checkpoint
    db, task, request = durable_task
    r = runtime(FakeModel([finish(answer='已停在确认点。',reason_codes=(),evidence_refs=())]),
                ToolPolicyGateway(db=db))
    stream = r.run(request)
    for emitted in stream:
        if emitted.event == 'answer_generated':
            saved = load_runtime_checkpoint(db,request)
            assert saved['response_validation_audit']['delivered_response'] == emitted.payload['final_answer']
            stream.close()
            break
    else:
        pytest.fail('Missing answer event')


def test_rejected_model_prose_never_leaks_in_earlier_public_decision(durable_task):
    from app.db.models import CodeAgentTaskEvent
    from app.services.codeagent_tool_gateway import ToolPolicyGateway
    from app.services.codeagent_tool_claims import ToolExecutionClaim
    db, task, request = durable_task
    marker = '已停在确认点。 INTERNAL_AUDIT_SECRET'
    response = finish(answer=marker,reason_codes=(),evidence_refs=())
    response = replace(response,decision=replace(response.decision,decision_summary=marker,
        tool_claims=(ToolExecutionClaim(marker,'search_code','missing','executed'),)))
    events = list(runtime(FakeModel([response]),ToolPolicyGateway(db=db)).run(request))
    assert events[-1].payload['result']['response_validation_status'] == 'safe_fallback_delivered'
    assert 'INTERNAL_AUDIT_SECRET' not in json.dumps([e.payload for e in events])
    assert 'INTERNAL_AUDIT_SECRET' not in json.dumps([row.payload for row in db.query(CodeAgentTaskEvent).all()])


@pytest.mark.parametrize('status', ['safe_fallback_delivered', 'blocked'])
def test_delivery_replacement_never_earns_original_contract_pass(status):
    from app.evals.agent_e2e_grader import grade_case
    from test_agent_e2e_grader import case, trace
    original = trace()
    assert grade_case(case(),original).passed
    replaced = replace(original,event_records=({'event':'completed','payload':{
        'result':{'response_validation_status':status}}},))
    grade = grade_case(case(),replaced)
    assert not grade.passed and grade.task_success is False
    assert f'response_delivery_not_original:{status}' in grade.failures
    assert grade_case(case(),original).passed


@pytest.mark.parametrize('status,answer', [
    ('waiting_confirmation','本次运行已完成。'),
    ('failed','本次运行已完成。'),
    ('completed','本次运行已失败。'),
    ('completed','工具已成功执行。'),
])
def test_explicit_runtime_and_unnamed_execution_conflicts_are_blocked(status,answer):
    _, _, validate, _ = api()
    result = validate(answer,snapshot(status),(),audience=('tenant-a','task-1','session-1','alice'))
    assert result.status != 'passed' and result.text != answer


@pytest.mark.parametrize('field,value', [('status', []), ('tool_name',{}),('tool_call_id',123)])
def test_malformed_event_projection_fails_closed(field,value):
    _, _, _, fallback = api()
    result = fallback(snapshot(),(event(**{field:value}),),audience=('tenant-a','task-1','session-1','alice'))
    assert result.status == 'blocked' and '答复校验失败' in result.text
