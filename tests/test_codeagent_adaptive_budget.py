"""使用确定的服务商和工具边界替身，验证真实执行循环。"""
from dataclasses import replace

import pytest

from app.core.config import Settings
from app.services.codeagent_agent_runtime import AgentRuntime
from test_codeagent_dynamic_loop import REQUEST, RecordingGateway, finish, tool_call

pytestmark = pytest.mark.usefixtures('bound_test_runtime')


class ExploringModel:
    def __init__(self, force_tool=False):
        self.requests = []
        self.force_tool = force_tool

    def chat_with_tools(self, **kwargs):
        self.requests.append(kwargs)
        if kwargs['tools'] or self.force_tool:
            return tool_call(f'read-{len(self.requests)}', 'search_code',
                             {'query': f'candidate-{len(self.requests)}'})
        return finish(answer='Only observed evidence is available; further validation is needed.',
                      evidence_refs=('tool:read-1',))


class EvidenceGateway(RecordingGateway):
    def __init__(self, mode):
        super().__init__()
        self.mode = mode

    def execute(self, request):
        observation = super().execute(request)
        number = len(self.calls) if self.mode == 'new' else 1
        hits = [] if self.mode == 'empty' else [{'path': f'app/file{number}.py', 'content': 'source evidence'}]
        return replace(observation, result={'query': request.arguments['query'],
                       'summary': f'search {len(self.calls)} completed', 'hits': hits})


def adaptive_settings(**overrides):
    values = dict(codeagent_max_agent_turns=10, codeagent_agent_soft_turns=4,
                  codeagent_agent_turn_extension=2, codeagent_agent_no_progress_turns=3)
    values.update(overrides)
    return Settings(_env_file=None, **values)


def test_new_evidence_extends_soft_budget_but_never_hard_ceiling():
    model, gateway = ExploringModel(), EvidenceGateway('new')
    result = AgentRuntime(model=model, gateway=gateway, settings=adaptive_settings()).execute(REQUEST)
    assert result.stop_reason == 'completed'
    assert len(model.requests) == 9 and len(gateway.calls) == 8
    assert model.requests[3]['tools'] and model.requests[-1]['tools'] == []
    assert result.state['loop_budget']['finalization_reason'] == 'max_turns'


def test_default_hard_cap_reserves_round_100_for_truncation_recovery():
    model, gateway = ExploringModel(), EvidenceGateway('new')
    result = AgentRuntime(model=model, gateway=gateway, settings=Settings(_env_file=None)).execute(REQUEST)

    assert result.stop_reason == 'completed'
    assert len(model.requests) == 99 and len(gateway.calls) == 98
    assert model.requests[-1]['tools'] == []
    assert result.state['loop_budget']['finalization_reason'] == 'max_turns'


@pytest.mark.parametrize(('answer', 'stop_reason'), [
    ('现有证据不足以确认根因。', 'completed'),
    ('现有证据不足以确认根因。根因是索引损坏。', 'verification_failed'),
    ('We cannot confirm the root cause, which is a corrupt index.', 'verification_failed'),
])
def test_budget_finalization_accepts_uncertainty_without_accepting_unsupported_root_cause(answer, stop_reason):
    class LimitedEvidenceModel:
        def chat_with_tools(self, **kwargs):
            return finish(answer=answer, evidence_refs=())

    result = AgentRuntime(model=LimitedEvidenceModel(), gateway=EvidenceGateway('empty'), max_turns=1,
                          settings=adaptive_settings()).execute(REQUEST)
    assert result.stop_reason == stop_reason


@pytest.mark.parametrize('mode', ['empty', 'same'])
def test_different_search_arguments_and_summaries_do_not_fake_progress(mode):
    model, gateway = ExploringModel(), EvidenceGateway(mode)
    result = AgentRuntime(model=model, gateway=gateway,
                          settings=adaptive_settings(codeagent_agent_soft_turns=8)).execute(REQUEST)
    expected = 4 if mode == 'empty' else 5
    assert len(model.requests) == expected and len(gateway.calls) == expected - 1
    assert model.requests[-1]['tools'] == []
    assert result.state['loop_budget']['finalization_reason'] == 'no_progress'
    assert '新增证据' in result.final_report


