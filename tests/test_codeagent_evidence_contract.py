"""证据契约、未知结构、增量状态和恢复关联的回归测试。"""
import logging

import pytest

from app.services.codeagent_loop_budget import LoopPolicy, assess_turn, evidence_fingerprints


def observation(result, *, tool='search_code', turn=1, **extra):
    return dict(status='succeeded', tool_name=tool, result=result, turn=turn, **extra)


def test_unknown_tool_cannot_buy_progress_with_arbitrary_keys(caplog):
    with caplog.at_level(logging.WARNING):
        assert evidence_fingerprints(observation({'nonce': 'new'}, tool='unknown')) == set()
    assert 'unknown_contract' in caplog.text


def test_malformed_collection_is_observable_and_cannot_use_sibling_nonce(caplog):
    with caplog.at_level(logging.WARNING):
        assert evidence_fingerprints(observation({'hits': 'wrong', 'nonce': 'new'})) == set()
    assert 'invalid_shape' in caplog.text


def test_metadata_only_retrieval_hit_is_not_evidence():
    assert evidence_fingerprints(observation({'hits': [{'score': 1, 'summary': 'new'}]})) == set()


def test_sql_business_fields_named_like_metadata_are_preserved():
    first = observation({'data': {'columns': ['status', 'score'], 'rows': [{'status': 'open', 'score': 1}]}}, tool='readonly_sql_query')
    second = observation({'data': {'columns': ['status', 'score'], 'rows': [{'status': 'closed', 'score': 1}]}}, tool='readonly_sql_query')
    assert evidence_fingerprints(first)
    assert evidence_fingerprints(first) != evidence_fingerprints(second)


def test_all_declared_graph_branches_contribute():
    first = observation({'graph': {'nodes': [], 'edges': [{'source': 'a', 'target': 'b'}]}}, tool='call_graph_query')
    second = observation({'graph': {'nodes': [], 'edges': [{'source': 'a', 'target': 'c'}]}}, tool='call_graph_query')
    assert evidence_fingerprints(first) != evidence_fingerprints(second)


def test_non_json_or_too_deep_evidence_fails_closed(caplog):
    nested = {'status': 'open'}
    for _ in range(100):
        nested = {'nested': nested}
    for row in ({'value': object()}, {'value': float('nan')}, nested):
        with caplog.at_level(logging.WARNING):
            assert evidence_fingerprints(observation({'data': {'columns': ['value'], 'rows': [row]}}, tool='readonly_sql_query')) == set()
    assert 'invalid_payload' in caplog.text


def test_stall_counts_completed_turns_not_observations():
    observations = [observation({'hits': []}, turn=1) for _ in range(4)]
    status = assess_turn(LoopPolicy(10, 8, 2, 3), 2, observations, [])
    assert status['no_progress_count'] == 1
    assert status['finalization_reason'] is None


def test_legacy_observation_without_identity_cannot_get_recent_turn_by_position():
    old = observation({'hits': [{'path': 'a', 'content': 'source'}]})
    old.pop('turn')
    status = assess_turn(LoopPolicy(10, 4, 2, 3), 4, [old], [{'action': 'call_tool', 'turn': 3}])
    assert status['last_progress_turn'] == 0
    assert status['finalization_reason'] == 'soft_turn_limit'


def test_legacy_observation_is_matched_by_call_identity():
    old = observation({'hits': [{'path': 'a', 'content': 'source'}]}, model_tool_call_id='call-a')
    old.pop('turn')
    status = assess_turn(LoopPolicy(10, 4, 2, 3), 4, [old], [
        {'action': 'call_tool', 'turn': 1, 'model_tool_call_id': 'other'},
        {'action': 'call_tool', 'turn': 3, 'model_tool_call_id': 'call-a'},
    ])
    assert status['last_progress_turn'] == 3


def test_incremental_assessor_does_not_rehash_old_results(monkeypatch):
    import app.services.codeagent_loop_budget as budget
    assessor = budget.LoopProgress()
    calls = []
    original = budget.evidence_fingerprints
    def counted(item):
        calls.append(item)
        return original(item)
    monkeypatch.setattr(budget, 'evidence_fingerprints', counted)
    items = []
    for turn in range(1, 8):
        items.append(observation({'hits': [{'path': str(turn), 'content': 'source'}]}, turn=turn))
        status = assess_turn(LoopPolicy(10, 4, 2, 3), turn + 1, items, [], progress=assessor)
    assert len(calls) == 7
    assert status['evidence_count'] == 7
    rebuilt = assess_turn(LoopPolicy(10, 4, 2, 3), 8, items, [])
    assert status == rebuilt


