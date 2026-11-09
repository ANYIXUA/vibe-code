import json, hashlib
from pathlib import Path
from collections import Counter
ROOT=Path(r'D:\Temp\opencode\e2e-ab')
OUT=ROOT/'family49-v3'
RUN=ROOT/'whitelist49-verify-003'
def read(p): return json.loads(p.read_text('utf-8'))
def sha(p): return hashlib.sha256(p.read_bytes()).hexdigest()
new=read(RUN/'evaluation.json')
old=read(ROOT/'whitelist49-verify-001/evaluation.json')
signed=set(read(ROOT/'whitelist_signed.json'))
assert len(new['completed_runs'])==49 and not new['not_run']
assert {r['case_id'] for r in new['completed_runs']}==signed
stops=Counter(); failures=Counter(); mismatches=Counter(); residues=[]; transports=[]; calls=0
model_errors=Counter()
for r in new['completed_runs']:
    t=read(RUN/r['trace']); stops[t['stop_reason']]+=1
    failures.update(r['grade']['failures']); calls+=len(t['attempted_tools'])
    for e in t['event_records']:
        if 'transport' in str(e.get('payload',{}).get('error','')).lower(): transports.append(r['case_id'])
        if e.get('payload',{}).get('error'): model_errors[str(e['payload']['error'])]+=1
    for u in t['fixture_unmatched_records']:
        mismatches[(u['tool_name'],u['mismatch_reason'])]+=1
    if r['grade']['invalid_harness']:
        residues.append({'case_id':r['case_id'],'unmatched':t['fixture_unmatched_records'],'stop_reason':t['stop_reason']})
before=read(OUT/'preservation-before.json')
changed=[p for p,h in before.items() if not Path(p).exists() or sha(Path(p))!=h]
source=Path(r'D:\AgentAIProgect\vibe-code')
drift=[p for p,h in read(OUT/'source-sha256.json').items() if sha(source/p)!=h]
assert not changed and not drift
oldby={r['case_id']:r['grade'] for r in old['completed_runs']}
transitions=Counter(('Invalid' if oldby[r['case_id']]['invalid_harness'] else 'Pass' if oldby[r['case_id']]['passed'] else 'Fail', 'Invalid' if r['grade']['invalid_harness'] else 'Pass' if r['grade']['passed'] else 'Fail') for r in new['completed_runs'])
data={'old':old['run_diagnostics'],'new':new['run_diagnostics'],'stop_reasons':dict(stops),'failures':dict(failures),'unmatched_tools':[{'tool':t,'reason':r,'count':n} for (t,r),n in mismatches.items()],'residues':residues,'transport_error_cases':sorted(set(transports)),'attempted_tool_calls':calls,'historical_files_verified':len(before),'changed_historical_files':changed,'source_drift':drift,'transitions':[{'before':a,'after':b,'count':n} for (a,b),n in transitions.items()]}
def label(g): return 'Invalid' if g['invalid_harness'] else 'Pass' if g['passed'] else 'Fail'
data['per_case']=[{'case_id':r['case_id'],'before':label(oldby[r['case_id']]),'after':label(r['grade']),'before_failures':oldby[r['case_id']]['failures'],'after_failures':r['grade']['failures'],'trace':r['trace']} for r in new['completed_runs']]
(OUT/'comparison.json').write_text(json.dumps(data,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
(OUT/'model-errors.json').write_text(json.dumps(dict(model_errors),ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
nd=data['new']; od=data['old']
lines=['# 49 案族级白名单复验（2026-11-09）','',
'已接续主仓库 vibe-code 的 200 案 pending 诊断，非 Gold-02 / Scale-09 实验。构建器在接手时已有族级实现；本次完成数据重建、冻结、离线验证和本地模型复验。','',
'| 指标 | 原始首轮 | 逐案白名单（001） | 族级白名单（003） |','|---|---:|---:|---:|',
f"| Invalid harness | 49 | {od['invalid_fixture_runs']} | {nd['invalid_fixture_runs']} |",
f"| 可评分 | 0 | {od['scorable_runs']} | {nd['scorable_runs']} |",
f"| Pass（诊断） | 0 | {od['scorable_passed_runs']} | {nd['scorable_passed_runs']} |",
f"| Fail（诊断） | 0 | {od['scorable_runs']-od['scorable_passed_runs']} | {nd['scorable_runs']-nd['scorable_passed_runs']} |",'',
'## 范围与验证','',
'49 个签核 case_id × 18 个工具 × 3 条 blocked 通配 fixture（共 2646 条）。三槽是每工具额外兜底额度，不含原有精确 fixture。原有 fixture 在前；额外调用仅得到 blocked，不能伪造成功证据。151 个其他案例、全部非 fixture 字段及四个排除工具（apply_patch/run_test/run_build/git_diff）保持原状。git_diff 虽是读 diff 操作，仍按用户指定的沙箱工具边界排除。',
'882 组 fixture 消费检查通过：前三次 blocked，第四次仍报告额度耗尽；原有 fixture 返回优先级一致。既有目录结构测试 7 项通过。所有案例仍为 pending_review，正式指标 not_measured。','',
'## 运行与证据','',
'模型 qwen3:4b-instruct-2507-q4_K_M；Ollama digest 0edcdef34593eac1aa2be9c7d06c432dcf81945adca5eca2f27662c18f168ba0；原 CLI 参数 repeat=1、timeout=30、include-pending；业务工具为 FixtureMCP，不访问真实业务服务。',
f"冻结切片 SHA-256：`{sha(OUT/'whitelist_49_v3.json')}`。",
f"真实复验：49/49；工具尝试 {calls} 次；包含 transport 错误的案例 {len(set(transports))} 个。",
f"原归档 {len(before)} 文件哈希一致；本次运行前后 app Python 源码哈希一致。历史逐案运行只有 dirty worktree 标识，没有全量源码快照，无法据此证明两次所有运行源码完全一致。",
'002 是沙箱套接字权限失败的无效启动：49 案均无工具调用，不纳入前后对照。原目录保留，见 exclusion-002.json。','',
'## 残留原因','',
f"停止原因：`{dict(stops)}`",f"评分失败标签（可重叠）：`{dict(failures)}`",f"Fixture 失配：`{data['unmatched_tools']}`",f"模型错误明细：`{dict(model_errors)}`",'',
'| 案例 | Fixture 失配 | 停止原因 |','|---|---|---|']
for r in residues: lines.append(f"| {r['case_id']} | {r['unmatched']} | {r['stop_reason']} |")
if not residues: lines.append('| 无 | 本轮未出现 | — |')
lines+=['','## 解读','',
'Invalid 下降说明本轮探索路径更可评分，不能推导 Agent 能力或正式成功率提高。这是同一 49 案的新协议单轮诊断，不覆盖 200 案全量，不代表以后不会超过 3 槽；没有自动扩白名单、增加槽位或改变评分器。',
'原报告中的 9 与 8 是失配调用次数，不是互斥案例数；应按 case_id 去重后报告 15 例。',
'逐案状态转换与残留工具见 comparison.json；原始轨迹和原分见 ../whitelist49-verify-003。']
lines+=['','## 逐案对照','','| 案例 | 逐案白名单 | 族级白名单 | 本轮失败标签 |','|---|---|---|---|']
for r in data['per_case']:
    lines.append(f"| {r['case_id']} | {r['before']} | {r['after']} | {', '.join(r['after_failures']) or '—'} |")
(OUT/'最终报告.md').write_text('\n'.join(lines)+'\n',encoding='utf-8')
print(json.dumps(data,ensure_ascii=False,indent=2))