def test_no_progress_finalization_cannot_execute_a_late_tool():
    model, gateway = ExploringModel(force_tool=True), EvidenceGateway('empty')
    result = AgentRuntime(model=model, gateway=gateway, settings=adaptive_settings()).execute(REQUEST)
    assert result.stop_reason == 'no_progress'
    assert len(model.requests) == 4 and len(gateway.calls) == 3


def test_explicit_small_hard_budget_keeps_existing_final_turn_contract():
    model, gateway = ExploringModel(), EvidenceGateway('new')
    result = AgentRuntime(model=model, gateway=gateway, settings=adaptive_settings(), max_turns=2).execute(REQUEST)
    assert result.stop_reason == 'completed'
    assert len(model.requests) == 2 and len(gateway.calls) == 1


def test_overlapping_source_ranges_count_only_new_lines_and_ignore_search_scores():
    from app.services.codeagent_loop_budget import evidence_fingerprints
    def lines(numbers):
        return {'status': 'succeeded', 'tool_name': 'view_source_code', 'result': {'file_path': 'app/main.py',
                'lines': [{'line_number': number, 'text': f'line {number}'} for number in numbers]}}
    assert len(evidence_fingerprints(lines([1, 2])) | evidence_fingerprints(lines([2, 3]))) == 3
    first = {'status': 'succeeded', 'tool_name': 'search_code', 'result': {'hits': [{'path': 'a.py', 'content': 'x', 'score': 1}]}}
    second = {'status': 'succeeded', 'tool_name': 'search_code', 'result': {'hits': [{'path': 'a.py', 'content': 'x', 'score': 2}]}}
    assert evidence_fingerprints(first) == evidence_fingerprints(second)


def test_soft_budget_without_new_evidence_can_end_before_no_progress_ceiling():
    model, gateway = ExploringModel(), EvidenceGateway('empty')
    result = AgentRuntime(model=model, gateway=gateway,
                          settings=adaptive_settings(codeagent_agent_soft_turns=2)).execute(REQUEST)
    assert len(model.requests) == 2 and len(gateway.calls) == 1
    assert result.state['loop_budget']['finalization_reason'] == 'soft_turn_limit'


def test_wrapped_empty_results_and_truncation_metadata_are_not_new_evidence():
    from app.services.codeagent_loop_budget import evidence_fingerprints
    for result in ({'status': 'success', 'summary': 'search completed', 'data': {'query': 'a', 'hits': []}},
                   {'status': 'success', 'result_truncated': True, 'original_bytes': 1000,
                    'pagination_ref': 'sha256:new-but-unseen-content', 'summary': 'truncated'}):
        assert evidence_fingerprints({'status': 'succeeded', 'tool_name': 'api_doc_search', 'result': result}) == set()


def test_stale_evidence_cannot_extend_budget_during_verifier_feedback_only_turns():
    class RepeatedUnverifiedAnswer:
        def __init__(self):
            self.requests = []
        def chat_with_tools(self, **kwargs):
            self.requests.append(kwargs)
            if len(self.requests) == 1:
                return tool_call('read-1', 'search_code', {'query': 'source'})
            return finish(answer='所有测试已通过', evidence_refs=('tool:read-1',))
    model = RepeatedUnverifiedAnswer()
    result = AgentRuntime(model=model, gateway=EvidenceGateway('new'),
                          settings=adaptive_settings(codeagent_max_agent_turns=24,
                              codeagent_agent_soft_turns=8, codeagent_agent_turn_extension=4)).execute(REQUEST)
    assert result.stop_reason == 'verifier_correction_exhausted'
    assert len(model.requests) == 3
    assert result.state['loop_budget']['finalization_reason'] is None


def test_tool_nested_model_calls_receive_same_task_budget():
    from app.services.model_governance import current_model_context
    contexts = []
    class NestedGateway(EvidenceGateway):
        def execute(self, request):
            contexts.append(current_model_context())
            return super().execute(request)
    model = ExploringModel()
    AgentRuntime(model=model, gateway=NestedGateway('new'), max_turns=2,
                 settings=adaptive_settings(model_task_token_budget=12345)).execute(REQUEST)
    assert len(contexts) == 1
    assert contexts[0].task_id == REQUEST.task_id and contexts[0].task_token_budget == 12345
