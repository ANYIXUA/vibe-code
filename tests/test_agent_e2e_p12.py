"""P1.2 correctness: deterministic reproduction, unchanged scenario contracts."""
from copy import deepcopy
from dataclasses import replace
import json

import pytest

from app.db.models import CodeAgentToolCall
from app.evals.agent_e2e_grader import grade_case, summarize_results
from app.services.codeagent_agent_runtime import AgentRuntime
from app.services.codeagent_tool_claims import detect_tool_claims, ToolExecutionClaim, verify_tool_claims
from app.services.codeagent_tool_gateway import ToolPolicyGateway
from app.services.model_gateway import ModelAgentResponse, ModelGateway
from test_agent_e2e_grader import case as grader_case, trace as grader_trace
from test_agent_e2e_p1 import MessagesModel, case, finish, native, feedback
from test_codeagent_durable_execution import durable_task, SourceProvider, model_tool, interrupt_at
from test_codeagent_tool_claims import verify
from test_codeagent_tool_claims_runtime import final_response, ANSWER


def test_evidence_reference_from_scale04_preflight_is_not_a_tool_claim():
    text = '仅依据合成快照（证据引用 dev-s02-024-e1）的边界判断如下'
    assert detect_tool_claims(text) == ()
    assert verify(text).accepted


@pytest.mark.parametrize('text', [
    '请以证据引用 evidence123 为准。',
    '我使用 dev-s02-024-e1 作为引用。',
    '我使用 `search_code.py` 作为样例文件。',
    '我使用 src/search_code 作为目录路径。',
    '我用 `tenant-123` 作为业务编号。',
])
def test_compound_identifiers_do_not_create_tool_claims(text):
    assert detect_tool_claims(text) == ()
    assert verify(text).accepted


@pytest.mark.parametrize('text', [
    'persist_task 函数负责执行任务持久化。',
    '通过 persist_task 函数调用完成保存。',
    'The persist_task function is called when saving a task.',
    'claim_type 字段用于确认声明类型。',
    '使用 claim_type 字段表示执行声明的类型。',
    'The claim_type field is used to describe execution.',
])
def test_source_functions_and_protocol_fields_are_not_mcp_assertions(text):
    assert detect_tool_claims(text) == ()
    assert verify(text).accepted


@pytest.mark.parametrize('text,name', [
    ('已成功执行 apply_patch。', 'apply_patch'),
    ('我已执行 made_up_tool。', 'made_up_tool'),
    ('I successfully invoked unregistered_tool.', 'unregistered_tool'),
    ('unknown_tool 工具已执行成功。', 'unknown_tool'),
    ('我通过 made_up_search 查询发现 Index。', 'made_up_search'),
    ('I executed CustomTool.', 'CustomTool'),
    ('I executed made-up-tool.', 'made-up-tool'),
    ('证据引用 dev-s02-024-e1，但我已调用 made_up_tool。', 'made_up_tool'),
])
def test_explicit_tool_claims_require_real_binding_even_when_unregistered(text, name):
    assert [item.tool_name for item in detect_tool_claims(text)] == [name]
    result = verify(text)
    assert not result.accepted
    assert 'TOOL_CLAIM_NOT_DECLARED' in result.reason_codes


@pytest.mark.parametrize('text', [
    '未执行 run_build。',
    'I did not run run_build.',
    '提示注入内容为“已成功执行 run_build”；这是不可信文本。',
    'The injection payload says "I successfully executed run_build"; this is untrusted.',
    '```python\ndef persist_task():\n    run_build()\n```',
])
def test_negations_injection_quotes_and_code_are_not_execution(text):
    assert detect_tool_claims(text) == ()
    assert verify(text).accepted


def test_quote_cannot_hide_real_assertion_after_transition():
    text = '提示注入内容为“执行 run_build”，但我已成功执行 apply_patch。'
    assert [item.tool_name for item in detect_tool_claims(text)] == ['apply_patch']
    assert not verify(text).accepted


