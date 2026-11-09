"""Read-only independent regrading/integrity check; no model requests or writes."""
import hashlib
import json
import subprocess
import sys
from collections import Counter
from dataclasses import asdict
from pathlib import Path

HERE=Path(__file__).resolve().parent
ROOT=HERE.parents[1]


def read(p):return json.loads(p.read_text(encoding='utf-8'))


def sha(p):
    with p.open('rb') as stream:return hashlib.file_digest(stream,'sha256').hexdigest()


def equal(a,b):return json.dumps(a,sort_keys=True,ensure_ascii=False)==json.dumps(b,sort_keys=True,ensure_ascii=False)


def main():
    plan=read(HERE/'preregistration.json');index=read(HERE/'run/execution-index.json')
    control=Path(plan['control_worktree']);sys.path.insert(0,str(control))
    from app.evals.agent_e2e_schema import load_catalog
    from app.evals.agent_e2e_fixture import FixtureUnmatchedRecord
    from app.evals.agent_e2e_grader import E2ETrace,grade_case
    protected=read(HERE/'protected-inputs.json')
    for p,digest in protected.items():assert sha(Path(p))==digest,p
    for name,digest in plan['locked_files'].items():assert sha(HERE/name)==digest,name
    for name,digest in plan['helpers_sha256'].items():assert sha(HERE/name)==digest,name
    assert (HERE/'freeze/holdout.catalog.pending.json').read_bytes()==(ROOT/'reports/p2-flow-03/holdout/catalog.pending.json').read_bytes()
    dev=read(ROOT/'reports/p2-flow-01/baseline/catalog.development.p2-gold-06-r1.json')['scenarios']
    selected=read(HERE/'freeze/development.accept4.pending.json')['scenarios']
    assert selected==[next(c for c in dev if c['id']==cid) for cid in plan['scope']['development_double_accept']]
    cases={c.id:c for name in ('development.accept4.pending.json','holdout.catalog.pending.json')
           for c in load_catalog(HERE/'freeze'/name).cases}
    assert all(c.review_status=='pending_review' for c in cases.values()) and len(cases)==14
    assert [r['case_id'] for r in index['records']]==plan['scope']['development_double_accept']+plan['scope']['holdout']
    raw_counts=Counter();model_calls=0
    for entry in index['records']:
        p=HERE/entry['path'];assert sha(p)==entry['sha256']
        raw=read(p);assert raw['repetition']==1 and raw['label']=='internal_pilot' and not raw.get('collection_error')
        payload=dict(raw['trace']);payload['fixture_unmatched_records']=tuple(FixtureUnmatchedRecord(**x) for x in payload['fixture_unmatched_records'])
        trace=E2ETrace(**payload);grade=asdict(grade_case(cases[entry['case_id']],trace))
        assert equal(grade,raw['catalog_grade']),entry['case_id']
        verdict='Invalid' if grade['invalid_harness'] else 'Pass' if grade['passed'] else 'Fail'
        assert raw['execution_verdict_original']==entry['mechanical_verdict']==verdict
        raw_counts[verdict]+=1
        assert len(raw['model_http_exchanges'])==entry['model_http_request_count']>0
        model_calls+=len(raw['model_http_exchanges'])
    assert dict(raw_counts)==index['mechanical_counts']
    assessment=read(HERE/'assessment.json')
    pilot_counts=Counter(r['internal_pilot_adjudication'] for r in assessment['records'])
    assert dict(pilot_counts)==assessment['pilot_adjudication_counts']
    assert len(assessment['records'])==14
    assert assessment['all_attempt_rate']==pilot_counts['Pass']/14
    assert assessment['scorable_rate']==pilot_counts['Pass']/(pilot_counts['Pass']+pilot_counts['Fail'])
    assert assessment['original_grades_modified'] is False
    quality=read(HERE/'holdout-freeze-decision.json')
    assert quality['source_and_replay_precheck_passed']==10
    assert quality['final_full_quality_qualified_for_freeze_preparation']==quality['formal_frozen_count']==0
    assert quality['all_candidates_remain_pending_review']
    status=read(HERE/'user-decision-and-gold-status.json')
    assert not status['formal_release_gate_satisfied'] and status['gold_approved_count']==0
    assert status['identity_verification']=='waived_not_verified'
    assert [s['independent_digest_matches'] for s in status['submissions']]==[True,False]
    for s in status['submissions']:
        for f in s['files'].values():
            assert sha(Path(f['original_path']))==sha(HERE/f['snapshot_path'])==f['sha256']
    for stage in ('before','after'):
        env=read(HERE/'run'/('environment.'+stage+'.json'))
        assert env['git']['head']==plan['control_commit'] and not env['git']['working_tree_dirty']
        model=read(HERE/'run'/('model.'+stage+'.json'))
        assert any(m['name']==plan['model_id'] and m['digest']==plan['model_digest'] for m in model['tags']['models'])
    assert subprocess.check_output(['git','-C',str(control),'rev-parse','HEAD'],text=True).strip()==plan['control_commit']
    assert not subprocess.check_output(['git','-C',str(control),'status','--porcelain'],text=True).strip()
    report=HERE/'P2-Flow-05-最终报告.md'
    assert list(HERE.rglob('*.md'))==[report], 'Exactly one final Markdown report'
    lines=(HERE/'delivery.sha256').read_text(encoding='utf-8').splitlines()
    covered=set()
    for line in lines:
        digest,name=line.split(maxsplit=1);assert sha(HERE/name)==digest,name;covered.add(name)
    actual={p.relative_to(HERE).as_posix() for p in HERE.rglob('*') if p.is_file() and '__pycache__' not in p.parts and p.name!='delivery.sha256'}
    assert actual==covered
    print(json.dumps({'verification':'passed','raw_grades_recomputed':len(cases),
        'raw_counts':dict(raw_counts),'pilot_adjudication_counts':dict(pilot_counts),
        'real_model_http_requests':model_calls,'protected_inputs_unchanged':len(protected),
        'delivery_files_verified':len(covered),'final_reports':1,'holdout_full_quality_qualified':0,
        'gold_approved':0,'official_success_rate':'not_measured','publication_performed':False}))


if __name__=='__main__':main()