def test_deepresearch_uses_reader_claim_and_citation_not_retrieval_hit_shape():
    result = {'research_evidence': [{'claim': 'source fact', 'citation': 'a.py:1',
                                   'source_type': 'code', 'confidence': 0.8, 'supports_query': True}]}
    first = evidence_fingerprints(observation(result, tool='deepresearch_retrieval'))
    assert len(first) == 1
    result['research_evidence'][0]['confidence'] = 0.9
    assert evidence_fingerprints(observation(result, tool='deepresearch_retrieval')) == first


@pytest.mark.parametrize('tool', ['git_diff', 'run_test', 'run_build'])
def test_sandbox_command_contract_uses_actual_returncode_shape(tool):
    result = {'returncode': 0, 'stdout': 'verified output', 'stderr': '', 'duration_ms': 10}
    first = evidence_fingerprints(observation(result, tool=tool))
    assert first
    result['duration_ms'] = 999
    assert evidence_fingerprints(observation(result, tool=tool)) == first
    result['stdout'] = 'different output'
    assert evidence_fingerprints(observation(result, tool=tool)) != first


@pytest.mark.parametrize('hit', [{'path': {'nonce': 'a'}, 'content': 'x'},
                               {'path': 'a', 'content': ['x']}, {'path': 'a', 'content': 'x', 'line_start': True}])
def test_retrieval_schema_rejects_wrong_field_types(hit, caplog):
    with caplog.at_level(logging.WARNING):
        assert evidence_fingerprints(observation({'hits': [hit]})) == set()
    assert 'invalid_shape' in caplog.text


def test_new_tool_can_bind_custom_contract_without_changing_extractor(monkeypatch):
    from app.services.codeagent_evidence import EvidenceContract, EvidenceSelector
    from app.services.codeagent_mcp_tools import MCPToolDefinition, MCP_TOOL_DEFINITIONS
    contract = EvidenceContract('custom-v1', (
        EvidenceSelector(('data', 'entities'), fields=('status', 'score'), required=('status',)),
        EvidenceSelector(('siblings',), fields=('message',), required=('message',)),
    ))
    monkeypatch.setattr('app.services.codeagent_mcp_tools.MCP_TOOL_DEFINITIONS', [
        *MCP_TOOL_DEFINITIONS, MCPToolDefinition('renamed_tool', 'custom', {}, evidence_contract=contract),
    ])
    result = {'data': {'entities': [{'status': 'open', 'score': 1}]}, 'siblings': [{'message': 'fact'}]}
    first = evidence_fingerprints(observation(result, tool='renamed_tool'))
    assert len(first) == 2
    result['data']['entities'][0]['status'] = 'closed'
    second = evidence_fingerprints(observation(result, tool='renamed_tool'))
    assert len(first & second) == 1


def test_all_builtin_tools_declare_contracts_and_private_contracts_are_not_published():
    from app.services.codeagent_mcp_tools import list_mcp_tools, mcp_tool_definitions_as_dicts
    assert all(tool.evidence_contract is not None for tool in list_mcp_tools())
    assert all('evidence_contract' not in tool for tool in mcp_tool_definitions_as_dicts())


def test_same_turn_empty_then_new_evidence_is_one_progress_turn():
    items = [observation({'hits': []}), observation({'hits': [{'path': 'a', 'content': 'x'}]})]
    status = assess_turn(LoopPolicy(10, 8, 2, 3), 2, items, [])
    assert status['no_progress_count'] == 0
    assert status['last_progress_turn'] == 1


def test_waiting_observations_do_not_count_as_completed_turns():
    item = observation({'hits': []})
    item['status'] = 'waiting_confirmation'
    status = assess_turn(LoopPolicy(10, 8, 2, 3), 2, [item], [])
    assert status['no_progress_count'] == 0