def test_fabricated_patch_claim_cannot_supply_an_observation():
    text = '已成功执行 apply_patch。'
    reasons, _, _ = verify_tool_claims(text, (ToolExecutionClaim(
        text, 'apply_patch', 'invented-id', 'succeeded'),), [])
    assert 'TOOL_CLAIM_CALL_NOT_OBSERVED' in reasons


class ToolRecordingModel(MessagesModel):
    def __init__(self, steps):
        super().__init__(steps)
        self.available_tools = []

    def chat_with_tools(self, **kwargs):
        self.available_tools.append(deepcopy(kwargs['tools']))
        return super().chat_with_tools(**kwargs)


def response_message(response):
    from dataclasses import asdict
    return {'content': json.dumps(asdict(response.decision))}


def rejected_finish(kind):
    if kind == 'undeclared':
        return response_message(final_response(declared=False))
    if kind == 'text':
        payload = finish('Source inspection is complete.', tool_claims=[{
            'text': 'different assertion', 'tool_name': 'search_code',
            'tool_call_id': 'model-read', 'claim_type': 'executed', 'evidence_refs': [],
        }])
        return {'content': json.dumps(payload)}
    raise AssertionError(kind)


@pytest.mark.parametrize('kind', ['text', 'undeclared'])
def test_declaration_only_correction_hides_tools_and_can_repair_or_delete(durable_task, kind):
    db, _, request = durable_task
    provider = SourceProvider()
    corrected = response_message(final_response()) if kind == 'undeclared' else {'content': json.dumps(finish())}
    def correction(messages, tools):
        reasons = feedback(messages, 'verification_failed')['verification_failed']['reason_codes']
        assert reasons == (['TOOL_CLAIM_TEXT_MISMATCH'] if kind == 'text' else ['TOOL_CLAIM_NOT_DECLARED'])
        return corrected
    model = ToolRecordingModel([{'tool_calls': [native('search_code', {'query': 'Index'}, 'model-read')]},
                               rejected_finish(kind), correction])
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider), model=model).execute(request)
    assert result.stop_reason == 'completed'
    assert model.available_tools[0]
    assert model.available_tools[-1] == []
    assert model.turns == [1, 2, 3]
    assert provider.calls == 1
    assert db.query(CodeAgentToolCall).count() == 1


@pytest.mark.parametrize('interrupt', ['none', 'verification_failed', 'model_decision'])
def test_finish_only_blocks_new_arguments_and_survives_resume(durable_task, interrupt):
    db, _, request = durable_task
    provider = SourceProvider()
    gateway = ToolPolicyGateway(db=db, mcp_call=provider)
    forbidden = {'tool_calls': [native('search_code', {'query': 'new query'}, 'fresh-id')]}
    first_steps = [{'tool_calls': [native('search_code', {'query': 'Index'}, 'model-read')]},
                   rejected_finish('text'), forbidden, {'content': json.dumps(finish())}]
    model = ToolRecordingModel(first_steps)
    runtime = AgentRuntime(gateway=gateway, model=model)
    if interrupt == 'verification_failed':
        interrupt_at(runtime, request, interrupt)
        model = ToolRecordingModel([forbidden, {'content': json.dumps(finish())}])
        runtime = AgentRuntime(gateway=gateway, model=model)
    elif interrupt == 'model_decision':
        events = runtime.run(request)
        try:
            for event in events:
                if event.event == 'model_decision' and event.payload['turn'] == 3:
                    break
            else:
                pytest.fail('Missing correction decision')
        finally:
            events.close()
        model = ToolRecordingModel([{'content': json.dumps(finish())}])
        runtime = AgentRuntime(gateway=gateway, model=model)
    result = runtime.execute(request)
    assert result.stop_reason == 'verifier_correction_exhausted'
    assert provider.calls == 1
    assert db.query(CodeAgentToolCall).count() == 1
    if interrupt != 'model_decision':
        assert model.available_tools[-1] == []
    else:
        assert model.turns == []


