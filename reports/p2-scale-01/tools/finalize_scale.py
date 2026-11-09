"""Verify first-batch delivery and emit one machine summary + SHA manifest."""
from pathlib import Path
import sys
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scale_batch import (ROOT, SCALE, canonical_sha, encode, export_review, inspect_design,
                         inspect_reviews, read, sha, verify_protected, write_once)


def main():
    d = read(SCALE / 'designs/dev-s01-batch01.r4.json')
    directory = SCALE / 'development/dev-s01-batch01-r4'
    q = inspect_design(d)
    assert q['pass'] and q['quality_check_passed'] == 12, q['errors']
    assert read(directory / 'quality.json') == q
    assert read(directory / 'design.frozen.json') == d
    assert read(directory / 'catalog.pending.json')['scenarios'] == [e['case'] for e in d['cases']]
    # Repeat full export: immutable byte comparisons verify JSON and ZIP reproducibility.
    packet = directory / 'review-packet-v2'
    export_review(d, q, packet)
    manifest = read(packet / 'manifest.json')
    for name, expected in manifest['files'].items(): assert sha(packet / name) == expected, name
    with zipfile.ZipFile(packet.with_suffix('.zip')) as z:
        assert z.testzip() is None
        for name in z.namelist(): assert z.read(name) == (packet / name).read_bytes()
    rows = [__import__('json').loads(s) for s in (packet / 'reviews.pending.jsonl').read_text(encoding='utf-8').splitlines()]
    review = inspect_reviews(d, rows)
    assert review['incomplete_rows'] == 24 and not review['binding_errors'] and not review['ready']
    protected = verify_protected()
    assert protected['pass'], protected
    inv = read(SCALE / 'reuse_inventory.json')
    plan = read(SCALE / 'coverage_plan.json')
    exposed = read(SCALE / 'pilot_exposure.json')
    assert len(inv['cases']) == 30 and exposed['pilot_exposed_count'] == 10
    assert plan['totals']['target'] == 200
    routes = [r for c in q['cases'].values() for r in c['routes']]
    negatives = sum(len(r['controls']['negative']) for r in routes)
    context = q['cases']['dev-s01-011']['routes'][0]['probes']['context']
    dimensions = {}
    for row in plan['p2_scale_dimensions']:
        key = row['dimension']
        def matches(e):
            tags = e['case']['case_tags']
            if key == 'permission_tenant': return any(t in tags for t in ['spec:tenant_isolation', 'spec:approval_stop'])
            return 'spec:' + key in tags
        dimensions[key] = {'case_ids': [e['case']['id'] for e in d['cases'] if matches(e)],
                           'target_met_in_dataset': False, 'human_review_required': True}
    assert all(x['case_ids'] for x in dimensions.values())
    result = {'schema': 'p2-scale-01.delivery.v1', 'date': '2026-11-05',
        'batch_id': d['batch_id'], 'design_sha256': canonical_sha(d),
        'counts': {'development_original_preserved': 30, 'development_priority_reuse_precheck': inv['reuse_precheck_passed'],
            'development_original_reserve': inv['preserved_reserve'], 'development_new_unique_cases': 12,
            'development_candidates_preserved_total': 42, 'development_active_priority_pool': inv['reuse_precheck_passed'] + 12,
            'new_candidate_full_automatic_quality_passed': 12, 'original_reuse_precheck_passed': inv['reuse_precheck_passed'],
            'original_full_r4_quality_passed': 0, 'pilot_exposed_outside_target': 10,
            'new_independent_holdout_candidates': 0, 'formal_frozen_holdout': 0,
            'human_signed_off': 0, 'official_gold': 0, 'human_review_slots_in_first_batch': 24,
            'human_review_completed_in_first_batch': 0, 'development_target': 160, 'holdout_target': 40,
            'new_development_required_total': plan['totals']['new_development_needed'],
            'new_development_remaining_after_first_batch': plan['totals']['remaining_new_development']},
        'automatic_quality': {'cases_passed': 12, 'cases_total': 12, 'routes': len(routes),
            'replays_per_route': 2, 'constructed_positive_controls': len(routes),
            'constructed_negative_controls': negatives, 'all_negative_controls_rejected_for_targeted_reasons': True,
            'fixtures': sum(len(e['case']['mcp_fixtures']) for e in d['cases']),
            'dimensions': dimensions, 'context_probe': context,
            'scope': 'candidate authoring integrity only; target behavior, independent semantics and release gates separate'},
        'verification': {'related_tests_passed': 99,
            'test_command': 'D:/AgentAIProgect/vibe-code/.venv/Scripts/python.exe -m pytest -o addopts= reports/p2-scale-01/tools/test_scale_batch.py tests/test_agent_e2e_schema.py tests/test_agent_e2e_grader.py tests/test_agent_e2e_generation.py tests/test_agent_e2e_evaluate.py tests/test_codeagent_context.py tests/test_codeagent_verifier.py -q',
            'observed_test_output': '99 passed in 22.50s', 'protected': protected,
            'export_manifest_matches': True, 'zip_roundtrip_matches': True, 'immutable_reexport_matches': True},
        'review_workload_estimated_minutes': sum(e['human_review_minutes_per_reviewer'] for e in d['cases']) * 2,
        'review_readiness': review, 'official_success_rate': 'not_measured', 'model_runs_in_this_task': 0,
        'production_code_modified': False, 'original_fixtures_modified': False,
        'holdout_access_control_verified': False, 'stopped_after_first_batch': True,
        'files': {'report': 'reports/p2-scale-01/README.md',
                  'catalog': 'reports/p2-scale-01/development/dev-s01-batch01-r4/catalog.pending.json',
                  'coordinator_review_packet': 'reports/p2-scale-01/development/dev-s01-batch01-r4/review-packet-v2.zip'},
        'review_packet_distribution': 'coordinator only; phase A first, phase B after independent submissions; existing Flow-04 gate required',
        'pending_before_formal_gold': ['real independent human decisions and signatures', 'source-family semantic independence',
            'real tenant/provider and approval-resume lanes', 'raw hits/context projection diagnostic in case 011',
            'real timeout/cancel/checkpoint lanes', 'custodian isolation and signed Holdout freeze']}
    write_once(SCALE / 'delivery.json', encode(result))
    paths = sorted(p for p in SCALE.rglob('*') if p.is_file() and '__pycache__' not in p.parts and p.name != 'delivery.sha256')
    write_once(SCALE / 'delivery.sha256', ''.join(f'{sha(p)}  {p.relative_to(ROOT).as_posix()}\n' for p in paths).encode())
    print(f'delivery verified: candidates=12 automatic_qc=12 original_reuse_precheck={inv["reuse_precheck_passed"]} human_signed_off=0 gold=0')
    print(f'paths={len(paths)} protected={protected["protected_count"]} changes=0 controls={len(routes)}+{negatives}; context target=false retained')


if __name__ == '__main__': main()
