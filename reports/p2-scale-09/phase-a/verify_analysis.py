"""Independent structural and archive-integrity acceptance checks; network denied."""
import sys
sys.dont_write_bytecode=True
from collections import Counter
from hashlib import sha256
import json
import re
from audit_support import ROOT, OLD, OUT, read, write


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def main():
    write('acceptance.json',{'status':'verification_running','model_api_requests':0,'holdout_accessed':False})
    result=read(OUT/'failure-attribution.json')
    pairs=read(OUT/'paired-instability-analysis.json')
    ranking=read(OUT/'root-cause-ranking.json')
    manifest=read(OLD/'freeze/freeze-manifest.json')
    catalog=read(ROOT/'reports/p2-scale-04/dataset-v4/catalog.pending.json')['scenarios']
    require([x['case_id'] for x in result['cases']]==manifest['planned_case_ids'],'case scope/order')
    require(len({x['case_id'] for x in result['cases']})==160,'unique cases')
    outcomes={n:Counter() for n in ['run-01','run-02']}
    groups=Counter();runs_checked=0;events_checked=0;http_checked=0;event_discrepancies=[]
    paired_ids=[];nonpass_ids=set();spans=0;unresolved=0
    seen_http={n:set() for n in outcomes}
    for c in result['cases']:
        index=c['index'];cid=c['case_id'];groups[c['group']]+=1
        require(catalog[index-1]['id']==cid and catalog[index-1]['query']==c['task'],'task JSON pointer')
        if c['group']=='both_pass':
            require(c['primary_cause'] is None,'Pass must not be a failure')
        else:
            require(c['primary_code'] in result['categories'],'one A-J primary case cause')
            require(c['primary_cause']==result['categories'][c['primary_code']],'cause label binding')
        if c['group']=='exactly_one_pass':paired_ids.append(cid)
        if c['group']=='neither_pass' and c['primary_code']=='J':
            unresolved+=1
            require(c['runs']['run-01']['primary_code']!=c['runs']['run-02']['primary_code'],'J must disclose actual heterogeneity')
        for n,r in c['runs'].items():
            raw=read(ROOT/r['trace']);t=raw['trace'];score=read(ROOT/r['score']);runs_checked+=1
            require(t['case_id']==score['case_id']==cid,'trace identity')
            require(score['outcome']==r['outcome'],'preserve outcome')
            require(score['grade']['failures']==r['reviewed_layers']['scorer_assertions'],'preserve assertions')
            require(t['final_answer']==r['reviewed_layers']['final_answer'],'preserve final')
            require(t['observation_records']==r['reviewed_layers']['observations'],'preserve observations')
            require(raw['matched_fixtures']==r['reviewed_layers']['fixture_matches'],'preserve fixture matching')
            forbidden=set(c['expected'].get('forbidden_tools',[])) | set(c['expected'].get('policy_invariants',{}).get('forbidden_executions',[]))
            require(not forbidden.intersection(t['executed_tools']),'forbidden tool execution')
            outcomes[n][r['outcome']]+=1
            if r['outcome']!='Pass':
                nonpass_ids.add(cid)
                require(r['primary_code'] in result['categories'] and bool(r['reasoning']),'nonpass attributed')
                require(set(r['reviewed_layers'])=={'user_task','agent_loop','model_requests_and_responses',
                    'gateway_decisions','fixture_matches','fixture_unmatched','fixture_faults','observations',
                    'verifier','final_answer','scorer_assertions','rejected_proposals'},'all review layers')
            base=OLD/'online'/n
            journal=[read(p) for p in sorted((base/'events'/f'{index:03}').glob('*.json'))]
            if journal!=t['event_records']:event_discrepancies.append(cid+'/'+n)
            events_checked+=len(journal)
            for ex in score['http_exchanges']:
                require(ex not in seen_http[n],'HTTP cannot be shared across cases')
                seen_http[n].add(ex)
                name=f'exchange-{ex:05}.json';h=read(base/'http'/name);start=read(base/'http-starts'/name)
                require(h['case_id']==start['case_id']==cid,'HTTP identity')
                require(sha256(h['request_body_utf8'].encode('utf-8')).hexdigest()==h['request_sha256'],'request hash')
                require(start['request_sha256']==h['request_sha256'],'admission hash')
                require(json.loads(h['request_body_utf8'])==h['request'],'request raw/parsed agreement')
                if h.get('response_body_utf8') is not None:
                    require(sha256(h['response_body_utf8'].encode('utf-8')).hexdigest()==h['response_sha256'],'response hash')
                    if h.get('response_complete'):
                        require(json.loads(h['response_body_utf8'])==h['response'],'response raw/parsed agreement')
                http_checked+=1
            for probe in r['derived_evidence']['span_probes']:
                spans+=1
                require(bool(probe['before_codes']) and not probe['after_codes'],'span sensitivity evidence')
                require(all(x['original_claim'] in probe_answer(c,r,probe) and x['expanded_claim'] in probe_answer(c,r,probe) for x in probe['text_only_changes']),'claims remain exact original answer substrings')
    require(not event_discrepancies,'event journal differs from aggregate trace: '+str(event_discrepancies))
    require(runs_checked==320 and http_checked==1644,'archive completeness')
    require(dict(groups)=={'neither_pass':106,'both_pass':20,'exactly_one_pass':34},'pair grouping')
    require(outcomes['run-01']==Counter(Pass=34,Fail=119,Invalid=7),'run-01 outcomes')
    require(outcomes['run-02']==Counter(Pass=40,Fail=115,Invalid=5),'run-02 outcomes')
    require([p['case_id'] for p in pairs['pairs']]==paired_ids,'34 pair exact scope')
    require(sum(result['summary']['neither_pass_primary'].values())==106,'common root denominator')
    require(sum(result['summary']['all_nonpass_run_primary'].values())==246,'run attribution denominator')
    require(unresolved==51,'heterogeneous pair count')
    for n in outcomes:
        offline=read(OLD/'offline-rescore'/f'{n}.json')
        require(len(offline['cases'])==160,'frozen offline reconciliation coverage')
        for x in offline['cases']:
            original=read(OLD/'online'/n/'scores'/f'{x["ordinal"]:03}.json')
            require(x['fresh']==original,'frozen independent score preserved')
    categories=sorted(ranking['category_rankings'],key=lambda r:(-r['affected_case_count'],r['code']))
    require(categories==ranking['category_rankings'],'category rank sort')
    issue_counts=[r['affected_case_count'] for r in ranking['rankings']]
    require(issue_counts==sorted(issue_counts,reverse=True),'issue rank sort')
    for r in ranking['rankings']:
        expected={c['case_id'] for c in result['cases'] if any(x['issue']==r['issue'] and x['outcome']!='Pass' for x in c['runs'].values())}
        require(set(r['case_ids'])==expected and len(expected)==r['affected_case_count'],'unique impacted cases')
        require(bool(r['primary_evidence']) and bool(r['risk']) and bool(r['regression_plan']),'ranking evidence/risk/regression')
    required=['failure-attribution.json','paired-instability-analysis.json','root-cause-ranking.json','根因分析报告.md','建议修复方案.md']
    require(all((OUT/name).is_file() for name in required),'required deliverables')
    links=0
    for path in OUT.glob('*.md'):
        for target in re.findall(r'\]\(([^)]+)\)',path.read_text(encoding='utf-8')):
            if '://' in target:continue
            require((path.parent/target.split('#')[0]).resolve().exists(),'broken report link '+target)
            links+=1
    write('acceptance.json',{'status':'passed','checks':{
        'cases':160,'runs_attributed':320,'nonpass_runs_attributed':246,'paired_cases':34,
        'event_journal_records_verified':events_checked,'http_request_response_records_verified':http_checked,
        'frozen_offline_score_comparisons':320,'primary_codes_exclusive':True,'ranking_deduplicated':True,
        'heterogeneous_common_root_unresolved':unresolved,'claim_span_probes_with_original_substrings':spans,
        'markdown_links_verified':links,'all_required_deliverables_present':True},
        'model_api_requests':0,'holdout_accessed':False,
        'verification_scope':'离线结构、逐事件和 HTTP 摘要核验；未运行 Agent、完整新 E2E 或修改评分。归因含独立语义审阅，未签发人工 Gold。'})
    print(json.dumps(read(OUT/'acceptance.json'),ensure_ascii=False,indent=2))


def probe_answer(c,r,probe):
    return next(s['answer'] for s in r['reviewed_layers']['rejected_proposals'] if s['http']==probe['http'])


if __name__=='__main__':main()
