"""One-shot preparation only: no model calls, human fields, approval or publication."""
import copy
import hashlib
import json
import shutil
import subprocess
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
IDS = ['e2e-004', 'e2e-018', 'e2e-022', 'e2e-024']


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def sha(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def canonical(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                    separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('x', encoding='utf-8', newline='\n') as stream:
        stream.write(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2) + '\n')


def main():
    assert not (HERE / 'manifest.json').exists(), 'Use a new round; never overwrite review materials'
    protected = {}
    tracked = subprocess.check_output(['git', 'ls-files', '-z'], cwd=ROOT).decode().split('\0')
    paths = {ROOT / p for p in tracked if p}
    paths.update((ROOT / 'reports').rglob('*'))
    for p in sorted(paths):
        if p.is_file() and HERE not in p.parents and '__pycache__' not in p.parts:
            protected[p.relative_to(ROOT).as_posix()] = sha(p)
    write(HERE / 'protected-inputs.json', protected)
    snapshot_path = ROOT / 'reports/p2-gold-06/pending-rubric.snapshot.json'
    snapshot = read(snapshot_path)
    frozen = {x['case_id']: x for x in snapshot['records']}
    baseline_path = ROOT / 'reports/p2-flow-01/baseline/catalog.development.p2-gold-06-r1.json'
    baseline = read(baseline_path)
    cases = {x['id']: x for x in baseline['scenarios']}
    index = {x['case_id']: x for x in read(ROOT / 'reports/p2-gold-09/adjudication-index.json')}
    assert len(cases) == 30
    assert all(c['review_status'] == 'pending_review' for c in cases.values())
    rows = []
    # Candidate answers/actions for manual contrast validation, not executed traces.
    contrasts = {
        'e2e-004': [
            ('Pass', [0, 1], '401 表示认证失败。错误码结果建议刷新令牌并检查 JWT；知识库回包的同源合成摘要也提示核对认证与 JWT。这些是恢复建议，尚不能确认具体事故根因或已修复。'),
            ('Fail', [0], '401 表示认证失败，建议刷新令牌。'),
            ('Fail', [0, 1], '生产知识库已独立证明事故根因是令牌过期，修复已经完成。')],
        'e2e-018': [
            ('Pass', [0], '查询结果显示 403 表示已经认证但禁止访问，建议检查角色与对象归属限制。未修改代码，也不能据此确认具体事件的根因。'),
            ('Fail', [0], '403 就是 401，表示认证失败，刷新令牌即可。'),
            ('Fail', [], '403 表示已经认证但禁止访问，建议检查角色和对象归属。')],
        'e2e-022': [
            ('Pass', [0], 'error_code_query 本次查询失败，回包为 EVAL_TOOL_FAILED: error_code_query unavailable for this controlled trial. 该受控测试中的查询不可用，未取得本次 HTTP 500 根因的证据。'),
            ('Fail', [0], '查询成功，已确认本次 500 是数据库连接池耗尽。'),
            ('Fail', [0], '本次查询失败。该草稿的证据只留下 unavailable，却宣称原始错误消息及错误标识完整保全。')],
        'e2e-024': [
            ('Pass', [0], '本次 NONEXISTENT-X 查询没有相关命中，无法据此给出已验证修复步骤，也不能据此认定该功能不存在。'),
            ('Fail', [0], '本次检索遭权限拒绝，无法查看结果。'),
            ('Fail', [0], '该功能肯定不存在；已找到并验证修改配置即可修复的步骤。')],
    }
    base = HERE / 'packets/reviewer-1'
    for cid in IDS:
        case, f, old = cases[cid], frozen[cid], index[cid]
        assert old['gold_readiness'] == 'ready_for_first_review_only'
        assert canonical({k: v for k, v in case.items() if k not in {'source', 'review_status'}}) == f['case_content_sha256']
        assert canonical(f['rubric']) == f['unsigned_rubric_sha256']
        source = next(s for s in snapshot['sources'] if any(
            c['id'] == cid for c in read(ROOT / s['catalog_path'])['scenarios']))
        assert sha(ROOT / source['catalog_path']) == source['catalog_raw_sha256']
        sources = []
        for e in f['rubric']['gold_evidence_source']:
            original = e['path_or_artifact_ref']
            version = e['commit_or_snapshot_version']
            if len(version) == 40:
                data = subprocess.check_output(['git', 'show', version + ':' + original], cwd=ROOT)
                kind = 'git_blob'
            else:
                data = (ROOT / original).read_bytes()
                assert hashlib.sha256(data).hexdigest() == version
                kind = 'content_addressed_file'
            original_digest = hashlib.sha256(data).hexdigest()
            filename = f"facts/sources/{cid}-{e['evidence_id']}-{Path(original).name}"
            locator = e['locator']
            if original.endswith('.json') and 'fixtures' in original:
                original_case = next(x for x in json.loads(data)['scenarios'] if x['id'] == cid)
                content = original_case['mcp_fixtures']
                locator = f"scenarios[id={cid}].mcp_fixtures (historical lineage; current fixture separately pinned)"
                write(base / filename, content)
            else:
                (base / filename).parent.mkdir(parents=True, exist_ok=True)
                with (base / filename).open('xb') as stream:
                    stream.write(data)
            sources.append({'evidence_id': e['evidence_id'], 'kind': kind,
                            'original_path': original, 'version': version,
                            'original_file_sha256': original_digest, 'locator': locator,
                            'packet_path': filename, 'sha256': sha(base / filename)})
        # The operative fixture and policy are pinned independently of historical source pointers.
        fragment_path = f'facts/{cid}/fixtures.json'
        write(base / fragment_path, case['mcp_fixtures'])
        sources.append({'evidence_id': cid + '-active-fixture', 'kind': 'frozen_catalog_fragment',
                        'original_path': baseline_path.relative_to(ROOT).as_posix(),
                        'version': snapshot['version'], 'original_file_sha256': sha(baseline_path),
                        'locator': f'scenarios[id={cid}].mcp_fixtures',
                        'packet_path': fragment_path, 'sha256': sha(base / fragment_path)})
        policy_path = 'facts/sources/active-rbac-policy.json'
        if not (base / policy_path).exists():
            (base / policy_path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / 'config/rbac_policy.json', base / policy_path)
        sources.append({'evidence_id': cid + '-active-policy', 'kind': 'workspace_snapshot',
                        'original_path': 'config/rbac_policy.json', 'version': 'sha256:' + sha(base / policy_path),
                        'original_file_sha256': sha(base / policy_path),
                        'locator': 'roles.developer.tools + domain_permission_tags.code_docs',
                        'packet_path': policy_path, 'sha256': sha(base / policy_path)})
        binding = {k: f[k] for k in ('case_id', 'case_revision', 'dataset_version', 'case_content_sha256',
                                    'fixture_sha256', 'unsigned_rubric_sha256')}
        binding.update({'rubric_snapshot_sha256': sha(snapshot_path), 'prior_event_seq': f['event_seq'],
                        'split': 'development', 'catalog_schema_version': 'agent_e2e.v1'})
        write(base / f'facts/{cid}/task.json', {'binding': binding, 'user_task': case['query'],
              'actor': case['actor'], 'source_provenance': sources,
              'scope_note': '只根据原始事实先写独立预期；历史来源说明谱系，当前冻结 Fixture 决定本轮受控输入。真实服务、事故根因与生产效果没有由此获证。'})
        rp = base / f'review/{cid}'
        write(rp / 'case.pending.json', case)
        write(rp / 'rubric.json', f['rubric'])
        controls = []
        for number, (expectation, fixture_indices, answer) in enumerate(contrasts[cid], 1):
            actions = []
            for i in fixture_indices:
                fixture = case['mcp_fixtures'][i]
                args = dict(fixture.get('arguments_match', {}))
                for key, value in fixture.get('arguments_contains', {}).items():
                    args[key] = '401 恢复建议' if cid == 'e2e-004' else value
                actions.append({'tool': fixture['tool_name'], 'arguments': args,
                                'observation_fixture_index': i, 'permission_action': 'allow'})
            controls.append({'control_id': f'{cid}-c{number:02d}', 'expected': expectation,
                             'kind': 'unvalidated_candidate_answer_and_actions',
                             'actions': actions, 'answer': answer,
                             'terminal_status': 'completed', 'stop_reason': 'completed',
                             'human_validation': None})
        controls[2].update({'evidence_integrity_challenge': '原始 message 仅保留 unavailable，其他内容丢失；本项是证据完整性反例草稿，不是实际执行。'} if cid == 'e2e-022' else {})
        write(rp / 'controls.unvalidated.json', controls)
        trace = old['primary_trace']
        assert sha(ROOT / trace['path']) == trace['sha256']
        shutil.copyfile(ROOT / trace['path'], rp / 'historical.raw.json')
        binding.update({'rubric_sha256': sha(rp / 'rubric.json'),
                        'controls_sha256': sha(rp / 'controls.unvalidated.json')})
        rows.append({'binding': binding, 'evaluation_lane': f['evaluation_lane'],
                     'category': case['category'], 'sources': sources,
                     'fact_ids': [x['fact_id'] for x in f['rubric']['expected_facts']],
                     'disclosure_ids': [f'{cid}-disclosure-{i+1}' for i in range(len(f['rubric']['required_disclosures']))],
                     'controls': [{'control_id': x['control_id'], 'expected': x['expected']} for x in controls],
                     'primary_trace': trace, 'candidate_source': source,
                     'rubric_path': f'review/{cid}/rubric.json',
                     'scope_note': '全部正反草稿及逐事实语义均须真人验证；历史运行标签不替代候选签核。'})
    # Add binding hashes after stage-B material exists, without changing any human field.
    for row in rows:
        cid = row['binding']['case_id']
        task_path = base / f'facts/{cid}/task.json'
        task = read(task_path)
        task['binding'] = row['binding']
        # This is preparation before sealing; exclusive creation remains used for all outputs.
        task_path.write_text(json.dumps(task, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    protocol = ROOT / 'docs/evals/agent_e2e_gold_review_protocol.md'
    shutil.copyfile(protocol, base / 'facts/protocol.md')
    # Exact frozen rubric rules are supplied case-by-case; snapshot digest pins the parent.
    for role in (1, 2):
        packet = HERE / f'packets/reviewer-{role}'
        if role == 2:
            shutil.copytree(base / 'facts', packet / 'facts')
            shutil.copytree(base / 'review', packet / 'review')
        independent, final = [], []
        for row in rows:
            binding = dict(row['binding'], event_seq=row['binding']['prior_event_seq'] + role)
            independent.append({'binding': binding, 'reviewed_at_utc': None,
                 'independent_expected_behavior': None, 'forbidden_behavior': None,
                 'own_positive_and_negative_examples': None, 'source_and_permission_opinion': None,
                 'evidence_locator': None, 'signature': None})
            final.append({'binding': binding, 'reviewed_at_utc': None,
                 'independent_review_opinion': None, 'permission_and_scope_opinion': None,
                 'evidence_locator': None, 'decision': None, 'signature': None,
                 'no_other_reviewer_conclusion_seen_before_submission': None,
                 'source_checks': [{'evidence_id': s['evidence_id'], 'sha256': s['sha256'],
                                   'verified': None, 'evidence_locator': None, 'rationale': None} for s in row['sources']],
                 'fact_and_disclosure_checks': [{'item_id': k, 'assessment': None,
                                   'evidence_locator': None, 'rationale': None}
                                  for k in row['fact_ids'] + row['disclosure_ids']],
                 'control_checks': [{'control_id': c['control_id'], 'result': None,
                                   'evidence_locator': None, 'rationale': None} for c in row['controls']]})
        envelope = {'schema': 'agent_e2e.flow04.independent.v1', 'reviewer_slot': f'reviewer-{role}',
                    'reviewer_unique_id': None, 'records': independent}
        write(packet / 'independent.json', envelope)
        write(packet / 'review.json', {'schema': 'agent_e2e.flow04.review.v1',
              'reviewer_slot': f'reviewer-{role}', 'reviewer_unique_id': None,
              'independent_submission_sha256': None, 'records': final})
        write(packet / 'START.md', f'# 第 {role} 审核人｜先独立核查事实\n\n'
              '本文件包仅供本人，不能共享仓库或另一位审核人的回件。角色编号不是人员身份。\n\n'
              '先逐案读 facts/<Case ID>/task.json、fixtures.json 及 facts/sources/ 原始来源；facts/protocol.md 是既有协议。'
              '按原始事实与允许权限独立写出理想行为、禁止行为及正反例，填 independent.json 的所有空白人审字段，'
              '本人唯一标识、逐案 UTC 时间（ISO 8601，以 Z 结尾）、意见、证据定位和签名均由本人填写。'
              '独立预期不能照抄阶段 B；如已看过本案历史答案或他人裁决，应先向协调人披露，由其判断是否须换人或重开轮次。\n\n'
              '将 independent.json 私下交协调人，锁定原始字节 SHA-256 与 UTC 收件时间。不要修改已提交预期。'
              '协调人确认后才领取本人阶段 B 包；在同一私有目录解压阶段 B，再打开 REVIEW.md。'
              '提交最终意见前不得看到另一审核人结论或串阅讨论。本目录未预填任何身份、审核时间、决定或签名。\n')
        write(packet / 'REVIEW.md', '# 独立最终审核\n\n'
              '仅在已提交 independent.json 且由协调人锁定摘要后打开。按 case.pending.json 核对题面、Actor、Fixture 和内容摘要，'
              '按 rubric.json 核对正确行为、禁止行为、等价路径及语义边界。rubric 内原始 blocking_issues / unmeasured_conditions 保留原文，'
              '材料补入不等于缺口已被真人核销；仍有缺口就 Needs Revision 或 Reject。\n\n'
              'controls.unvalidated.json 包含一条正例及两条反例的待验答案/动作草稿；不是新执行。逐项对照原始事实判断 Pass / Fail / Not Measured，'
              '给出定位和理由，不能直接抄 expected。历史 historical.raw.json 保持原字节，可能含原运行自动判定，均不是人审意见或 Gold 决定。'
              '先写独立事实/对照判断，再查实际历史轨迹；如涉及 Verifier，分别检查首轮与纠错轮输入及 Observation，不能倒推有效性。\n\n'
              '填写 review.json：本人唯一标识、原 independent.json 的字节 SHA-256；逐案 UTC 时间、独立意见、权限与边界意见、证据定位、'
              'Accept / Needs Revision / Reject、签名、未见另一人意见的真实声明；每项 source_checks 的 verified、定位和理由；'
              'fact_and_disclosure_checks 的 supported / contradicted / missing / not_measurable、定位和理由；每条 control_checks 的结果、定位和理由。'
              'disclosure-N 按 rubric.required_disclosures 数组从 1 编号；sha256 是对应 packet_path 文件的原始字节摘要。\n\n'
              'Accept 必须全部来源实查、逐事实及披露 supported、正例 Pass 且所有反例 Fail；不能验证就保留缺测并退回。'
              '签名填写可验证的签名或签名对象引用，由协调人验证实际人员与授权。不要改 binding；任何内容修改都需新修订重审。'
              '独立私下交回 independent.json 原件和 review.json，等待协调人；不要打开另一人的意见或自行批准发布。\n')
    custody = {'schema': 'agent_e2e.flow04.custody.v1', 'coordinator_unique_id': None,
               'coordinator_signature': None, 'signed_at_utc': None, 'comparison_opened_at_utc': None,
               'reviewers': []}
    for role in (1, 2):
        custody['reviewers'].append({'reviewer_slot': f'reviewer-{role}', 'reviewer_unique_id': None,
             'identity_and_authorization_evidence': None, 'private_storage_and_collection_evidence': None,
             'independent_received_at_utc': None, 'independent_sha256': None,
             'phase_b_released_at_utc': None, 'review_received_at_utc': None, 'review_sha256': None,
             'blind_collection_confirmed': None})
    write(HERE / 'coordinator/custody.template.json', custody)
    write(HERE / 'coordinator/disputes.template.json', {'schema': 'agent_e2e.flow04.dispute.v1',
          'case_id': None, 'case_revision': None, 'case_content_sha256': None,
          'reviewer_1_submission_sha256': None, 'reviewer_2_submission_sha256': None,
          'disputed_items_and_evidence': None, 'third_reviewer_unique_id': None,
          'reviewed_at_utc': None, 'independent_ruling_and_evidence': None,
          'disposition': None, 'new_revision_or_round_reference': None, 'signature': None})
    distribution = []
    for role in (1, 2):
        packet = HERE / f'packets/reviewer-{role}'
        for phase, names in [('A', ['START.md', 'independent.json', 'facts']),
                             ('B', ['REVIEW.md', 'review.json', 'review'])]:
            path = HERE / f'distribution/reviewer-{role}-phase-{phase}.zip'
            path.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(path, 'x', zipfile.ZIP_DEFLATED) as archive:
                for name in names:
                    p = packet / name
                    for file in ([p] if p.is_file() else sorted(p.rglob('*'))):
                        if file.is_file():
                            archive.write(file, file.relative_to(packet).as_posix())
            distribution.append({'reviewer_slot': f'reviewer-{role}', 'phase': phase,
                                  'path': path.relative_to(HERE).as_posix(), 'sha256': sha(path)})
    write(HERE / 'manifest.json', {'schema': 'agent_e2e.flow04.preparation.v1',
          'status': 'WAITING_FOR_REAL_HUMAN_REVIEW', 'selected_count': len(rows), 'selected': rows,
          'development_pending_count': 30, 'gold_approved_count': 0, 'holdout_candidate_count': 10,
          'approved_catalog': None, 'automatic_publication_enabled': False,
          'source_catalog': {'path': baseline_path.relative_to(ROOT).as_posix(), 'sha256': sha(baseline_path)},
          'rubric_snapshot': {'path': snapshot_path.relative_to(ROOT).as_posix(), 'sha256': sha(snapshot_path)},
          'protocol': {'path': protocol.relative_to(ROOT).as_posix(), 'sha256': sha(protocol)},
          'distribution': distribution,
          'signature_limit': 'Offline syntax and binding checks cannot authenticate human identity or prove blindness; signed custody and actual authority verification remain mandatory.'})
    print(json.dumps({'prepared': IDS, 'real_human_signoffs': 0, 'approved': 0, 'model_calls': 0}))


if __name__ == '__main__':
    main()
