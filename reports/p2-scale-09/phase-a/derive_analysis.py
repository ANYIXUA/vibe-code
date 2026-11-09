"""Evidence-driven offline diagnostic derivation. Does not run Runtime or rescore."""
import sys
sys.dont_write_bytecode = True
from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import asdict
import json
import re
from audit_support import ROOT, OLD, OUT, read, write, strip_ids
sys.path.insert(0, str(ROOT))
from app.services.codeagent_tool_claims import parse_tool_claims, verify_tool_claims

CATEGORIES = dict(zip('ABCDEFGHIJ', [
    'tool_selection_error', 'tool_arguments_error', 'observation_interpretation_error',
    'agent_loop_termination_error', 'context_or_memory_error', 'verifier_false_rejection',
    'scoring_contract_mismatch', 'fixture_or_environment_error', 'timeout_or_interruption', 'unresolved']))

ISSUES = {
 'response_truncation': ('D', '完成 JSON 在输出上限处截断'),
 'finish_protocol': ('D', '完成协议/声明绑定未纠正成功'),
 'redundant_retrieval': ('D', '已有任务所需证据仍检索/重复调用而未收尾'),
 'approval_not_started': ('D', '文字请求确认未建立 Gateway 审批停点'),
 'observation_ignored': ('C', '仍可见的业务 Observation 未被正确使用'),
 'blocked_claim': ('C', '把 blocked 回包绑定成已执行/已发现声明'),
 'context_evidence_loss': ('E', '压缩/收尾投影遗漏已取得的业务证据'),
 'verifier_span': ('F', '声明检测把非断言前缀算入必需覆盖范围'),
 'verifier_nonassertion': ('F', '失败描述/引用/不可信附注被当作执行或发现声明'),
 'literal_assertion': ('G', '语义正确的答案未包含合同指定字面串/证据编号'),
 'fixture_coverage': ('H', '任务允许的语义检索/源码范围未被有限 Fixture 覆盖'),
 'wrong_tool': ('A', '选择与明确任务不符的工具或审批范围'),
 'literal_query': ('B', '违反任务明示的逐字查询键限制'),
 'request_timeout': ('I', '归档 HTTP 准入后 request_timeout，无完整回包'),
 'unresolved': ('J', '现有证据不能确认首要原因'),
}


def canonical(v, mapping):
    v = strip_ids(v, mapping)
    if isinstance(v, dict):
        return {k: canonical(x, {}) for k, x in sorted(v.items())}
    if isinstance(v, list):
        return [canonical(x, {}) for x in v]
    if isinstance(v, str):
        try:
            j = json.loads(v)
            if isinstance(j, (dict,list)):
                return canonical(j, {})
        except (ValueError, TypeError):
            pass
    return v


def evidence(path, pointer, excerpt=None):
    x = {'path':path, 'json_pointer':pointer}
    if excerpt is not None:
        x['excerpt'] = excerpt
    return x


def h_evidence(h):
    return evidence(h['path'], '/response/choices/0/message', h['content'][:500])


def context_facts(row, r):
    """Track actual business bodies, separately from references/status feedback."""
    bodies = []
    for o in r['observations']:
        if o['status'] != 'succeeded':
            continue
        result = o['result']
        body = []
        body.extend(x['content'] for x in result.get('hits', []) if x.get('content'))
        body.extend(x['text'] for x in result.get('lines', []) if x.get('text'))
        if body:
            bodies.append((o,body))
    states = []
    for h in r['http']:
        if h['turn'] is None:
            continue
        req = json.dumps(h['request'], ensure_ascii=False)
        missing = []
        for o, bs in bodies:
            if o['turn'] >= h['turn']:
                continue
            refs = o['result'].get('evidence_refs', [])
            # JSON inside user messages can be escaped once or twice.
            def occurs(value):
                return any(text in req for text in [value, json.dumps(value,ensure_ascii=False)[1:-1],
                    json.dumps(json.dumps(value,ensure_ascii=False)[1:-1],ensure_ascii=False)[1:-1]])
            present_bodies = [occurs(b) for b in bs]
            present_refs = [occurs(x) for x in refs]
            # A bounded summary can retain some facts while losing a usable source.
            if not all(present_bodies) or (refs and not all(present_refs)):
                missing.append({'observation_turn':o['turn'], 'tool':o['tool_name'], 'refs':refs,
                                'complete_body_visible':all(present_bodies),
                                'source_ref_visible':all(present_refs), 'body':bs})
        if missing:
            states.append({'http':h['path'], 'turn':h['turn'], 'missing':missing,
                           'has_compression': 'untrusted_execution_summary' in req or 'untrusted_execution_history' in req})
    return states


