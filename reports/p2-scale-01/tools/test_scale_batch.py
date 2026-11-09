"""Behavioral guards for offline batch authoring, never a model benchmark."""
import copy
import importlib.util
from pathlib import Path

import pytest


def pipeline():
    path = Path(__file__).with_name('scale_batch.py')
    assert path.exists(), 'immutable batch pipeline is missing'
    spec = importlib.util.spec_from_file_location('scale_batch_test_target', path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def design():
    p = Path(__file__).parents[1] / 'designs/dev-s01-batch01.r4.json'
    assert p.exists(), 'reviewable r2 design is missing'
    return pipeline().read(p)


def test_immutable_write_rejects_changed_bytes(tmp_path):
    m = pipeline()
    p = tmp_path / 'frozen.json'
    m.write_once(p, b'original')
    m.write_once(p, b'original')
    with pytest.raises(ValueError, match='overwrite'):
        m.write_once(p, b'changed')
    assert p.read_bytes() == b'original'


def test_approval_and_review_identity_cannot_be_generated():
    m = pipeline(); d = design()
    d['cases'][0]['case']['review_status'] = 'approved'
    assert any('pending_review' in e for e in m.inspect_design(d)['errors'])
    d = design(); d['cases'][0]['reviewer'] = 'invented reviewer'
    assert any('human' in e for e in m.inspect_design(d)['errors'])


def test_empty_routes_cannot_pass_vacuously():
    m = pipeline(); d = design(); d['cases'][0]['routes'] = []
    assert any('routes' in e for e in m.inspect_design(d)['errors'])


def test_equal_id_within_batch_is_rejected():
    m = pipeline(); d = design(); d['cases'].append(copy.deepcopy(d['cases'][0]))
    assert any('duplicate' in e for e in m.inspect_design(d)['errors'])


def test_unmatched_declared_equivalent_path_is_failure():
    m = pipeline(); d = design()
    d['cases'][0]['routes'][0]['steps'][0]['arguments'] = {'pattern': 'UNMATCHABLE'}
    assert any('unmatched' in e for e in m.inspect_design(d)['errors'])


def test_truth_pointer_cannot_point_to_missing_or_changed_fact():
    m = pipeline(); d = design()
    d['cases'][0]['facts'][0]['value'] = 'fabricated truth'
    assert any('fact' in e for e in m.inspect_design(d)['errors'])


def test_bad_positive_control_is_not_counted_as_qc_pass():
    m = pipeline(); d = design(); d['cases'][0]['positive_answer'] = ''
    assert any('positive' in e for e in m.inspect_design(d)['errors'])


def test_export_does_not_issue_signatures_or_gold(tmp_path):
    m = pipeline(); d = design(); report = m.inspect_design(d)
    assert report['pass'], report['errors']
    m.export_review(d, report, tmp_path / 'packet')
    rows = [m.json.loads(s) for s in (tmp_path / 'packet/reviews.pending.jsonl').read_text(encoding='utf-8').splitlines()]
    assert len(rows) == len(d['cases']) * 2
    assert all(r['review_status'] == 'pending_review' and r['reviewer'] is None and r['decision'] is None and r['signature'] is None for r in rows)
    assert not list((tmp_path / 'packet').rglob('*approved*'))


def test_holdout_family_from_development_cannot_be_relabelled():
    m = pipeline(); d = design(); d['split'] = 'holdout'
    assert any('isolation' in e for e in m.inspect_design(d)['errors'])


def test_same_batch_history_still_locks_split(monkeypatch):
    m = pipeline(); d = design()
    history = [dict(e, batch_id=d['batch_id']) for e in copy.deepcopy(d['cases'])]
    monkeypatch.setattr(m, 'corpus_entries', lambda: history)
    d['split'] = 'holdout'
    for e in d['cases']: e['split'] = 'holdout'
    assert any('isolation' in e for e in m.inspect_design(d)['errors'])


def test_false_provenance_is_rejected():
    m = pipeline(); d = design()
    for e in d['cases']:
        e['provenance']['original_catalog_path'] = 'missing.json'
        e['provenance']['original_catalog_sha256'] = '0' * 64
        e['provenance']['parent_design_sha256'] = '0' * 64
    assert any('provenance' in e for e in m.inspect_design(d)['errors'])


def test_facts_must_be_constrained_even_if_disclosure_is_present():
    m = pipeline(); d = design()
    for e in d['cases']:
        e['case']['expected']['answer_contract']['required_facts'] = []
        e['case_content_sha256'] = m.canonical_sha(e['case'])
    assert any('required_facts' in e for e in m.inspect_design(d)['errors'])


def test_top_level_fabricated_signoff_is_rejected():
    m = pipeline(); d = design(); d['signature'] = 'Fake signed approval'
    assert any('human' in e for e in m.inspect_design(d)['errors'])


def test_each_fact_negative_control_preserves_other_constraints():
    m = pipeline(); d = design(); q = m.inspect_design(d)
    for e in d['cases']:
        for r in q['cases'][e['case']['id']]['routes']:
            for phrase in e['case']['expected']['answer_contract']['required_facts']:
                value = r['controls']['negative'].get('missing_fact:' + phrase)
                assert value and value['rejected'] and 'missing_fact:' + phrase in value['failures']


def test_context_loss_is_reported_without_tuning_frozen_fixtures():
    m = pipeline(); d = design(); q = m.inspect_design(d)
    probe = q['cases']['dev-s01-011']['routes'][0]['probes']['context']
    assert probe['compacted'] and probe['missing_retained_facts']
    assert probe.get('target_requirement_met') is False
    assert probe.get('measurement_usable') is True


def test_blank_review_template_is_incomplete_and_never_gold(tmp_path):
    m = pipeline(); d = design(); q = m.inspect_design(d)
    m.export_review(d, q, tmp_path / 'review')
    rows = [m.json.loads(x) for x in (tmp_path / 'review/reviews.pending.jsonl').read_text(encoding='utf-8').splitlines()]
    result = m.inspect_reviews(d, rows)
    assert result['rows'] == 24 and result['incomplete_rows'] == 24
    assert not result['ready'] and result['human_signed_off'] == result['gold_count'] == 0


def test_review_case_hash_cannot_be_rebound(tmp_path):
    m = pipeline(); d = design(); q = m.inspect_design(d)
    m.export_review(d, q, tmp_path / 'review')
    rows = [m.json.loads(x) for x in (tmp_path / 'review/reviews.pending.jsonl').read_text(encoding='utf-8').splitlines()]
    rows[0]['case_content_sha256'] = '0' * 64
    assert m.inspect_reviews(d, rows)['binding_errors']


def test_phase_a_distribution_does_not_include_rubric_or_controls(tmp_path):
    import zipfile
    m = pipeline(); d = design(); q = m.inspect_design(d)
    m.export_review(d, q, tmp_path / 'review')
    with zipfile.ZipFile(tmp_path / 'review/phase-A.zip') as z:
        assert len([x for x in z.namelist() if x.endswith('/task.json')]) == 12
        assert not any('rubric' in x or 'design' in x or 'quality' in x for x in z.namelist())
        for x in z.namelist():
            if x.endswith('/task.json'):
                item = m.json.loads(z.read(x))
                assert 'expected' not in item and 'positive_answer' not in item
