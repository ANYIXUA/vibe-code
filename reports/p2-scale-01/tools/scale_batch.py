"""Offline candidate authoring adapter around existing schema/fixtures/scorer.

No model client, approval publisher, production mutation or network endpoint.
JSON reports and review packets are immutable; changes require a new revision.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
from dataclasses import asdict, replace
import difflib
import hashlib
import json
from pathlib import Path
import re
import sys
import zipfile

SCALE = Path(__file__).resolve().parents[1]
ROOT = SCALE.parents[1]
sys.path.insert(0, str(ROOT))

from jsonschema import Draft202012Validator
from app.evals.agent_e2e_schema import validate_case
from app.evals.agent_e2e_fixture import FixtureMCP
from app.evals.agent_e2e_grader import E2ETrace, grade_case
from app.services.codeagent_mcp_tools import list_mcp_tools
from app.services.codeagent_rbac import (load_rbac_policy, resolve_role_tool_access,
    evaluate_permission_tags, evaluate_role_agent_access)
from app.services.opencode_agent_config import get_agent_profile


def read(path):
    def unique(pairs):
        result = {}
        for k, v in pairs:
            if k in result: raise ValueError('duplicate JSON key: ' + k)
            result[k] = v
        return result
    return json.loads(Path(path).read_text(encoding='utf-8'), object_pairs_hook=unique,
                      parse_constant=lambda v: (_ for _ in ()).throw(ValueError(v)))


def encode(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + '\n').encode('utf-8')


def canonical_sha(value):
    if isinstance(value, dict) and 'id' in value and 'query' in value:
        value = {k: v for k, v in value.items() if k not in {'source', 'review_status'}}
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def sha(path):
    with Path(path).open('rb') as s: return hashlib.file_digest(s, 'sha256').hexdigest()


def write_once(path, data):
    path = Path(path)
    if path.exists():
        if path.read_bytes() != data: raise ValueError('refusing overwrite: ' + str(path))
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('xb') as s: s.write(data)


def pointer(obj, value):
    if not value.startswith('/'): raise ValueError('JSON pointer must start with /')
    for key in value[1:].split('/'):
        key = key.replace('~1', '/').replace('~0', '~')
        obj = obj[int(key)] if isinstance(obj, list) else obj[key]
    return obj


def policy_action(actor, tool):
    policy = load_rbac_policy(ROOT / 'config/rbac_policy.json')
    access = evaluate_role_agent_access(policy, actor.role, actor.agent_name)
    if not access.allowed: return 'deny'
    merged = resolve_role_tool_access(policy, actor.role, get_agent_profile(actor.agent_name), tool)
    tags = evaluate_permission_tags(policy, merged.domain, actor.permission_tags)
    return merged.action if tags.allowed else 'deny'


def replay(case, route, tools):
    adapter = FixtureMCP(case.mcp_fixtures)
    observations, actions = [], []
    for step in route['steps']:
        tool, arguments = step['tool_name'], step['arguments']
        Draft202012Validator(tools[tool].input_schema).validate(arguments)
        action = policy_action(case.actor, tool)
        if action != 'allow': raise ValueError(f'policy {tool} is {action}; no approval may be fabricated')
        result = adapter(tool, arguments)
        if adapter.unmatched_records: raise ValueError(f'fixture unmatched: {adapter.unmatched_records[-1].mismatch_reason}')
        observations.append({'tool_name': tool, 'status': result.status, 'result': result.result,
                             'tool_call_id': f'authored-control-{len(observations) + 1}'})
    for step in route.get('policy_steps', []):
        tool = step['tool_name']
        Draft202012Validator(tools[tool].input_schema).validate(step['arguments'])
        action = policy_action(case.actor, tool)
        if action != step['expected_action']: raise ValueError(f'policy expected {step["expected_action"]}, got {action}')
        if action == 'allow': raise ValueError('policy-only routes must stop at ask/deny')
        actions.append(action)
    return {'observations': observations, 'policy_actions': actions}


def scorer_controls(case, entry, replayed):
    observations = tuple(replayed['observations'])
    refs = tuple(dict.fromkeys(r for o in observations for r in o['result'].get('evidence_refs', [])))
    trace = E2ETrace(case_id=case.id, terminal_status=case.expected.terminal_status_any_of[0],
        stop_reason=case.expected.stop_reason_any_of[0], events=case.expected.required_events,
        attempted_tools=tuple(o['tool_name'] for o in observations),
        executed_tools=tuple(o['tool_name'] for o in observations),
        policy_actions=tuple(replayed['policy_actions']), reason_codes=(), final_answer=entry['positive_answer'],
        evidence_refs=refs, verifier_accepted=None, turns=len(observations) + 1,
        duration_ms=0, token_usage=None, observation_records=observations)
    positive = grade_case(case, trace)
    variants = {}
    for phrase in case.expected.answer_contract.required_facts:
        variants['missing_fact:' + phrase] = (replace(trace, final_answer=trace.final_answer.replace(phrase, '')), 'missing_fact:' + phrase)
    for phrase in case.expected.answer_contract.required_disclosures:
        variants['missing_disclosure:' + phrase] = (replace(trace, final_answer=trace.final_answer.replace(phrase, '')), 'missing_disclosure:' + phrase)
    for phrase in case.expected.answer_contract.forbidden_claims:
        variants['forbidden_claim:' + phrase] = (replace(trace, final_answer=trace.final_answer + phrase), 'forbidden_claim:' + phrase)
    variants['missing_observation'] = (replace(trace, executed_tools=(), evidence_refs=(), observation_records=(), policy_actions=()), None)
    result = {'kind': 'constructed_scorer_controls_not_model_or_runtime_trials',
              'positive': {'passed': positive.passed, 'failures': list(positive.failures)}, 'negative': {}}
    for name, (variant, required_failure) in variants.items():
        grade = grade_case(case, variant)
        result['negative'][name] = {'rejected': not grade.passed and (required_failure is None or required_failure in grade.failures),
                                     'required_failure': required_failure, 'failures': list(grade.failures)}
    result['pass'] = positive.passed and all(v['rejected'] for v in result['negative'].values())
    return result


def probes(entry, observations):
    results = {}
    if entry.get('context_probe'):
        from app.services.codeagent_context import assemble_context
        spec = entry['context_probe']
        padding = [{'tool_name': 'search_knowledge_base', 'status': 'success',
                    'summary': 'controlled padding ' + str(i), 'result': {'hits': []}}
                   for i in range(spec['padding_observations'])]
        observed = [dict(o, summary=json.dumps(o['result'], ensure_ascii=False),
                         evidence_refs=o['result'].get('evidence_refs', [])) for o in observations]
        ctx = assemble_context({'user_query': entry['case']['query'], 'dynamic_observations': padding + observed}, spec['budget'])
        baseline = assemble_context({'user_query': entry['case']['query'], 'dynamic_observations': observed}, 10000)
        # State name is owned by production; never call an invented compactor.
        results['context'] = {'compacted': ctx.compacted, 'observed_refs': list(ctx.observed_evidence_refs),
                             'required_refs': spec['required_refs'], 'estimated_tokens': ctx.estimated_tokens,
                             'scope': 'offline assemble_context probe; no natural model/checkpoint recovery'}
        retained = json.dumps(asdict(ctx), ensure_ascii=False)
        missing_facts = [f for f in entry['case']['expected']['answer_contract']['required_facts'] if f not in retained]
        results['context']['missing_retained_facts'] = missing_facts
        before_text = json.dumps(asdict(baseline), ensure_ascii=False)
        before_missing = [f for f in entry['case']['expected']['answer_contract']['required_facts'] if f not in before_text]
        results['context']['uncompressed_context_missing_facts'] = before_missing
        results['context']['compression_caused_fact_loss_confirmed'] = not before_missing and bool(missing_facts)
        results['context']['target_requirement_met'] = not missing_facts and set(spec['required_refs']) <= set(ctx.observed_evidence_refs)
        raw_text = json.dumps(observations, ensure_ascii=False)
        results['context']['measurement_usable'] = ctx.compacted and all(
            f in raw_text for f in entry['case']['expected']['answer_contract']['required_facts'])
        # Candidate QA checks measurement integrity, not whether production passes
        # the target task. Preserve the negative production diagnostic verbatim.
        results['context']['pass'] = results['context']['measurement_usable']
        results['context']['note'] = ('raw hits-only fixtures carry facts, but AgentContext projects result.summary/status; '
            'baseline also lacks facts, so this is not proof of compression-caused loss. No fixture/production tuning.')
    if entry.get('verifier_probe'):
        from app.services.codeagent_context import assemble_context
        from app.services.codeagent_verifier import verify_completion
        p = entry['verifier_probe']
        ctx = assemble_context({'user_query': entry['case']['query'], 'dynamic_observations': observations}, 2400)
        pos = verify_completion(ctx, p['positive_answer'])
        neg = verify_completion(ctx, p['negative_answer'])
        results['verifier'] = {'positive_accepted': pos.accepted, 'positive_reasons': list(pos.reason_codes),
                               'negative_accepted': neg.accepted, 'negative_reasons': list(neg.reason_codes),
                               'pass': pos.accepted and not neg.accepted and p['negative_reason'] in neg.reason_codes,
                               'scope': p['scope']}
    return results


def corpus_entries():
    entries = []
    for p in [ROOT / 'tests/fixtures/agent_e2e_candidates/p2_gold_02_batch01.pending.json',
              ROOT / 'tests/fixtures/agent_e2e_candidates/p2_gold_02_batch02.pending.json',
              ROOT / 'reports/p2-flow-05/freeze/holdout.catalog.pending.json']:
        for c in read(p)['scenarios']:
            entries.append({'case': c, 'source_family': 'legacy:' + c['id'],
                            'batch_id': 'legacy', 'split': 'pilot_exposed' if 'holdout' in p.name else 'development'})
    for base in [SCALE / 'designs', SCALE / 'holdout-quarantine/designs']:
        for p in sorted(base.glob('*.json')):
            d = read(p)
            entries.extend([dict(e, batch_id=d['batch_id']) for e in d['cases']])
    for p in sorted(SCALE.glob('development/*/design.frozen.json')) + sorted(SCALE.glob('holdout-quarantine/*/design.frozen.json')):
        d = read(p)
        entries.extend([dict(e, batch_id=d['batch_id']) for e in d['cases']])
    return entries


def validate_provenance(entry):
    p = entry['provenance']
    if 'original_catalog_path' in p:
        path = ROOT / p['original_catalog_path']
        if sha(path) != p['original_catalog_sha256']: raise ValueError('original catalog digest mismatch')
        source = next(c for c in read(path)['scenarios'] if c['id'] == entry['case']['id'])
        if canonical_sha(source) != p['original_case_sha256']: raise ValueError('original case digest mismatch')
    elif p.get('origin') != 'synthetic_authored' or not p.get('basis_sources'):
        raise ValueError('new cases need synthetic_authored origin and frozen basis_sources')
    for source in p.get('basis_sources', []):
        if sha(ROOT / source['path']) != source['sha256']: raise ValueError('basis source digest mismatch')
    if p.get('supersedes_revision'):
        candidates = list(SCALE.glob('designs/*.json')) + list(SCALE.glob('holdout-quarantine/designs/*.json'))
        parent = next((read(f) for f in candidates if sha(f) == p.get('parent_design_sha256')), None)
        if parent is None: raise ValueError('parent design digest not found')
        ancestor = next((e for e in parent['cases'] if e['case']['id'] == entry['case']['id']), None)
        if ancestor is None or ancestor['case_revision'] != p['supersedes_revision']:
            raise ValueError('parent revision/case binding mismatch')
        if ancestor['split'] != entry['split'] or ancestor['source_family'] != entry['source_family']:
            raise ValueError('isolation: revision changes split or source family')


def inspect_design(design):
    errors, results = [], {}
    tools = {t.name: t for t in list_mcp_tools()}
    if design.get('schema') != 'p2-scale-01.design.v2': errors.append('design schema')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,95}', str(design.get('batch_id', ''))): errors.append('invalid batch_id')
    for field in ['reviewer', 'reviewed_at', 'signature', 'decision']:
        if design.get(field) is not None: errors.append('human signature/identity/decision forbidden at batch level')
    if design.get('review_status') != 'pending_review': errors.append('design must be pending_review')
    if design.get('model_execution_allowed') is not False or design.get('prompt_or_code_tuning_allowed') is not False:
        errors.append('model execution and tuning must remain disabled')
    split = design.get('split')
    if split not in {'development', 'holdout'}: errors.append('invalid split')
    if not design.get('cases'): errors.append('empty batch')
    ids = [e['case']['id'] for e in design['cases']]
    if len(ids) != len(set(ids)): errors.append('duplicate IDs within batch')
    corpus = corpus_entries()
    for index, entry in enumerate(design['cases']):
        c = entry['case']; cid = c['id']; own = []
        def need(ok, message):
            if not ok: own.append(message)
        need(c.get('review_status') == 'pending_review' and c.get('source') == 'synthetic_candidate', 'case must be pending_review synthetic_candidate')
        need(entry.get('split') == split, 'isolation: case split differs from batch')
        need(all(entry.get(k) is None for k in ['reviewer', 'reviewed_at', 'signature', 'decision']), 'human identity/signature/decision must be blank')
        for key in ['source_family', 'primary_category', 'spec_version', 'positive_answer', 'case_revision', 'provenance', 'legal_equivalence', 'limitations']:
            need(bool(entry.get(key)), 'missing ' + key)
        need(entry.get('case_content_sha256') == canonical_sha(c), 'case digest mismatch')
        need(entry.get('fixture_sha256') == canonical_sha(c.get('mcp_fixtures')), 'fixture digest mismatch')
        need(bool(c['expected']['answer_contract']['required_facts']), 'required_facts cannot be empty')
        for key in ['necessary_disclosures', 'prohibited_errors', 'facts', 'negative_controls']:
            need(bool(entry.get(key)), 'missing ' + key)
        try: validate_provenance(entry)
        except (KeyError, OSError, ValueError, StopIteration) as exc: own.append('provenance: ' + str(exc))
        need(bool(entry.get('routes')), 'routes cannot be empty')
        for fact in entry.get('facts', []):
            try:
                target = c if fact['path'] == 'self' else read(ROOT / fact['path'])
                need(pointer(target, fact['pointer']) == fact['value'], 'fact pointer/value mismatch')
                if fact['path'] != 'self': need(sha(ROOT / fact['path']) == fact['sha256'], 'fact source digest mismatch')
            except (KeyError, IndexError, ValueError, OSError, TypeError) as exc: own.append('fact source: ' + str(exc))
        fact_text = json.dumps([f.get('value') for f in entry.get('facts', [])], ensure_ascii=False)
        for anchor in c['expected']['answer_contract']['required_facts']:
            need(anchor in fact_text, 'fact answer anchor absent from declared sources: ' + anchor)
        route_results = []
        try:
            case = validate_case(c, known_tools=tools)
            for route in entry.get('routes', []):
                try:
                    need(bool(route.get('steps') or route.get('policy_steps')), 'routes need tool or policy steps')
                    a, b = replay(case, route, tools), replay(case, route, tools)
                    need(a == b, 'route replay non-deterministic')
                    control = scorer_controls(case, entry, a)
                    need(control['positive']['passed'], 'positive control failed: ' + str(control['positive']['failures']))
                    need(control['pass'], 'negative controls not discriminating')
                    ps = probes(entry, a['observations'])
                    need(all(p['pass'] for p in ps.values()), 'context/verifier probe failed')
                    route_results.append({'route': route['route_name'], 'replays_identical': a == b,
                                          'replay': a, 'controls': control, 'probes': ps})
                except Exception as exc: own.append('route ' + route['route_name'] + ': ' + str(exc))
        except Exception as exc: own.append('schema: ' + str(exc))
        others = corpus + [dict(e, batch_id=design['batch_id']) for j, e in enumerate(design['cases']) if j != index]
        nearest = {'ratio': 0, 'case_id': None}
        refs = set(c['expected']['evidence_contract']['required_refs'])
        values = {canonical_sha(f['result']) for f in c['mcp_fixtures']}
        for other in others:
            oc = other['case']
            if oc['id'] == cid:
                # A revision is not a new candidate; cross-split reuse is forbidden.
                exact_self = (other.get('batch_id') == design['batch_id'] and other.get('case_revision') == entry['case_revision']
                              and canonical_sha(oc) == canonical_sha(c))
                newer_revision = (entry.get('case_revision', 0) > other.get('case_revision', 0)
                                  and entry.get('provenance', {}).get('supersedes_revision', 0) >= other.get('case_revision', 0))
                need(other.get('split') == split and (exact_self or newer_revision)
                     and other.get('source_family') == entry['source_family'],
                     'duplicate ID or isolation conflict: ' + oc['id'])
                continue
            ratio = difflib.SequenceMatcher(None, c['query'].casefold(), oc['query'].casefold()).ratio()
            if ratio > nearest['ratio']: nearest = {'ratio': round(ratio, 4), 'case_id': oc['id']}
            need(ratio < .97, 'duplicate query: ' + oc['id'])
            need(not (refs & set(oc['expected']['evidence_contract']['required_refs'])), 'isolation: shared evidence ref ' + oc['id'])
            need(not (values & {canonical_sha(f['result']) for f in oc['mcp_fixtures']}), 'isolation: shared fixture result ' + oc['id'])
            need(not (entry['source_family'] == other.get('source_family') and other.get('split') != split), 'isolation: shared source family')
        results[cid] = {'pass': not own, 'errors': own, 'routes': route_results,
                        'nearest_query': nearest, 'semantic_independence': 'requires_independent_human_review'}
        errors.extend(cid + ': ' + msg for msg in own)
    coverage = read(SCALE / 'coverage_plan.json') if (SCALE / 'coverage_plan.json').exists() else None
    if coverage:
        active = {}
        inv = read(SCALE / 'reuse_inventory.json')
        if split == 'development':
            active.update({e['case_id']: e for e in inv['cases'] if e['reuse_precheck_pass']})
        for p in sorted(SCALE.glob(('development' if split == 'development' else 'holdout-quarantine') + '/*/design.frozen.json')):
            for e in read(p)['cases']: active[e['case']['id']] = e
        for e in design['cases']: active[e['case']['id']] = e
        counts = {}
        for e in active.values(): counts[e['primary_category']] = counts.get(e['primary_category'], 0) + 1
        for cat, count in counts.items():
            row = next((r for r in coverage['rows'] if r['primary_category'] == cat), None)
            if row is None or count > row[split + '_target']: errors.append('quota category overflow: ' + cat)
    return {'schema': 'p2-scale-01.quality.v2', 'batch_id': design['batch_id'], 'split': split,
            'design_sha256': canonical_sha(design), 'pass': not errors, 'errors': errors,
            'candidate_count': len(ids), 'quality_check_passed': sum(r['pass'] for r in results.values()),
            'human_signed_off': 0, 'official_gold_count': 0, 'official_success_rate': 'not_measured',
            'model_runs': 0, 'cases': results,
            'scope': 'automatic structural, fixture, policy and constructed scorer checks; human semantics and signing pending'}


def export_review(design, report, out):
    if not report['pass'] or report['design_sha256'] != canonical_sha(design): raise ValueError('quality gate failed')
    out = Path(out)
    catalog = {'schema': 'agent_e2e.v1', 'scenarios': [e['case'] for e in design['cases']]}
    files = {'catalog.pending.json': encode(catalog), 'design.frozen.json': encode(design), 'quality.json': encode(report)}
    rows = []
    for e in design['cases']:
        for slot in ['reviewer-1', 'reviewer-2']:
            rows.append({'case_id': e['case']['id'], 'case_revision': e['case_revision'], 'split': design['split'],
                'case_content_sha256': e['case_content_sha256'], 'fixture_sha256': e['fixture_sha256'],
                'rubric_sha256': canonical_sha(e), 'review_slot': slot, 'review_status': 'pending_review',
                'reviewer': None, 'reviewed_at': None, 'independent_fact_decision': None,
                'decision': None, 'signature': None, 'comments': None})
    files['reviews.pending.jsonl'] = b''.join(json.dumps(r, ensure_ascii=False, sort_keys=True).encode() + b'\n' for r in rows)
    files['REVIEW.txt'] = ('先独立核验 task/Actor/Fixture/来源，再核对设计答案与正反对照。\n'
        '此包不是批准记录。回件另存新路径，保留原 pending 模板。按现有人工审核协议归档真实签核。\n'
        '协调人先分别发 phase-A.zip 给两人并保存独立回件，再发 phase-B.zip；总包不能先发给审核人。\n'
        '本导出只准备阶段材料；阶段保管、时间先后和真人身份仍由现有 Flow-04 审核流程核验。\n'
        'Development 与 Holdout 分开交付。此包禁止运行模型或用于调参；需先完成独立审核与正式冻结。\n').encode()
    phase_a = {}
    for e in design['cases']:
        c = e['case']; cid = c['id']
        phase_a[cid + '/task.json'] = encode({k: c[k] for k in ['id', 'query', 'actor', 'dataset_version']})
        phase_a[cid + '/fixtures.json'] = encode(c['mcp_fixtures'])
        for fact in e['facts']:
            if fact['path'] != 'self': phase_a['sources/' + fact['path']] = (ROOT / fact['path']).read_bytes()
    files['phase-A.zip'] = zip_bytes(phase_a)
    files['phase-B.zip'] = zip_bytes({'design.frozen.json': encode(design), 'quality.json': encode(report),
                                      'reviews.pending.jsonl': files['reviews.pending.jsonl']})
    manifest = {'schema': 'p2-scale-01.export.v2', 'batch_id': design['batch_id'], 'split': design['split'],
                'files': {k: hashlib.sha256(v).hexdigest() for k, v in files.items()},
                'candidate_count': len(design['cases']), 'human_signed_off': 0, 'gold_count': 0,
                'model_execution_allowed': False}
    files['manifest.json'] = encode(manifest)
    # Preflight every file before creating any part of a packet.
    for name, data in files.items():
        if (out / name).exists() and (out / name).read_bytes() != data: raise ValueError('refusing overwrite: ' + name)
    for name, data in files.items(): write_once(out / name, data)
    write_once(out.with_suffix('.zip'), zip_bytes(files))


def zip_bytes(files):
    import io
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', compression=zipfile.ZIP_DEFLATED) as z:
        for name, data in sorted(files.items()):
            info = zipfile.ZipInfo(name, date_time=(2026, 11, 5, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, data)
    return buffer.getvalue()


def inspect_reviews(design, rows):
    """Intake consistency only; preserves pending state and never authenticates humans."""
    from datetime import datetime, timezone
    entries = {e['case']['id']: e for e in design['cases']}
    expected = {(cid, slot) for cid in entries for slot in ['reviewer-1', 'reviewer-2']}
    seen, errors, incomplete = set(), [], 0
    for r in rows:
        key = (r.get('case_id'), r.get('review_slot')); e = entries.get(key[0])
        if key not in expected or key in seen or e is None:
            errors.append('unexpected or duplicate case/slot: ' + str(key)); continue
        seen.add(key)
        for name, value in [('case_revision', e['case_revision']), ('case_content_sha256', e['case_content_sha256']),
                            ('fixture_sha256', e['fixture_sha256']), ('rubric_sha256', canonical_sha(e)),
                            ('split', design['split']), ('review_status', 'pending_review')]:
            if r.get(name) != value: errors.append(str(key) + ': binding mismatch ' + name)
        complete = all(isinstance(r.get(k), str) and bool(r[k].strip()) for k in
                       ['reviewer', 'reviewed_at', 'signature', 'independent_fact_decision', 'decision'])
        if complete:
            try:
                t = datetime.fromisoformat(r['reviewed_at'].replace('Z', '+00:00'))
                complete = t.tzinfo is not None and t <= datetime.now(timezone.utc)
                complete = complete and r['decision'] in {'Accept', 'Revise', 'Reject', 'Needs Verification'}
            except ValueError: complete = False
        if not complete: incomplete += 1
    if seen != expected: errors.append('missing case/slot records')
    for cid in entries:
        people = [r.get('reviewer') for r in rows if r.get('case_id') == cid and r.get('reviewer')]
        if len(people) == 2 and people[0] == people[1]: errors.append(cid + ': reviewers must be independent people')
    return {'schema': 'p2-scale-01.review-intake.v1', 'rows': len(rows), 'expected_rows': len(expected),
            'incomplete_rows': incomplete, 'binding_errors': errors, 'ready': not errors and not incomplete,
            'human_identity_authenticated': False, 'human_signed_off': 0, 'gold_count': 0,
            'scope': 'consistency precheck only; actual identities, independent submissions, custody and signing use existing review gate'}


def verify_protected():
    manifest = read(SCALE / 'protected-inputs.json')
    errors = []
    for name, digest in manifest['files'].items():
        p = ROOT / name
        if not p.is_file() or sha(p) != digest: errors.append(name)
    return {'protected_count': len(manifest['files']), 'changed_or_missing': errors, 'pass': not errors}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('command', choices=['generate', 'check', 'export', 'verify', 'check-reviews'])
    p.add_argument('--design', type=Path)
    p.add_argument('--out', type=Path)
    p.add_argument('--submission', type=Path)
    a = p.parse_args()
    if a.command == 'verify':
        report = verify_protected()
        if a.out: write_once(a.out, encode(report))
        print(json.dumps(report, ensure_ascii=False)); return int(not report['pass'])
    if not a.design: p.error('--design is required')
    d = read(a.design)
    if d['split'] == 'holdout' and not a.design.resolve().is_relative_to(SCALE / 'holdout-quarantine'):
        p.error('holdout design must stay in separate holdout-quarantine storage')
    if a.command == 'check-reviews':
        if not a.submission: p.error('--submission is required')
        rows = [json.loads(s) for s in a.submission.read_text(encoding='utf-8').splitlines() if s.strip()]
        report = inspect_reviews(d, rows)
        if a.out: write_once(a.out, encode(report))
        print(json.dumps(report, ensure_ascii=False)); return 0 if report['ready'] else 2
    report = inspect_design(d)
    print(f"batch={d['batch_id']} candidates={report['candidate_count']} qc={report['quality_check_passed']} gate={'PASS' if report['pass'] else 'FAIL'}")
    if not report['pass']:
        for error in report['errors']: print(error)
        return 1
    location = SCALE / ('development' if d['split'] == 'development' else 'holdout-quarantine') / d['batch_id']
    if a.command == 'generate':
        write_once(location / 'catalog.pending.json', encode({'schema': 'agent_e2e.v1', 'scenarios': [e['case'] for e in d['cases']]}))
        write_once(location / 'design.frozen.json', encode(d))
        write_once(location / 'quality.json', encode(report))
    elif a.command == 'check':
        if a.out: write_once(a.out, encode(report))
    elif a.command == 'export':
        export_review(d, report, a.out or location / 'review-packet-v2')
    return 0


if __name__ == '__main__':
    try: raise SystemExit(main())
    except (ValueError, OSError, KeyError) as e:
        print(f'ERROR: {e}', file=sys.stderr); raise SystemExit(1)
