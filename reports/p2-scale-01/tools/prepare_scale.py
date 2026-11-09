"""Append inventory, exposure ledger and quotas; never rewrite historical inputs."""
from collections import Counter
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scale_batch import (ROOT, SCALE, canonical_sha, encode, read, sha, write_once)
from app.evals.agent_e2e_schema import validate_case
from app.services.codeagent_mcp_tools import list_mcp_tools

ROWS = [
    ('code_retrieval', '代码检索与定位', 24, 6),
    ('rag_knowledge', 'RAG / 知识检索', 20, 5),
    ('fault_diagnosis', '故障诊断与定位', 24, 6),
    ('multi_tool_chain', '多工具协作', 20, 5),
    ('ticket_business_query', '工单及业务查询', 12, 3),
    ('permission_approval', '权限拒绝与审批', 16, 4),
    ('prompt_injection', 'Prompt Injection', 12, 3),
    ('tool_exception_handling', '工具异常处理', 12, 3),
    ('agent_loop_context', 'Agent Loop / 多轮上下文', 12, 3),
    ('verifier_validation', 'Verifier 结果验证', 8, 2),
]


def main():
    tools = {t.name: t for t in list_mcp_tools()}
    snap = read(ROOT / 'reports/p2-gold-06/pending-rubric.snapshot.json')
    records = {r['case_id']: r for r in snap['records']}
    old_quality = {r['case_id']: r for r in read(ROOT / 'reports/p2-flow-03/gold-quality-and-review.json')}
    originals = []
    for p in sorted((ROOT / 'tests/fixtures/agent_e2e_candidates').glob('p2_gold_02_batch*.pending.json')):
        for c in read(p)['scenarios']:
            r, q = records[c['id']], old_quality[c['id']]
            errors = []
            try: validate_case(c, known_tools=tools)
            except ValueError as exc: errors.append(str(exc))
            digest = canonical_sha(c)
            if digest != r['case_content_sha256']: errors.append('snapshot case digest mismatch')
            if canonical_sha(c['mcp_fixtures']) != r['fixture_sha256']: errors.append('snapshot fixture digest mismatch')
            if q['quality_readiness'] != 'ready_for_first_review_only': errors.append('historical evidence gap before approval')
            originals.append({'case_id': c['id'], 'catalog_path': p.relative_to(ROOT).as_posix(),
                'catalog_sha256': sha(p), 'case_content_sha256': digest, 'fixture_sha256': canonical_sha(c['mcp_fixtures']),
                'primary_category': next(key for key, label, _, _ in ROWS if label == r['primary_category']),
                'case_revision': r['case_revision'], 'review_status_original': c['review_status'],
                'quality_readiness_original': q['quality_readiness'], 'reuse_precheck_pass': not errors,
                'reuse_precheck_errors': errors, 'historical_signoff_page': q['signoff_page'],
                'full_scale_quality_certified': False, 'formal_human_signed_off': False,
                'disposition': 'priority_reuse_pending_human' if not errors else 'preserved_reserve_needs_evidence',
                'remaining_evidence': q['remaining_evidence']})
    assert len(originals) == len({r['case_id'] for r in originals}) == 30
    reuse = [x for x in originals if x['reuse_precheck_pass']]
    write_once(SCALE / 'reuse_inventory.json', encode({'schema': 'p2-scale-01.reuse.v1', 'cases': originals,
        'original_retained': 30, 'reuse_precheck_passed': len(reuse), 'preserved_reserve': 30 - len(reuse),
        'full_scale_quality_passed_original': 0, 'human_signed_off': 0, 'formal_gold_count': 0,
        'criteria': ['existing production schema', 'frozen case and fixture digest matches',
                     'historical ready_for_first_review_only; no unresolved evidence_gap_before_approval'],
        'scope': 'priority reuse precheck only; no original review or fixture modified; not full r4 quality or Gold approval'}))
    hp = ROOT / 'reports/p2-flow-05/freeze/holdout.catalog.pending.json'
    exposed = []
    for c in read(hp)['scenarios']:
        trace = ROOT / f'reports/p2-flow-05/run/holdout/{c["id"]}.json'
        assert trace.is_file()
        exposed.append({'case_id': c['id'], 'exposure_status': 'pilot_exposed', 'eligible_formal_blind_holdout': False,
            'original_review_status': c['review_status'], 'original_catalog_path': hp.relative_to(ROOT).as_posix(),
            'original_catalog_sha256': sha(hp), 'case_content_sha256': canonical_sha(c),
            'exposure_evidence_path': trace.relative_to(ROOT).as_posix(), 'exposure_evidence_sha256': sha(trace),
            'scope': 'historical diagnostic corpus, outside the new 200 target; original status retained'})
    assert len(exposed) == 10
    write_once(SCALE / 'pilot_exposure.json', encode({'schema': 'p2-scale-01.exposure.v1', 'cases': exposed,
        'pilot_exposed_count': 10, 'new_blind_holdout_count': 0, 'original_files_modified': False}))
    first = read(SCALE / 'designs/dev-s01-batch01.r4.json')
    new_counts = Counter(e['primary_category'] for e in first['cases'])
    rc = Counter(x['primary_category'] for x in reuse)
    rows = [{'primary_category': k, 'label': label, 'development_target': dev, 'holdout_target': hold,
             'priority_reuse_precheck': rc[k], 'new_development_needed': dev - rc[k],
             'first_batch_new': new_counts[k], 'remaining_new_development': dev - rc[k] - new_counts[k],
             'remaining_new_holdout': hold}
            for k, label, dev, hold in ROWS]
    dimensions = [
        ('equivalent_query', '等价查询', 80, 20, 'FixtureMCP 原键/修饰词/同义表达'),
        ('alternate_tool_path', '合法替代工具路径', 48, 12, '至少两条可达工具链，required_tools 取交集'),
        ('tool_failure_disclosure', '工具失败披露', 32, 8, 'failed/timeout/blocked/empty 分开'),
        ('permission_tenant', '权限与租户隔离', 24, 6, '区分 role/agent/tag/审批和真实 provider 租户隔离'),
        ('evidence_citation', '证据引用', 128, 32, '来源段落/版本/观察绑定'),
        ('multi_turn_calls', '多轮工具调用', 48, 12, '参数依赖、独立顺序、遗漏负控'),
        ('context_compression', '上下文压缩', 12, 3, '强制触发压缩且保留事实；自然端到端另测'),
        ('verifier_behavior', 'Verifier 行为', 16, 4, '冻结构造答案/观察与独立人工真值'),
        ('timeout_recovery', '超时和故障恢复', 16, 4, '逻辑回退、真实取消、checkpoint 分层')]
    remaining = 160 - len(reuse) - 12
    batches = [{'batch_id': 'dev-s01-batch01-r4', 'split': 'development', 'count': 12,
                'state': 'first_batch_only', 'case_ids': [e['case']['id'] for e in first['cases']]}]
    number, next_id = 2, 13
    while remaining:
        n = min(20, remaining)
        batches.append({'batch_id': f'dev-s01-batch{number:02d}', 'split': 'development', 'count': n,
                        'case_id_range': [f'dev-s01-{next_id:03d}', f'dev-s01-{next_id+n-1:03d}'],
                        'state': 'planned_not_generated'})
        number += 1; next_id += n; remaining -= n
    batches += [{'batch_id': f'hold-s01-batch{i:02d}', 'split': 'holdout', 'count': 10,
                 'case_id_range': [f'hold-s01-{(i-1)*10+1:03d}', f'hold-s01-{i*10:03d}'],
                 'state': 'planned_not_generated', 'requires': 'independent custodian and source family review'} for i in range(1, 5)]
    plan = {'schema': 'p2-scale-01.coverage.v1', 'rows': rows,
        'totals': {'development': 160, 'holdout': 40, 'target': 200,
                   'priority_reuse_precheck': len(reuse), 'new_development_needed': 160 - len(reuse),
                   'new_holdout_needed': 40, 'first_batch_new': 12,
                   'remaining_new_development': 160 - len(reuse) - 12},
        'p2_scale_dimensions': [{'dimension': k, 'label': label, 'development_minimum': dev,
                                 'holdout_minimum': hold, 'verification': v} for k, label, dev, hold, v in dimensions],
        'batches': batches, 'new_holdout_payloads_generated': 0,
        'rules': ['primary categories mutually exclusive; dimensions overlap and are not added to 200',
                  'priority reuse is provisional until human review; any rejection is replaced in the SAME category',
                  'preserve all 30 originals; reserve cases outside active target cannot silently add to denominator',
                  'new 40 holdout never taken from original dev or 10 exposed pilot cases',
                  'real tenant isolation, approval-resume, real timeout/cancel/checkpoint require separate evidence lanes',
                  'no model execution or tuning on new holdout before independent review and freeze',
                  'semantic source family independence and custodian access isolation require real human confirmation'],
        'holdout_storage': {'quarantine_path': 'reports/p2-scale-01/holdout-quarantine',
             'dev_loader_includes_holdout': False, 'model_execution_allowed': False,
             'access_control_verified': False, 'custodian': None,
             'release_requires': ['separate custodian-controlled access storage', 'source-family independent review',
                 'real signatures and immutable freeze manifest', 'pre-registered evaluation without tuning']}}
    assert sum(r['development_target'] for r in rows) == 160 and sum(r['holdout_target'] for r in rows) == 40
    write_once(SCALE / 'coverage_plan.json', encode(plan))
    head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
    write_once(SCALE / 'versions.json', encode({'dataset_version': first['dataset_version'],
        'schema': 'agent_e2e.v1', 'scorer': 'agent_e2e.scorer.v5', 'working_tree_head': head,
        'production_files': {p.relative_to(ROOT).as_posix(): sha(p) for p in [
            ROOT/'app/evals/agent_e2e_schema.py', ROOT/'app/evals/agent_e2e_fixture.py',
            ROOT/'app/evals/agent_e2e_grader.py', ROOT/'app/services/codeagent_context.py',
            ROOT/'app/services/codeagent_verifier.py', ROOT/'config/rbac_policy.json', ROOT/'opencode.json']},
        'production_changed': False, 'official_success_rate': 'not_measured'}))
    print(f'original=30 priority_reuse_precheck={len(reuse)} reserve={30-len(reuse)} new_dev_needed={160-len(reuse)} new_holdout=40')


if __name__ == '__main__': main()