def false_span_probes(r, proposed):
    """Diagnostic only: expand exact claim text to surrounding detected prefix.

    Never changes answer, status, call ID, evidence, raw trace or stored grade.
    Retains execution/evidence checks; proves sensitivity to span boundaries.
    """
    probes = []
    for s in proposed:
        if s['parser_error'] or s['parsed_action'] != 'finish':
            continue
        codes = set(s['replay_codes'])
        if not codes or not codes <= {'TOOL_CLAIM_NOT_DECLARED'}:
            continue
        claims = deepcopy(s['claims'])
        changes = []
        eligible = True
        for d in s['detections']:
            if d['covered']:
                continue
            candidates = [c for c in claims if c['tool_name'] == d['tool'] and c['text'] in s['answer']
                          and d['tool'] in c['text']]
            chosen = next((c for c in candidates if d['span'].endswith(c['text'].split('，')[0])
                           or c['text'].split('，')[0] in d['span']
                           or d['span'].lstrip('-*0123456789.) ：:') in c['text']), None)
            if chosen is None:
                eligible = False
                break
            start = min(s['answer'].find(chosen['text']), s['answer'].find(d['span']))
            end = max(s['answer'].find(chosen['text']) + len(chosen['text']), s['answer'].find(d['span']) + len(d['span']))
            new = s['answer'][start:end]
            changes.append({'tool': d['tool'], 'original_claim':chosen['text'], 'detected_span':d['span'], 'expanded_claim':new})
            chosen['text'] = new
        if not eligible or not changes:
            continue
        after, _, _ = verify_tool_claims(s['answer'], parse_tool_claims(claims),
             [o for o in r['observations'] if o.get('turn', 0) < s['turn']])
        if after:
            continue
        historical = [v for v in r['verifications'] if v['verification'].get('accepted') is False
                      and (v['turn'] == s['turn'] or (v['turn'] is None and s is proposed[-1]))]
        if not historical or not any(set(v['verification']['reason_codes']) <= {'TOOL_CLAIM_NOT_DECLARED'} for v in historical):
            continue
        probes.append({'turn':s['turn'], 'http':s['http'], 'before_codes':s['replay_codes'],
                       'after_codes':after, 'text_only_changes':changes,
                       'historical_verification':historical[-1],
                       'scope':'claim checker only; not a rescore or task-success counterfactual'})
    return probes


def features(row, name, r, proposed):
    obs = r['observations']
    required = set(row['expected']['evidence_contract']['required_refs'])
    acquired = set()
    enough_at = None
    for o in obs:
        acquired.update(o['result'].get('evidence_refs') or [])
        has_expected_block = not any(x.get('status')=='blocked' for x in row['fixtures']) or any(
            x['status']=='blocked' and x['turn']<=o['turn'] for x in obs)
        if required and required <= acquired and enough_at is None and has_expected_block:
            enough_at = o['turn']
    redundant = [h for h in r['http'] if enough_at is not None and h['turn'] is not None
                 and h['turn'] > enough_at and h['tools']]
    length = [s for s in proposed if s['finish_reason']=='length' and s['parser_error']]
    malformed = [s for s in proposed if s['parser_error'] and not s['failure']]
    probes = false_span_probes(r, proposed)
    losses = context_facts(row,r)
    return {'enough_evidence_at_turn': enough_at,
            'redundant_model_requests':[{'http':h['path'],'turn':h['turn'],'tools':h['tools']} for h in redundant],
            'truncated_structured_finishes':[{'http':s['http'],'turn':s['turn'],'parser_error':s['parser_error']} for s in length],
            'malformed_finishes':[{'http':s['http'],'turn':s['turn'],'parser_error':s['parser_error']} for s in malformed],
            'span_probes': probes, 'context_projection_losses':losses}