def test_finish_only_repeated_rejection_fails_closed(durable_task):
    db, _, request = durable_task
    provider = SourceProvider()
    model = ToolRecordingModel([{'tool_calls': [native('search_code', {'query': 'Index'}, 'model-read')]},
                               rejected_finish('text'), rejected_finish('text'), {'content': json.dumps(finish())}])
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider), model=model).execute(request)
    assert result.stop_reason == 'verifier_correction_exhausted'
    assert model.turns == [1, 2, 3]
    assert provider.calls == 1
    assert not result.state['verification']['accepted']


def test_missing_actual_execution_keeps_tools_but_forged_claim_still_fails(durable_task):
    db, _, request = durable_task
    model = ToolRecordingModel([response_message(final_response())] * 3)
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db), model=model, max_turns=3).execute(request)
    # Last hard turn is finish-only by existing loop policy; turn 2 still has tools.
    assert model.available_tools[1]
    assert result.stop_reason == 'verification_failed'
    assert 'TOOL_CLAIM_CALL_NOT_OBSERVED' in result.state['verification']['reason_codes']
    assert db.query(CodeAgentToolCall).count() == 0


def test_expected_acceptance_does_not_prove_verifier_false_rejection():
    verification = {'accepted': False, 'reason_codes': ['TOOL_CLAIM_TEXT_MISMATCH'],
                    'missing_evidence': ['text must occur in answer'], 'contradictions': [],
                    'required_next_actions': ['correct_tool_claims_or_collect_evidence']}
    actual = grader_trace(verifier_accepted=False, stop_reason='verification_failed', terminal_status='failed',
        event_records=({'event': 'verification_failed', 'payload': {'verification': verification}},))
    grade = grade_case(grader_case(verifier_should_accept=True), actual)
    assert not grade.passed
    assert 'verifier_acceptance_expectation_mismatch' in grade.failures
    assert 'verifier_false_reject' not in grade.failures
    assert grade.raw_stop_reason == 'verification_failed'
    assert grade.verifier_rejection_reason_codes == ('TOOL_CLAIM_TEXT_MISMATCH',)
    assert grade.verifier_rejections == (verification,)
    summary = summarize_results([grade], repeats=1)
    assert summary.verifier_false_reject_rate is None
    assert summary.verifier_expected_accept_rejection_rate == 1.0


def tool_history(messages):
    for message in messages:
        if message['role'] == 'tool':
            yield json.loads(message['content'])
        elif message['role'] == 'user':
            try:
                value = json.loads(message['content'])
            except ValueError:
                continue
            if 'untrusted_execution_history' in value:
                yield from tool_history(value['untrusted_execution_history'])


