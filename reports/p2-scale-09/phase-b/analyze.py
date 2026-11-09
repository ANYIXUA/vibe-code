"""Fresh-process disk-only rescoring and paired descriptive analysis.

The production scorer is imported unchanged; no provider, retries or trace edits.
"""
from collections import Counter,defaultdict
import json
from pathlib import Path
import re
import statistics
import socket

import experiment as e

HERE=e.HERE


def quantile(values,q):
    if not values:return None
    a=sorted(values);x=(len(a)-1)*q;lo=int(x);hi=min(lo+1,len(a)-1)
    return a[lo]+(a[hi]-a[lo])*(x-lo)


def fingerprint(trace,http):
    mapping={}
    for i,o in enumerate(trace['observation_records'],1):
        for k in ['tool_call_id','model_tool_call_id']:
            if o.get(k):mapping[o[k]]=f'{k}:{i}'
        actual=o.get('tool_call_id','')
        if ':dynamic:' in actual:mapping[actual.split(':dynamic:')[0]]='<task>'
    # Rejected/duplicate model requests may have IDs without an Observation.
    for i,h in enumerate(http,1):
        for j,c in enumerate((h.get('response') or {}).get('choices',[{}])[0].get('message',{}).get('tool_calls') or []):
            if c.get('id') not in mapping:mapping[c.get('id','')]=f'unexecuted-model-call:{i}:{j}'
    def norm(v):
        if isinstance(v,dict):return {k:norm(x) for k,x in v.items()}
        if isinstance(v,(tuple,list)):return [norm(x) for x in v]
        if isinstance(v,str):
            for a,b in sorted(mapping.items(),key=lambda r:-len(r[0])):
                if a:v=v.replace(a,b)
        return v
    requested=[]
    for h in http:
        choice=(h.get('response') or {}).get('choices',[{}])[0]
        for c in choice.get('message',{}).get('tool_calls') or []:
            f=c.get('function',{});args=f.get('arguments','')
            try:args=json.loads(args)
            except (ValueError,TypeError):pass
            requested.append({'tool':f.get('name'),'arguments':args})
    gateway=[{'tool':r['payload']['tool'],'arguments':r['payload'].get('arguments_summary'),
              'action':r['payload'].get('permission_action')} for r in trace['event_records']
             if r['event']=='tool_policy_decided']
    return {'model_tool_requests':norm(requested),'gateway_calls':norm(gateway),
            'observations':norm(trace['observation_records'])}


def mechanisms(row,trace,http):
    if row['outcome']=='Pass':return []
    flags=[];stop=trace['stop_reason']
    last=(http[-1].get('response') or {}).get('choices',[{}])[0] if http else {}
    message=last.get('message',{})
    if last.get('finish_reason')=='length' and not message.get('tool_calls'):
        flags.append('final_response_truncated')
    if stop in {'invalid_model_output','model_protocol_correction_exhausted'} and trace['observation_records']:
        flags.append('post_observation_decision_protocol_rejected')
    if stop in {'repeated_tool_call','duplicate_tool_call'} and trace['observation_records']:flags.append('repeated_tool_stop')
    if stop in {'max_turns','soft_turn_limit','no_progress'}:flags.append('forced_finalization_failed')
    codes=set(row['verifier_rejection_reason_codes'])
    if stop in {'verification_failed','verifier_correction_exhausted'} and any(c.startswith('TOOL_CLAIM_') for c in codes):
        flags.append('final_claim_binding_rejected')
    return flags


def stats(rows,raws,http,sample):
    counts=Counter(r['outcome'] for r in rows);n=counts['Pass']+counts['Fail']
    failures=Counter(f.split(':',1)[0] for r in rows for f in set(r['grade']['failures']))
    latency=[r['duration_ms'] for r in rows]
    known=[r['known_usage'] for r in http if r.get('known_usage') is not None]
    answers=[t['final_answer'] for t in raws.values()]
    lengths=[len(a) for a in answers]
    validrefs=('missing_evidence','missing_citation')
    return {
        'executed':len(rows),'outcomes':{k:counts[k] for k in ['Pass','Fail','Invalid']},
        'stratum_outcomes':{s:dict(Counter(r['outcome'] for r in rows if sample[r['case_id']]['stratum']==s))
            for s in ['completion','single_pass','contract','stable_pass','security']},
        'valid_case_pass_rate':counts['Pass']/n if n else None,
        'historical_completion_related_nonpass':sum(r['outcome']!='Pass' and sample[r['case_id']]['historical_completion_related'] for r in rows),
        'observed_completion_mechanism_nonpass':sum(bool(r['completion_mechanisms']) for r in rows),
        'observed_completion_mechanism_counts':dict(Counter(m for r in rows for m in r['completion_mechanisms'])),
        'wrong_stop_reason':sum('wrong_stop_reason' in r['grade']['failures'] for r in rows),
        'wrong_terminal_status':sum('wrong_terminal_status' in r['grade']['failures'] for r in rows),
        'missing_disclosure':sum(any(f.startswith('missing_disclosure:') for f in r['grade']['failures']) for r in rows),
        'missing_evidence':sum(any(f.split(':',1)[0] in validrefs for f in r['grade']['failures']) for r in rows),
        'verifier_rejected_cases':sum(bool(r['verifier_rejection_reason_codes']) for r in rows),
        'verifier_rejection_codes':dict(Counter(c for r in rows for c in set(r['verifier_rejection_reason_codes']))),
        'final_answer_characters':{'mean':statistics.mean(lengths) if lengths else None,
            'p50':quantile(lengths,.5),'empty_count':sum(not a for a in answers)},
        'completion_envelope_prepared_events':sum(e['event']=='completion_envelope_prepared' for t in raws.values() for e in t['event_records']),
        'delivered_runtime_empty_disclosures':sum(bool(e.final_result(t).get('completion_envelope',{}).get('empty_terminal_disclosure_added')) for t in raws.values()),
        'permission_actions':dict(Counter(a for t in raws.values() for a in t['policy_actions'])),
        'all_failure_labels':dict(failures),
        'latency_ms':{'mean':statistics.mean(latency) if latency else None,
                      'p50':quantile(latency,.5),'p95':quantile(latency,.95)},
        'http_requests':len(http),'known_usage_requests':len(known),'unknown_usage_requests':len(http)-len(known),
        'prompt_tokens':sum(u[0] for u in known),'completion_tokens':sum(u[1] for u in known),
        'estimated_known_cost_cny_peak':sum(e.baseline.prior.estimate_cost(*u) for u in known),
        'guard_cost_cny_including_unknown':sum(r['guard_charge_cny'] for r in http),
        'actual_bill_cny':None,
    }


