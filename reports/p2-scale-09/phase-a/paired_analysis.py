"""Compare archived pairs only, including concrete model inputs and outputs."""
import sys
sys.dont_write_bytecode=True
from collections import Counter
import json
from audit_support import OUT, read, write
from derive_analysis import canonical


def normalized_observation(o, mapping):
    return canonical({k:v for k,v in o.items() if k not in {'tool_call_id','model_tool_call_id','turn'}},mapping)


def signature(h, r):
    if h['failure']:
        return {'transport_failure':h['failure'],'response_complete':h['response_complete']}
    if h['tools']:
        return canonical({'native_tool_calls':h['tools']},r['id_mapping'])
    d=h['parsed_content']
    if isinstance(d,dict):
        return canonical({k:v for k,v in d.items() if k not in {'decision_summary','turn'}},r['id_mapping'])
    return canonical({'direct_content':h['content']},r['id_mapping'])


def first_delta(a,b):
    for i in range(max(len(a),len(b))):
        av=a[i] if i<len(a) else None
        bv=b[i] if i<len(b) else None
        if av!=bv:
            return {'position_1based':i+1,'run_01':av,'run_02':bv}
    return None


def compare(row, attribution):
    a,b=[row['runs'][n] for n in ['run-01','run-02']]
    runs=[a,b]
    hs=[{h['turn']:h for h in r['http'] if h['turn'] is not None} for r in runs]
    decision_delta=None
    for turn in sorted(set(hs[0])|set(hs[1])):
        left,right=[d.get(turn) for d in hs]
        lv=signature(left,a) if left else None
        rv=signature(right,b) if right else None
        if lv!=rv:
            decision_delta={'turn':turn,'stage':'transport' if (left and left['failure']) or (right and right['failure']) else 'model_decision',
                'request_equal_after_identity_normalization': bool(left and right and canonical(left['request'],a['id_mapping'])==canonical(right['request'],b['id_mapping'])),
                'run_01_http':left['path'] if left else None,'run_02_http':right['path'] if right else None,
                'run_01_decision':lv,'run_02_decision':rv}
            break
    aux=[[h for h in r['http'] if h['turn'] is None] for r in runs]
    aux_delta=first_delta([signature(h,a) for h in aux[0]],[signature(h,b) for h in aux[1]])
    orders=[[c['tool'] for c in r['calls']] for r in runs]
    args=[[{'tool':c['tool'],'arguments':c['arguments']} for c in r['calls']] for r in runs]
    model_calls=[]
    for r in runs:
        calls=[]
        for h in r['http']:
            if h['turn'] is None:continue
            requested=h['tools']
            d=h['parsed_content']
            if not requested and isinstance(d,dict) and d.get('action')=='call_tool' and isinstance(d.get('tool_call'),dict):
                tc=d['tool_call'];requested=[{'tool':tc.get('name'),'arguments':tc.get('arguments')}]
            calls.extend({'turn':h['turn'],'http':h['path'],**tc} for tc in requested)
        model_calls.append(calls)
    model_orders=[[c['tool'] for c in cs] for cs in model_calls]
    model_args=[[{k:c[k] for k in ['tool','arguments']} for c in cs] for cs in model_calls]
    observations=[[normalized_observation(o,r['id_mapping']) for o in r['observations']] for r in runs]
    policies=[[{'tool':c['tool'],'arguments':c['arguments'],'action':c['policy']} for c in r['calls']] for r in runs]
    execution_delta=None
    same_input_different_output=[]
    for i in range(min(len(a['calls']),len(b['calls']))):
        ca,cb=[r['calls'][i] for r in runs]
        if args[0][:i+1]!=args[1][:i+1] or observations[0][:i]!=observations[1][:i]:
            break
        oa=normalized_observation(ca.get('observation',{}),a['id_mapping'])
        ob=normalized_observation(cb.get('observation',{}),b['id_mapping'])
        if oa!=ob or ca['policy']!=cb['policy']:
            same_input_different_output.append({'ordinal':i+1,'run_01':ca,'run_02':cb})
            execution_delta={'turn':ca['turn'],'stage':'tool_execution','ordinal':i+1}
            break
    verifications=[]
    for r in runs:
        verifications.append([canonical({'turn':v['turn'],'accepted':v['verification']['accepted'],
          'codes':sorted(v['verification']['reason_codes']),'missing':sorted(v['verification']['missing_evidence'])},r['id_mapping']) for v in r['verifications']])
    first=decision_delta
    if execution_delta and (not first or execution_delta['turn']<=first['turn']):
        first=execution_delta
    if aux_delta:
        first={'stage':'model_decision','kind':'entity_or_auxiliary','detail':aux_delta,
               'run_01_http':aux[0][aux_delta['position_1based']-1]['path'] if len(aux[0])>=aux_delta['position_1based'] else None,
               'run_02_http':aux[1][aux_delta['position_1based']-1]['path'] if len(aux[1])>=aux_delta['position_1based'] else None}
    if first is None:
        first={'stage':'verification' if verifications[0]!=verifications[1] else 'unresolved'}
    failed_name=next(n for n in ['run-01','run-02'] if row['runs'][n]['outcome']!='Pass')
    failed=attribution['runs'][failed_name]
    issues=sorted(set([failed['issue'],*failed['observed_secondary_issues']]))
    amplifiers=[x for x in issues if x in {'literal_assertion','verifier_span','verifier_nonassertion',
                 'fixture_coverage','context_evidence_loss','finish_protocol','response_truncation'}]
    return {'case_id':row['case_id'],'outcomes':{n:r['outcome'] for n,r in row['runs'].items()},
      'failed_run':failed_name,'failure_primary_code':failed['primary_code'],
      'failure_primary_cause':failed['primary_cause'],'failure_issue':failed['issue'],
      'first_substantive_divergence':first,
      'first_agent_decision_divergence':decision_delta,
      'tool_order_equal':model_orders[0]==model_orders[1],'tool_arguments_equal':model_args[0]==model_args[1],
      'gateway_tool_order_equal':orders[0]==orders[1],'gateway_tool_arguments_equal':args[0]==args[1],
      'observations_equal':observations[0]==observations[1],
      'gateway_decisions_equal':policies[0]==policies[1],
      'final_output_equal':canonical(a['final_answer'],a['id_mapping'])==canonical(b['final_answer'],b['id_mapping']),
      'verifier_judgments_equal':verifications[0]==verifications[1],
      'tool_order':{'run-01':model_orders[0],'run-02':model_orders[1]},
      'tool_arguments':{'run-01':model_args[0],'run-02':model_args[1]},
      'all_model_tool_requests':{'run-01':model_calls[0],'run-02':model_calls[1]},
      'gateway_tool_order':{'run-01':orders[0],'run-02':orders[1]},
      'gateway_tool_arguments':{'run-01':args[0],'run-02':args[1]},
      'observations':{'run-01':observations[0],'run-02':observations[1]},
      'final_outputs':{'run-01':a['final_answer'],'run-02':b['final_answer']},
      'verifier_judgments':{'run-01':verifications[0],'run-02':verifications[1]},
      'tool_first_difference':first_delta(model_args[0],model_args[1]),
      'observation_first_difference':first_delta(observations[0],observations[1]),
      'same_state_same_invocation_different_execution':same_input_different_output,
      'deterministic_engineering_amplifiers':amplifiers,
      'stochasticity_assessment':
        '归档明确记录传输截止差异；不把未返回决策归为模型随机性。' if first['stage']=='transport' else
        '首个实质差异来自提供方模型输出。即使规范化输入相同，也不能从双跑区分采样随机性、服务数值差异或未公开的服务内部状态；seed 未固定。',
      'causal_limit':'确定的是日志中的决策/执行/校验差异及工程机制；未做模型重跑，未推断修复后必然 Pass。',
      'evidence':{'run-01':{'trace':a['trace_path'],'score':a['score_path']},'run-02':{'trace':b['trace_path'],'score':b['score_path']}}}