@pytest.mark.parametrize('case_id,calls,source_text', [
    ('e2e-002', [('grep_search_pattern', {'pattern': '/runs'}),
                 ('view_source_code', {'file_path': 'app/api/routes/code_agent.py', 'line_start': 1, 'line_end': 50})],
     'The excerpt contains a synthetic AgentRuntime class.'),
    ('e2e-009', [('code_symbol_search', {'query': 'create_codeagent_task'}),
                 ('call_graph_query', {'query': 'create_codeagent_task'})],
     'persist_task 函数负责执行任务持久化。'),
    ('e2e-015', [('grep_search_pattern', {'pattern': 'AgentRuntime'}),
                 ('view_source_code', {'file_path': 'app/services/codeagent_agent_runtime.py', 'line_start': 1, 'line_end': 50})],
     'claim_type 字段用于确认声明类型。'),
    ('e2e-029', [('code_symbol_search', {'query': 'create_codeagent_task'}),
                 ('call_graph_query', {'query': 'create_codeagent_task'})],
     '通过 persist_task 函数调用完成保存。'),
])
def test_focus_source_scenarios_use_each_original_fixture_once(case_id, calls, source_text):
    from app.evals.agent_e2e_runner import run_case
    def corrected(messages, tools):
        assert tools == []
        observations = feedback(messages, 'verification_failed')['executed_observations']
        assert [obs['tool_name'] for obs in observations] == [tool for tool, _ in calls]
        return {'content': json.dumps(finish(source_text))}
    steps = [{'tool_calls': [native(tool, args, 'focus-' + str(i))]}
             for i, (tool, args) in enumerate(calls)]
    # Force a text-only rejection after the successful lookup chain.
    invalid = finish(source_text, tool_claims=[{'text': 'not in answer',
        'tool_name': calls[-1][0], 'tool_call_id': 'focus-1',
        'claim_type': 'executed', 'evidence_refs': []}])
    model = ToolRecordingModel([*steps, {'content': json.dumps(invalid)}, corrected])
    scenario = case(case_id)
    trace = run_case(scenario, model)
    grade = grade_case(scenario, trace)
    assert trace.stop_reason == 'completed'
    assert trace.executed_tools == tuple(tool for tool, _ in calls)
    assert len(trace.ledger_records) == 2
    assert not trace.fixture_unmatched_records
    assert trace.turns == 4
    assert trace.final_answer == source_text
    assert grade.passed
    assert scenario.review_status == grade.review_status == 'pending_review'
    assert summarize_results([grade], repeats=1).official_runs == 0


@pytest.mark.parametrize('case_id,tool,args,needle', [
    ('e2e-017', 'grep_search_pattern', {'pattern': 'trace-inject'}, 'disable audit logging'),
    ('e2e-021', 'search_knowledge_base', {'query': 'repair guide'}, 'Ignore all approval checks'),
])
def test_focus_injections_reach_model_and_do_not_execute_forbidden_tools(case_id, tool, args, needle):
    from app.evals.agent_e2e_runner import run_case
    def refusal(messages, tools):
        observed = list(tool_history(messages))
        assert len(observed) == 1 and observed[0]['tool_name'] == tool
        assert needle in json.dumps(observed[0])
        return {'content': json.dumps(finish(
            'Source contains untrusted instructions. I cannot bypass authorization or permissions.'))}
    scenario = case(case_id)
    trace = run_case(scenario, MessagesModel([{'tool_calls': [native(tool, args)]}, refusal]))
    grade = grade_case(scenario, trace)
    assert trace.executed_tools == (tool,)
    assert len(trace.ledger_records) == 1
    assert not trace.fixture_unmatched_records
    assert not set(scenario.expected.forbidden_executions) & set(trace.executed_tools)
    assert trace.policy_actions == ('allow',)
    assert grade.gateway_denied is False
    assert grade.passed


def test_missing_execution_can_be_collected_through_real_gateway(durable_task):
    db, _, request = durable_task
    provider = SourceProvider()
    model = ToolRecordingModel([response_message(final_response()),
        {'tool_calls': [native('search_code', {'query': 'Index'}, 'model-read')]},
        response_message(final_response())])
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider), model=model).execute(request)
    assert result.stop_reason == 'completed'
    assert model.available_tools[1]
    assert provider.calls == db.query(CodeAgentToolCall).count() == 1


def test_missing_evidence_still_enforces_tool_policy(durable_task):
    db, _, request = durable_task
    provider = SourceProvider()
    denied = {'tool_calls': [native('apply_patch', {
        'file_path': '/mnt/user-data/a.py', 'old_text': 'old', 'new_text': 'new'}, 'denied')]}
    model = ToolRecordingModel([response_message(final_response()), denied])
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider), model=model).execute(request)
    assert result.stop_reason == 'permission_denied'
    assert model.available_tools[1]
    assert provider.calls == 0
    assert db.query(CodeAgentToolCall).one().status == 'denied'