def test_source_line_requires_file_context_and_rejects_nested_wrapper(caplog):
    for result in ({'lines': [{'line_number': 1, 'text': 'x'}]},
                   {'data': {'data': {'hits': [{'path': 'a', 'content': 'x'}]}}}):
        with caplog.at_level(logging.WARNING):
            assert evidence_fingerprints(observation(result, tool='view_source_code')) == set()
    assert 'invalid_shape' in caplog.text


def test_empty_evidence_has_metric_and_log_without_payload(caplog):
    from prometheus_client import REGISTRY
    labels = {'tool_name': 'search_code', 'reason': 'empty'}
    before = REGISTRY.get_sample_value('codeagent_evidence_extractions_total', labels) or 0
    with caplog.at_level(logging.DEBUG, logger='app.services.codeagent_evidence'):
        assert evidence_fingerprints(observation({'hits': [], 'query': 'private-query-value'})) == set()
    after = REGISTRY.get_sample_value('codeagent_evidence_extractions_total', labels)
    assert after == before + 1
    assert 'empty' in caplog.text
    assert 'private-query-value' not in caplog.text


def test_unknown_tool_names_share_bounded_metric_labels(caplog):
    from prometheus_client import REGISTRY
    labels = {'tool_name': '__unknown__', 'reason': 'unknown_contract'}
    before = REGISTRY.get_sample_value('codeagent_evidence_extractions_total', labels) or 0
    for tool in ('user-supplied-name-a', 'user-supplied-name-b'):
        assert evidence_fingerprints(observation({'nonce': tool}, tool=tool)) == set()
        assert tool not in caplog.text
        assert REGISTRY.get_sample_value('codeagent_evidence_extractions_total',
                                         {'tool_name': tool, 'reason': 'unknown_contract'}) is None
    assert REGISTRY.get_sample_value('codeagent_evidence_extractions_total', labels) == before + 2


@pytest.mark.parametrize('shape', ['cycle', 'non_string_key', 'large', 'many_nodes'])
def test_payload_resource_limits_are_observable(shape, caplog):
    result = {'hits': [{'path': 'a', 'content': 'source'}]}
    if shape == 'cycle':
        result['cycle'] = result
    elif shape == 'non_string_key':
        result['extra'] = {1: 'not JSON object key'}
    elif shape == 'large':
        result['extra'] = '中' * 400_000
    else:
        result['extra'] = [0] * 21_000
    with caplog.at_level(logging.WARNING):
        assert evidence_fingerprints(observation(result)) == set()
    assert 'invalid_payload' in caplog.text


@pytest.mark.parametrize('tool,payload', [('error_code_query', {'error_code': '422'}),
                                        ('log_query', {}), ('ticket_query', {'keyword': ''})])
def test_real_runtime_results_satisfy_builtin_contract(tool, payload):
    import app.services.codeagent_mcp_tools as tools
    result = getattr(tools, '_' + tool)(payload)
    assert evidence_fingerprints(observation(result, tool=tool))


def test_ambiguous_legacy_call_identity_cannot_authorize_extension():
    old = observation({'hits': [{'path': 'a', 'content': 'x'}]}, model_tool_call_id='duplicate')
    old.pop('turn')
    decisions = [{'action': 'call_tool', 'turn': turn, 'model_tool_call_id': 'duplicate'} for turn in (1, 3)]
    status = assess_turn(LoopPolicy(10, 4, 2, 3), 4, [old], decisions)
    assert status['last_progress_turn'] == 0
    assert status['finalization_reason'] == 'soft_turn_limit'


@pytest.mark.parametrize('tool', ['view_source_code', 'read_file'])
def test_normal_blank_source_lines_do_not_discard_neighboring_evidence(tool):
    result = {'file_path': 'a.py', 'lines': [{'line_number': 1, 'text': ''},
                                          {'line_number': 2, 'text': 'source'}]}
    combined = evidence_fingerprints(observation(result, tool=tool))
    assert len(combined) == 1
    result['lines'] = [{'line_number': 2, 'text': 'source'}]
    assert evidence_fingerprints(observation(result, tool=tool)) == combined


def test_blank_source_line_must_still_have_required_line_number(caplog):
    result = {'file_path': 'a.py', 'lines': [{'text': ''}, {'line_number': 2, 'text': 'source'}]}
    with caplog.at_level(logging.WARNING):
        assert evidence_fingerprints(observation(result, tool='read_file')) == set()
    assert 'invalid_shape' in caplog.text