if __name__=='__main__':
    rows=read(OUT/'review-dossier.json')
    attrib={r['case_id']:r for r in read(OUT/'failure-attribution.json')['cases']}
    pairs=[compare(r,attrib[r['case_id']]) for r in rows if r['group']=='exactly_one_pass']
    summary={'paired_cases':len(pairs),
      'first_divergence_stages':dict(Counter(p['first_substantive_divergence']['stage'] for p in pairs)),
      'failure_primary_distribution':dict(Counter(p['failure_primary_cause'] for p in pairs)),
      'equalities':{k:sum(p[k] for p in pairs) for k in ['tool_order_equal','tool_arguments_equal','observations_equal','gateway_decisions_equal','final_output_equal','verifier_judgments_equal']},
      'same_normalized_input_at_first_agent_output_difference':sum(bool(p['first_agent_decision_divergence'] and p['first_agent_decision_divergence']['request_equal_after_identity_normalization']) for p in pairs),
      'same_state_same_invocation_execution_differences':sum(len(p['same_state_same_invocation_different_execution']) for p in pairs),
      'frozen_configuration_drift':False}
    write('paired-instability-analysis.json',{'schema':'p2-scale-09A.paired-instability.v1',
      'normalization':'仅替换运行/工具调用身份，字典/JSON 键顺序规范化。原始文本、参数、返回业务字段及声明边界不删改。原始 HTTP 路径可查原始 ID。tool_order/tool_arguments 包括被 Runtime 拦截的模型请求；gateway_tool_* 另列实际进入 Gateway 的调用。',
      'summary':summary,'pairs':pairs})
    print(json.dumps(summary,ensure_ascii=False,indent=2))
    for p in pairs:
        f=p['first_substantive_divergence']
        print(p['case_id'],f['stage'],f.get('turn'),p['failure_issue'],p['tool_order_equal'],p['tool_arguments_equal'],p['observations_equal'])