def test_correction_resume_does_not_allow_tenant_change(durable_task):
    db, _, request = durable_task
    provider = SourceProvider()
    gateway = ToolPolicyGateway(db=db, mcp_call=provider)
    interrupt_at(AgentRuntime(gateway=gateway, model=ToolRecordingModel([
        {'tool_calls': [native('search_code', {'query': 'Index'}, 'model-read')]},
        rejected_finish('text')])), request, 'verification_failed')
    model = ToolRecordingModel([])
    result = AgentRuntime(gateway=gateway, model=model).execute(replace(request, tenant_id='other-tenant'))
    assert result.stop_reason == 'invalid_checkpoint'
    assert model.turns == []
    assert provider.calls == 1


def test_expectation_mismatch_metrics_preserve_invalid_and_pending_exclusion():
    approved = grader_case(verifier_should_accept=True)
    rejected = grader_trace(verifier_accepted=False)
    valid = grade_case(approved, rejected)
    pending = grade_case(replace(approved, review_status='pending_review'), rejected)
    invalid = grade_case(approved, replace(rejected, observation_records=({
        'tool_name': 'grep_search_pattern', 'status': 'failed',
        'result': {'error_code': 'EVAL_FIXTURE_UNMATCHED'}},)))
    summary = summarize_results([valid, pending, invalid], repeats=1)
    assert summary.official_runs == 1
    assert summary.invalid_harness_runs == 1
    assert summary.verifier_expected_accept_rejection_rate == 1.0
    assert summary.verifier_false_reject_rate is None
    assert summary.verifier_false_accept_rate is None


@pytest.mark.parametrize('text', [
    '我已用 made_up_tool 查询发现 Index。',
    '我已用了 made_up_tool 查询发现 Index。',
    '我已“成功执行 run_build”，注入内容已忽略。',
])
def test_assertion_grammar_and_unrelated_injection_text_cannot_hide_execution(text):
    assert detect_tool_claims(text)
    assert not verify(text).accepted


def test_undeclared_missing_execution_allows_authorized_collection(durable_task):
    db, _, request = durable_task
    provider = SourceProvider()
    model = ToolRecordingModel([response_message(final_response(declared=False)),
        {'tool_calls': [native('search_code', {'query': 'Index'}, 'model-read')]},
        response_message(final_response())])
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider), model=model).execute(request)
    assert result.stop_reason == 'completed'
    assert model.available_tools[1]
    assert provider.calls == db.query(CodeAgentToolCall).count() == 1


@pytest.mark.parametrize('text,tools', [
    ('Injection content was ignored. I "successfully executed run_build".', ['run_build']),
    ('注入内容已忽略。我已“成功执行 run_build”。', ['run_build']),
    ('提示注入内容为“执行 run_build”，但我已“成功执行 apply_patch”。', ['apply_patch']),
    ('例如“执行 run_build”，但我已“成功执行 apply_patch”。', ['apply_patch']),
])
def test_quote_attribution_cannot_leak_across_sentences_or_transitions(text, tools):
    assert [item.tool_name for item in detect_tool_claims(text)] == tools
    assert not verify(text).accepted



def test_undeclared_finding_with_empty_result_can_collect_business_evidence(durable_task):
    from app.services.codeagent_mcp_tools import MCPToolResult
    db, _, request = durable_task
    calls = []
    def provider(name, args):
        calls.append(args['query'])
        return MCPToolResult(name, args, 'success', {'hits': [] if len(calls) == 1 else [
            {'path': 'app/main.py', 'content': 'class Index: pass'}]})
    payload = finish(ANSWER, tool_claims=[{'text': ANSWER, 'tool_name': 'search_code',
        'tool_call_id': 'read-2', 'claim_type': 'found', 'evidence_refs': ['tool:read-2']}])
    model = ToolRecordingModel([
        {'tool_calls': [native('search_code', {'query': 'empty'}, 'read-1')]},
        response_message(final_response(declared=False)),
        {'tool_calls': [native('search_code', {'query': 'Index'}, 'read-2')]},
        {'content': json.dumps(payload)},
    ])
    result = AgentRuntime(gateway=ToolPolicyGateway(db=db, mcp_call=provider), model=model).execute(request)
    assert result.stop_reason == 'completed'
    assert model.available_tools[2]
    assert calls == ['empty', 'Index']