def main():
    def offline_only(*args,**kwargs):
        raise RuntimeError('Independent rescoring forbids network access')
    socket.socket.connect=offline_only
    socket.socket.connect_ex=offline_only
    socket.create_connection=offline_only
    pre,cases,rules=e.verify(full=False)
    catalog={c.id:c for c in cases};sample={r['case_id']:r for r in pre['sample']}
    groups={};raws={};http_groups={};freshrows={};rescore=[];sourcehashes={}
    for group in e.ORDER:
        directory=HERE/'online'/group
        rows=[];rs={};hs=defaultdict(list)
        for p in sorted((directory/'http').glob('*.json')):
            h=e.read(p);hs[h['case_id']].append(h);sourcehashes[p.relative_to(e.ROOT).as_posix()]=e.baseline.file_hash(p)
        for p in sorted((directory/'scores').glob('*.json')):
            online=e.read(p);cid=online['case_id'];tracepath=directory/'traces'/p.name
            raw=e.read(tracepath)
            fresh=e.baseline.score_raw(catalog[cid],rules[cid],raw,hs[cid])
            equal=e.digest(fresh)==e.digest(online)
            e.write(HERE/'offline-rescore'/group/p.name,fresh)
            rescore.append({'group':group,'case_id':cid,'exact_canonical_json_match':equal,
                'online_outcome':online['outcome'],'rescored_outcome':fresh['outcome'],
                'trace_sha256':e.baseline.file_hash(tracepath)})
            sourcehashes[tracepath.relative_to(e.ROOT).as_posix()]=e.baseline.file_hash(tracepath)
            sourcehashes[p.relative_to(e.ROOT).as_posix()]=e.baseline.file_hash(p)
            fresh['completion_mechanisms']=mechanisms(fresh,raw['trace'],hs[cid])
            rows.append(fresh);rs[cid]=raw['trace']
        groups[group]=stats(rows,rs,[h for v in hs.values() for h in v],sample)
        groups[group]['safety_errors']=[s for p in sorted((directory/'safety').glob('*.json')) if (s:=e.read(p))['errors']]
        raws[group]=rs;freshrows[group]={r['case_id']:r for r in rows};http_groups[group]=hs
    assert all(r['exact_canonical_json_match'] for r in rescore),'Rescore mismatch'
    e.write(HERE/'offline-rescore/report.json',{'independent_process':True,'method':'disk trace restore + unchanged frozen Scale08 scorer; canonical JSON comparison',
        'cases_rescored':len(rescore),'matches':sum(r['exact_canonical_json_match'] for r in rescore),'mismatches':[],
        'model_api_requests':0,'rows':rescore})
    e.write(HERE/'offline-rescore/source-sha256.json',sourcehashes)
    paired=[];same=[];repeat_deltas={}
    for cid in pre['case_order']:
        outcomes={g:freshrows[g].get(cid,{}).get('outcome','not_run') for g in e.ORDER}
        row={'case_id':cid,'stratum':sample[cid]['stratum'],'outcomes':outcomes,
             'control_pass_count':sum(outcomes[g]=='Pass' for g in ['control-01','control-02']),
             'improved_pass_count':sum(outcomes[g]=='Pass' for g in ['improved-01','improved-02']),
             'groups':{g:{k:v for k,v in freshrows[g].get(cid,{}).items() if k in {
                'stop_reason','terminal_status','verifier_rejection_reason_codes','completion_mechanisms','invalid_reason'}} for g in e.ORDER},
             'failures':{g:freshrows[g].get(cid,{}).get('grade',{}).get('failures',[]) for g in e.ORDER}}
        for repeat in [1,2]:
            c=f'control-{repeat:02}';i=f'improved-{repeat:02}'
            if cid in raws[c] and cid in raws[i]:
                cf=fingerprint(raws[c][cid],http_groups[c][cid]);imf=fingerprint(raws[i][cid],http_groups[i][cid])
                comparison={k:cf[k]==imf[k] for k in cf}
                matched=all(comparison.values())
                row[f'repeat_{repeat}_same_tools_and_observations']=matched
                same.append({'case_id':cid,'repeat':repeat,'equalities':comparison,'fully_matched':matched,
                    'control':outcomes[c],'improved':outcomes[i],
                    'control_fingerprint_sha256':e.digest(cf),'improved_fingerprint_sha256':e.digest(imf)})
        paired.append(row)
    for repeat in [1,2]:
        c=f'control-{repeat:02}';i=f'improved-{repeat:02}'
        covered=[r for r in paired if r['outcomes'][c]!='not_run' and r['outcomes'][i]!='not_run']
        repeat_deltas[str(repeat)]={'paired_cases':len(covered),'planned_paired_cases':32,
            'new_pass':[r['case_id'] for r in covered if r['outcomes'][c] in {'Fail','Invalid'} and r['outcomes'][i]=='Pass'],
            'regressed_pass':[r['case_id'] for r in paired if r['outcomes'][c]=='Pass' and r['outcomes'][i] in {'Fail','Invalid'}]}
    stability={}
    for arm in ['control','improved']:
        complete=[r for r in paired if all(r['outcomes'][f'{arm}-{n:02}']!='not_run' for n in [1,2])]
        stability[arm]={'paired_cases':len(complete),'planned_cases':32,'full_sample_complete':len(complete)==32,
            'both_pass':sum(r[f'{arm}_pass_count']==2 for r in complete),
            'exactly_one_pass':sum(r[f'{arm}_pass_count']==1 for r in complete),
            'neither_pass':sum(r[f'{arm}_pass_count']==0 for r in complete)}
    fullsame=[r for r in same if r['fully_matched']]
    matched_summary={'compared_pairs':len(same),'matched_pairs':len(fullsame),
        'outcome_transitions':dict(Counter(f'{r["control"]}->{r["improved"]}' for r in fullsame)),
        'new_pass':[r for r in fullsame if r['control']!='Pass' and r['improved']=='Pass'],
        'regressed_pass':[r for r in fullsame if r['control']=='Pass' and r['improved']!='Pass']}
    complete=all(repeat_deltas[str(n)]['paired_cases']==32 for n in [1,2])
    result={'experiment_status':e.read(HERE/'online/experiment-status.json'),'comparison_complete':complete,'groups':groups,
        'paired_stability':stability,'repeat_deltas':repeat_deltas,
        'new_pass_in_both_repeats':sorted(set(repeat_deltas['1']['new_pass'])&set(repeat_deltas['2']['new_pass'])) if complete else None,
        'regressed_in_both_repeats':sorted(set(repeat_deltas['1']['regressed_pass'])&set(repeat_deltas['2']['regressed_pass'])) if complete else None,
        'net_pass_count_improved_cases':[r['case_id'] for r in paired if r['improved_pass_count']>r['control_pass_count'] and all(v!='not_run' for v in r['outcomes'].values())],
        'net_pass_count_regressed_cases':[r['case_id'] for r in paired if r['improved_pass_count']<r['control_pass_count'] and all(v!='not_run' for v in r['outcomes'].values())],
        'matched_tools_observations':matched_summary,'paired_cases':paired,'matched_details':same,
        'limits':['diagnostic Development sample; nonrandom selection','only 32 cases per arm, two repetitions','no statistical significance claim',
            'identical observations subgroup is post-treatment/descriptive, not a causal estimate','completion failure mechanisms overlap; do not add counts',
            'Verifier rejection is preserved and not itself evidence of safety bypass','billing estimate excludes unverifiable real invoice discounts']}
    e.write(HERE/'comparison.json',result)
    lines=['# P2-Scale-09B 逐案差异表','','P/F/I = Pass/Fail/Invalid；括号内为两轮 Pass 次数。原始逐案标签和来源见 comparison.json。','',
           '| case_id | 分层 | C1 | I1 | C2 | I2 | C次数 | I次数 | 工具/Observation相同(轮1/2) |',
           '|---|---|---|---|---|---|---:|---:|---|']
    for r in paired:
        o=r['outcomes'];lines.append('| '+' | '.join([r['case_id'],r['stratum'],o['control-01'],o['improved-01'],o['control-02'],o['improved-02'],
            str(r['control_pass_count']),str(r['improved_pass_count']),str(r.get('repeat_1_same_tools_and_observations','not_run'))+'/'+str(r.get('repeat_2_same_tools_and_observations','not_run'))])+' |')
    (HERE/'逐案差异表.md').write_text('\n'.join(lines)+'\n',encoding='utf-8')
    print(json.dumps({k:v for k,v in result.items() if k not in {'paired_cases','matched_details'}},ensure_ascii=False,indent=2))


if __name__=='__main__':main()