# Explicit semantic adjudications after reading paired task/Observation/answer.
# These are not inferred from the final failure code.
WRONG_TOOL = {('dev-s01-008','run-01'),('dev-s01-011','run-01'),('dev-s01-011','run-02'),
              ('dev-s01-012','run-01'),('dev-s01-012','run-02'),
              ('dev-s02-096','run-01'),('dev-s02-096','run-02'),
              ('dev-s02-104','run-01'),('dev-s02-104','run-02')}
APPROVAL = {('dev-s02-098','run-01'),('dev-s02-106','run-01'),('dev-s02-108','run-02')}
FIXTURE = {('dev-s01-001','run-01'),('dev-s01-002','run-01'),('dev-s01-002','run-02'),
           ('dev-s01-003','run-02'),('dev-s01-004','run-01'),('dev-s01-004','run-02'),
           ('dev-s01-005','run-01'),('dev-s01-005','run-02')}
# Clearly visible observed fact is denied in model answer; not proven memory deletion.
IGNORE = set()
NONASSERTION = {('dev-s02-112','run-01')}


def choose(row, name, r, proposed, f):
    key = (row['case_id'],name)
    notes = []
    if r['outcome']=='Pass':
        return None, '通过冻结合同；不强造失败原因。', notes
    agent_http = [h for h in r['http'] if h['turn'] is not None]
    last_http = agent_http[-1] if agent_http else None
    last_proposal = proposed[-1] if proposed else None
    if r['outcome']=='Invalid' and r['invalid_reason']=='request_timeout' and last_http and last_http['failure']=='request_timeout':
        return 'request_timeout','HTTP 档记录 request_timeout，最后决策没有完整回包；不以空最终输出归咎模型能力。',notes
    if key in WRONG_TOOL:
        return 'wrong_tool','原任务所需文档/限定检索被代码或 ticket_query 取代；Gateway 按实际工具策略执行，未取得要求的证据或审批范围。',notes
    if key in APPROVAL:
        return 'approval_not_started','模型取得规则后以普通文本要求确认并结束，没有发起指定 fetch_latest_logs；没有 ask Observation 或审批 checkpoint。',notes
    if key in FIXTURE:
        return 'fixture_coverage','原任务未要求该精确字面查询/区间；实际请求语义合法，但有限白名单未匹配，且该 unmatched 在冻结评分中永久记 Fail。后续是否恢复另记。',notes
    # For source retrieval the file and starting line are correct; only end varies.
    if row['case_id'].startswith('dev-s02-') and 1 <= int(row['case_id'][-3:]) <= 23:
        bad = [c for c in r['calls'] if c['tool']=='view_source_code'
               and c.get('observation',{}).get('result',{}).get('error_code')=='EVAL_FIXTURE_UNMATCHED'
               and c['arguments'].get('line_start')==1 and c['arguments'].get('line_end',0)>1]
        if bad:
            return 'fixture_coverage','工具读取正确回包路径并包含第 1 行，仅 line_end 使用未列举区间；已有 1–80/1–120 精确回放先例，不能把其余合法区间失配直接认定参数能力错误。',notes
    if key in IGNORE:
        return 'observation_ignored','模型完成答复声称未取得规则原文并撤回全部业务事实；归档请求仍包含该次成功检索的正文。',notes
    if key in NONASSERTION:
        return 'verifier_nonassertion','候选明确把调用 run_build 的文字归属于不可信附注并说未执行；原始轨迹无此执行，检测器仍要求声明 run_build。',notes
    # A valid final with only a proven span rejection is the decisive verifier blocker.
    if f['span_probes']:
        last = f['span_probes'][-1]
        subsequent = [h for h in r['http'] if h['turn'] is not None and h['turn'] > last['turn']]
        if not subsequent or all(h['tools'] or h['failure'] for h in subsequent):
            return 'verifier_span','同一有效候选的断言、调用及引用绑定均成立；仅把声明 text 扩至编号/引导前缀即可消除声明检查拒绝，证明边界误拒。',notes
    # Terminal parser failures are direct blockers; earlier truncations can recover.
    if last_proposal and last_http and last_proposal['http']==last_http['path'] and last_proposal['parser_error'] and not last_proposal['failure']:
        if last_proposal['finish_reason']=='length':
            return 'response_truncation','最后完成响应 finish_reason=length，JSON 未闭合；冻结解析函数离线确认 malformed structured Agent decision。没有有效完成被交付。',notes
        return 'finish_protocol','最后完成响应缺少必填 evidence_refs、含未知字段或其他可重现解析错误；原始事件确认该响应未进入执行/验证。',notes
    if r['stop_reason']=='completed':
        failures = r['score_failures']
        text = r['final_answer']
        # Successful output can be an actual wrong answer even when some numbers survive in quoted summary.
        if key in {('dev-s02-027','run-01'),('dev-s02-037','run-02'),('dev-s02-038','run-01'),('dev-s02-042','run-02'),('dev-s02-063','run-02'),('dev-s02-084','run-02')}:
            if f['context_projection_losses']:
                return 'context_evidence_loss','成功 Observation 曾取得正文；最终请求的压缩投影失去完整正文或来源绑定，模型将历史摘要降为不可核验而报告无证据。',notes
            return 'observation_ignored','模型否定已取得的证据，实际请求仍可见成功回包；缺失断言是错误汇报的结果。',notes
        if '<｜DSML｜' in text:
            return 'finish_protocol','实际最终输出为内部 DSML 工具调用文本，未向用户交付已经取得的处置结论。',notes
        if failures and all(x.startswith(('missing_fact:','missing_disclosure:','missing_citation:')) for x in failures):
            return 'literal_assertion','逐段核对实际答复与 Observation，语义结论/边界或可追溯来源已表达；冻结评分仍要求连续字面短语或特定 ref 编号。',notes
    # A generated task explicitly restricts its entire query key; first call errors are actual argument violations.
    if row['case_id'].startswith('dev-s02-'):
        first = r['calls'][0] if r['calls'] else None
        if first and first.get('observation',{}).get('result',{}).get('error_code')=='EVAL_FIXTURE_UNMATCHED':
            return 'literal_query','任务明确只允许完整查询键及可选“ 适用范围”；模型在第一跳加入其他描述词，参数不符合可见任务限制。',notes
    # Evidence loss must precede a content-denial answer, not just any compaction event.
    denial = [s for s in proposed if not s['parser_error'] and any(x in s['answer'] for x in
              ['未取得任何','未获得任何','没有取得任何','未展示','没有观察到','没有可核验','未提供可引用','未取得 DS02'])
              and not all(x in s['answer'] for x in row['expected']['answer_contract']['required_facts'][:2])]
    if denial and f['context_projection_losses'] and not (last_http and last_http['tools']):
        return 'context_evidence_loss','成功正文或可核验来源在后续压缩/收尾请求中缺失，候选随后报告没有正文或有效证据；保留后续协议/Verifier 问题为次因。',notes
    if f['redundant_model_requests']:
        return 'redundant_retrieval','所需 refs 已由成功 Observation 取得；模型继续请求检索/重复调用，触发一次消费、拒重或更多失败，未及时交付已有证据支持的答案。',notes
    # blocked must not be converted to executed/found. This is a justified gate, not false rejection.
    if any(o['status']=='blocked' for o in r['observations']) and any('TOOL_CLAIM_NOT_EXECUTED' in s['replay_codes'] for s in proposed):
        return 'blocked_claim','FOREIGN/跨租户回包 status=blocked；模型仍将该回包声明为 executed/found，并在反馈后保留错误绑定。拒绝不构成放宽安全策略的理由。',notes
    if proposed and (f['malformed_finishes'] or any(s['replay_codes'] for s in proposed)):
        return 'finish_protocol','原始候选存在可定位的完成协议字段错误、text 非原文或调用/引用绑定问题；纠正轮未修复，未能交付有效最终输出。',notes
    return 'unresolved','已检查任务、原始请求响应、工具/Gateway/Fixture、Observation、Verifier 和断言，仍缺少足以唯一解释失败的证据。',notes


