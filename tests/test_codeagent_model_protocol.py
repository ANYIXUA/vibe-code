from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import replace

import pytest

from app.services.model_gateway import ModelGateway, ModelAgentResponse
from app.services.model_errors import ModelOutputTruncated
from app.services.model_governance import current_model_context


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


from test_codeagent_durable_execution import durable_task, SourceProvider, interrupt_at
from app.services.codeagent_agent_runtime import AgentRuntime
from app.services.codeagent_tool_gateway import ToolPolicyGateway


@pytest.mark.parametrize(("close_at", "soft_turns", "max_turns", "resume"), [
    (2, 3, 3, False),
    (8, 8, 12, True),
])
def test_finalization_truncation_summarizes_existing_results(durable_task, close_at, soft_turns, max_turns, resume):
    from app.core.config import Settings

    db, _, request = durable_task
    provider = SourceProvider()
    gateway = ToolPolicyGateway(db=db, mcp_call=provider)
    settings = Settings(_env_file=None, codeagent_agent_soft_turns=soft_turns,
                        codeagent_agent_turn_extension=1, codeagent_agent_no_progress_turns=8)
    answer = "现有结果只支持继续核查。"
    calls = []

    def truncate(messages, tools):
        calls.append(tools)
        raise ModelOutputTruncated()

    def summarize(messages, tools):
        assert not tools
        projected = json.dumps(messages, ensure_ascii=False)
        assert "Index is defined in app/main.py" in projected
        assert "source-1" in projected
        assert feedback(messages, "model_protocol_correction")["protocol_error_code"] == "output_truncated"
        return {"content": answer}

    steps = [{"tool_calls": [native("search_code", {"query": f"Index {turn}"}, f"source-{turn}")]}
             for turn in range(1, close_at)]
    steps.append(truncate)
    first = MessagesModel(steps if resume else [*steps, summarize])
    runtime = AgentRuntime(gateway=gateway, model=first, max_turns=max_turns, settings=settings)
    if resume:
        interrupt_at(runtime, request, "model_output_rejected")
        assert first.turns == list(range(1, close_at + 1))
        second = MessagesModel([summarize])
        result = AgentRuntime(gateway=gateway, model=second, max_turns=max_turns, settings=settings).execute(request)
        assert second.turns == [close_at + 1]
    else:
        result = runtime.execute(request)
        assert first.turns == [1, 2, 3]
    assert not calls[0]
    assert result.stop_reason == "completed"
    assert result.final_report.startswith(answer)
    assert len(result.state["tool_results"]) == close_at - 1
    assert provider.calls == close_at - 1


def test_truncation_with_no_task_time_left_does_not_call_model_again(durable_task):
    db, _, request = durable_task
    now = 0

    def truncate(messages, tools):
        nonlocal now
        now = 10
        raise ModelOutputTruncated(visible_draft="Unfinished draft")

    model = MessagesModel([truncate])
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db), model=model, max_turns=3,
                          total_timeout_seconds=10, clock=lambda: now).execute(request)
    assert result.stop_reason == "model_output_truncated"
    assert model.turns == [1]
    assert not result.final_report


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


def test_separate_protocol_errors_can_be_corrected_after_a_valid_tool_turn(durable_task):
    db, _, request = durable_task
    bad = {"content": json.dumps(finish(turn_limit=8))}
    model = MessagesModel([
        bad,
        {"tool_calls": [native("search_code", {"query": "Index"}, "source-1")]},
        bad,
        {"content": json.dumps(finish())},
    ])
    provider = SourceProvider()

    result = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider), model=model).execute(request)

    assert result.stop_reason == "completed"
    assert model.turns == [1, 2, 3, 4]
    assert provider.calls == 1


def test_protocol_feedback_reports_safe_specific_error_without_echoing_model_fields(durable_task):
    db, task, request = durable_task
    private_field = "private_key_must_not_be_exposed"
    model = MessagesModel([
        {"content": json.dumps(finish(**{private_field: "secret-value"}))},
        {"content": json.dumps(finish())},
    ])

    events = list(AgentRuntime(gateway=ToolPolicyGateway(db=db), model=model).run(request))

    rejection = next(event for event in events if event.event == "model_output_rejected")
    assert rejection.payload["protocol_error_code"] == "unexpected_decision_fields"
    correction = feedback(model.inputs[1], "model_protocol_correction")
    assert correction["protocol_error_code"] == "unexpected_decision_fields"
    assert private_field not in json.dumps(rejection.payload)
    assert private_field not in json.dumps(correction)
    assert task.status == "completed"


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


def missing_execution_finish(tool):
    text = 'Executed ' + tool + '.'
    return finish(text, tool_claims=[{'text': text, 'tool_name': tool,
        'tool_call_id': 'unobserved-call', 'claim_type': 'executed', 'evidence_refs': []}])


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
    assert second.stop_reason == 'completed'
    assert 'Unable to verify the change; checks are missing.' in second.final_report
    assert '尚未核验修改差异' in second.final_report
    assert provider.effects == 1
    assert db.query(CodeAgentToolCall).count() == 1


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
