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
        previous = next(json.loads(m['content']) for m in reversed(messages)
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