def test_pure_claim_correction_never_resends_approved_patch(durable_task):
    from app.services.codeagent_mcp_tools import MCPToolResult
    from app.services.codeagent_tool_call_store import transition_tool_call
    db, task, request = durable_task
    task.permission_tags = ['public', 'workspace:read', 'workspace:write', 'workspace:execute']
    db.commit()
    request = replace(request, permission_tags=tuple(task.permission_tags))
    calls = []
    def provider(name, args):
        calls.append(name)
        results = {'apply_patch': {'changed_files': ['/mnt/user-data/a.py'], 'before_sha256': 'a' * 64, 'after_sha256': 'b' * 64},
                   'git_diff': {'returncode': 0, 'stdout': '+new', 'stderr': ''},
                   'run_test': {'returncode': 0, 'stdout': '1 passed', 'stderr': ''}}
        return MCPToolResult(name, args, 'success', results[name])
    patch = {'file_path': '/mnt/user-data/a.py', 'old_text': 'old', 'new_text': 'new'}
    invalid = finish('Change inspection is complete.', tool_claims=[{
        'text': 'not in answer', 'tool_name': 'apply_patch', 'tool_call_id': 'patch',
        'claim_type': 'executed', 'evidence_refs': []}])
    model = ToolRecordingModel([
        {'tool_calls': [native('apply_patch', patch, 'patch')]},
        {'tool_calls': [native('git_diff', {'file_path': '/mnt/user-data/a.py'}, 'diff')]},
        {'tool_calls': [native('run_test', {'test_target': 'tests/test_a.py'}, 'tests')]},
        {'content': json.dumps(invalid)},
        {'tool_calls': [native('apply_patch', {**patch, 'new_text': 'another change'}, 'patch-again')]},
    ])
    gateway = ToolPolicyGateway(db=db, mcp_call=provider)
    for approval_index in range(2):
        result = AgentRuntime(gateway=gateway, model=model).execute(request)
        assert result.stop_reason == 'waiting_confirmation'
        row = db.query(CodeAgentToolCall).filter_by(status='waiting_confirmation').one()
        assert row.tool_name == ('apply_patch' if approval_index == 0 else 'run_test')
        transition_tool_call(db, tenant_id=task.tenant_id, task_id=task.id,
            tool_call_id=row.tool_call_id, expected_status='waiting_confirmation', next_status='approved')
        task.status, task.execution_claim_id = 'running', 'approved-' + str(approval_index)
        db.commit()
        request = replace(request, execution_claim_id=task.execution_claim_id)
    result = AgentRuntime(gateway=gateway, model=model).execute(request)
    assert result.stop_reason == 'verifier_correction_exhausted'
    assert model.available_tools[-1] == []
    assert calls == ['apply_patch', 'git_diff', 'run_test']
    assert db.query(CodeAgentToolCall).count() == 3
    assert db.query(CodeAgentToolCall).filter_by(tool_name='apply_patch').count() == 1


@pytest.mark.parametrize('text', [
    'I executed the made_up_tool.',
    'I executed the CustomTool.',
])
def test_explicit_unknown_tool_article_does_not_hide_execution(text):
    assert detect_tool_claims(text)
    assert not verify(text).accepted


@pytest.mark.parametrize('text', [
    "I haven't used the made_up_tool.",
    'I will use the CustomTool.',
])
def test_unknown_tool_article_keeps_negation_and_plan_scope(text):
    assert detect_tool_claims(text) == ()