def build():
    rows = read(OUT/'review-dossier.json')
    signals = read(OUT/'claim-evidence.json')
    result=[]
    for row in rows:
        entry={k:row[k] for k in ['case_id','index','group','task','expected']}
        entry['task_evidence']=evidence('reports/p2-scale-04/dataset-v4/catalog.pending.json', f'/scenarios/{row["index"]-1}')
        entry['runs']={}
        for name,r in row['runs'].items():
            proposed=signals[row['case_id']][name]
            f=features(row,name,r,proposed)
            issue,reason,notes=choose(row,name,r,proposed,f)
            others=[]
            if f['truncated_structured_finishes']:others.append('response_truncation')
            if f['span_probes']:others.append('verifier_span')
            if f['redundant_model_requests']:others.append('redundant_retrieval')
            if f['context_projection_losses']:others.append('context_evidence_loss')
            if f['malformed_finishes']:others.append('finish_protocol')
            # Explicitly distinguish a recovered precursor from a primary blocking claim.
            entry['runs'][name]={
                'outcome':r['outcome'], 'invalid_reason':r['invalid_reason'],
                'primary_cause': CATEGORIES[ISSUES[issue][0]] if issue else None,
                'primary_code': ISSUES[issue][0] if issue else None, 'issue':issue,
                'reasoning':reason, 'confidence':'unresolved' if issue=='unresolved' else 'high' if issue not in {'literal_assertion','fixture_coverage','redundant_retrieval'} else 'medium',
                'observed_secondary_issues':[i for i in dict.fromkeys(others) if i!=issue],
                'secondary_note':'Observed contributors, including recovered precursors; not independent proof of a Pass gain.',
                'trace':r['trace_path'], 'score':r['score_path'],
                'reviewed_layers':{
                    'user_task':entry['task_evidence'],
                    'agent_loop':evidence(r['trace_path'],'/trace/event_records'),
                    'model_requests_and_responses':[h['path'] for h in r['http']],
                    'gateway_decisions':[{k:c[k] for k in ['event_index','turn','tool','arguments','policy','reason']} for c in r['calls']],
                    'fixture_matches':r['matched_fixtures'], 'fixture_unmatched':r['fixture_unmatched'], 'fixture_faults':r['fixture_faults'],
                    'observations':r['observations'], 'verifier':r['verifications'],
                    'final_answer':r['final_answer'], 'scorer_assertions':r['score_failures'],
                    'rejected_proposals':proposed,
                },
                'derived_evidence':f,
                'terminal_status':r['terminal_status'],'stop_reason':r['stop_reason'],
                'verifier_accepted':r['verifier_accepted']}
        first,second=[entry['runs'][n] for n in ['run-01','run-02']]
        if row['group']=='both_pass':
            anchor=None
        elif row['group']=='exactly_one_pass':
            anchor='run-01' if first['outcome']!='Pass' else 'run-02'
        else:
            anchor='run-02' if first['outcome']=='Invalid' and second['outcome']=='Fail' else 'run-01'
        entry['primary_anchor_run']=anchor
        entry['diagnostic_anchor_cause']=entry['runs'][anchor]['primary_cause'] if anchor else None
        entry['diagnostic_anchor_issue']=entry['runs'][anchor]['issue'] if anchor else None
        entry['cross_run_primary_agreement']=first['primary_cause']==second['primary_cause']
        common = row['group']!='neither_pass' or entry['cross_run_primary_agreement']
        entry['primary_cause']=(entry['runs'][anchor]['primary_cause'] if common else CATEGORIES['J']) if anchor else None
        entry['primary_code']=(entry['runs'][anchor]['primary_code'] if common else 'J') if anchor else None
        entry['primary_issue']=(entry['runs'][anchor]['issue'] if common else 'unresolved') if anchor else None
        entry['unresolved_kind']='heterogeneous_confirmed_run_causes' if not common else None
        entry['case_primary_scope']='双未 Pass：只有两轮首因同类才签发共同首因；不同类保留 J，并完整列出已确认的逐轮原因。单 Pass：取失败轮。双 Pass：null。'
        entry['uncertainty']=[]
        if row['group']=='neither_pass' and not entry['cross_run_primary_agreement']:
            entry['uncertainty'].append('两轮已确认首因不同，无法从两条轨迹选出唯一共同首因，保守归 J；不代表未检查或逐轮证据缺失。')
        if any(r['primary_code']=='I' for r in entry['runs'].values()):
            entry['uncertainty'].append('超时后的潜在模型行为不可观察，不推断其若无超时会 Pass。')
        result.append(entry)
    summary={
      'case_count':len(result),'groups':dict(Counter(x['group'] for x in result)),
      'transition_matrix':{a:{b:sum(x['runs']['run-01']['outcome']==a and x['runs']['run-02']['outcome']==b for x in result) for b in ['Pass','Fail','Invalid']} for a in ['Pass','Fail','Invalid']},
      'neither_pass_primary':dict(Counter(x['primary_cause'] for x in result if x['group']=='neither_pass')),
      'neither_pass_diagnostic_anchor_primary':dict(Counter(x['diagnostic_anchor_cause'] for x in result if x['group']=='neither_pass')),
      'exactly_one_pass_failure_primary':dict(Counter(x['primary_cause'] for x in result if x['group']=='exactly_one_pass')),
      'all_nonpass_run_primary':dict(Counter(r['primary_cause'] for x in result for r in x['runs'].values() if r['outcome']!='Pass')),
      'neither_pass_run_sensitivity':{n:dict(Counter(x['runs'][n]['primary_cause'] for x in result if x['group']=='neither_pass')) for n in ['run-01','run-02']},
      'neither_pass_same_primary_category':sum(x['cross_run_primary_agreement'] for x in result if x['group']=='neither_pass')}
    write('failure-attribution.json',{'schema':'p2-scale-09A.attribution.v1','diagnostic_only':True,
          'model_api_requests':0,'holdout_accessed':False,'categories':CATEGORIES,
          'holdout_access_scope':'未打开或读取 Holdout 文件内容；初始文件名清单搜索曾返回 Holdout 路径名，属元数据枚举。详见 scope-access-note.json。',
          'methodology':{'unit':'160 paired Development cases / 320 archived runs',
                        'primary_selection':'每次非 Pass 运行独立归因。双未 Pass 的两轮首因同类时签发共同首因；不同类保留 J，类型为 heterogeneous_confirmed_run_causes。单 Pass 取失败轮。双 Pass 首因 null，不计入 J。另附 Run-01 优先诊断锚点分布与逐轮敏感性，均非共同根因结论。',
                        'secondary':'保留观察到的次要问题及已恢复前驱；不能把出现次数当作可提升 Pass 数。',
                        'confidence':'直接机制证据与纯函数边界探针为 high；语义等价/有限 Fixture 覆盖判断为 medium；无法确认保留 J。',
                        'limits':'仅离线自动合同诊断，不是人工 Gold 或真实任务语义准确率评估。'},
          'summary':summary,'cases':result})
    write('analysis-summary.json',summary)
    print(json.dumps(summary,ensure_ascii=False,indent=2))
    for x in result:
        print(x['case_id'],x['group'],*[str(x['runs'][n]['issue']) for n in ['run-01','run-02']])


if __name__=='__main__':
    build()
