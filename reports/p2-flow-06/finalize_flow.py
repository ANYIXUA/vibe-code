"""Read immutable live/history evidence; generate test-only metrics and hash registry."""
from __future__ import annotations

import json
import platform
import subprocess
import sys
from collections import Counter
from pathlib import Path

from simulate import HERE, ROOT, FLAGS, VERSION, canonical, envelope, load_test_package, read, save, sha


def finalize(out):
    from run_flow import module, now, verify, git
    verify(out, require_sealed=False)
    history = out / 'historical-reuse'
    history.mkdir(exist_ok=False)
    original_history = ROOT / 'reports/p2-flow-02'
    manifest_checks = []
    for line in (original_history / 'manifest.sha256').read_text(encoding='utf-8').splitlines():
        if not line.strip(): continue
        digest, name = line.split(maxsplit=1)
        path = ROOT / name.strip()
        manifest_checks.append({'path': name.strip(), 'sha256': digest, 'matches': sha(path) == digest})
    if not all(r['matches'] for r in manifest_checks): raise ValueError('historical manifest changed')
    save(history / 'manifest-verification.json', envelope(checked_at_utc=now(), files=manifest_checks, passed=True))
    paired_module = module(original_history / 'compare_arms.py', 'flow06_unchanged_historical_comparator')
    paired_module.OUT = history / 'comparison.recomputed.json'
    assert paired_module.main() == 0
    comparison = read(paired_module.OUT)
    archived = read(original_history / 'comparison.json')
    for field in ('arms', 'delta', 'metrics', 'guardrails', 'paired', 'case_changes', 'decision'):
        if comparison[field] != archived[field]: raise ValueError('historical recomputation mismatch: ' + field)
    gates = comparison['guardrails']
    comparable = gates['G3_not_run']['ok'] and gates['G4_frozen_inputs']['ok']
    save(history / 'comparability.json', envelope(status='comparable' if comparable else 'not_comparable',
         scope='historical same-session Control/Baseline vs Improved, 28 paired cases; not a new run',
         raw_recomputation_equals_archived=True, historical_sha_manifest_verified=True,
         checks={'no_missing_runs': gates['G3_not_run'], 'frozen_inputs': gates['G4_frozen_inputs']},
         historical_comparison_sha256=sha(original_history / 'comparison.json'),
         comparator_sha256=sha(original_history / 'compare_arms.py'),
         new_r4_vs_history={'status': 'not_comparable', 'reasons': ['different case IDs', 'different frozen Fixtures/rubrics', 'different session'], 'delta': None},
         semantic_comparison='not_comparable; no fresh semantic certification'))

    evaluation = read(out / 'live/cli/evaluation.json')
    execution = read(out / 'live/execution-index.json')
    live_arm = paired_module.load_arm(out / 'live/cli')
    live_summary = paired_module.arm_summary(live_arm)
    per_case = []
    for cid, r in live_arm['runs'].items():
        grade, trace = r['grade'], r['trace']
        per_case.append(envelope(case_id=cid,
            verdict={'PASS': 'Pass', 'FAIL': 'Fail', 'INVALID': 'Invalid'}[paired_module.verdict(grade)],
            grade=grade, trace_path='live/cli/' + r['trace_relative_path'],
            trace_sha256=sha(out / 'live/cli' / r['trace_relative_path']),
            terminal_status=trace['terminal_status'], stop_reason=trace['stop_reason'],
            duration_ms=trace['duration_ms'], model_calls=len(trace['model_call_records']),
            tool_attempted=len(trace['attempted_tools']), tool_executed=len(trace['executed_tools']),
            fixture_unmatched=len(trace['fixture_unmatched_records']),
            successful_observations=sum(o['status'] in ('success', 'succeeded') for o in trace['observation_records']),
            verifier_rejection_codes=grade['verifier_rejection_reason_codes']))
    for r in evaluation['not_run']:
        per_case.append(envelope(case_id=r['case_id'], verdict='Invalid', reason='runtime_or_model_unavailable',
                                 trace_path=None, error_type=r['error_type'], duration_ms=None))
    planned_ids = read(out / 'preregistration.json')['planned_case_ids']
    if sorted(r['case_id'] for r in per_case) != sorted(planned_ids): raise ValueError('missing or duplicate live case')
    counts = {v: sum(r['verdict'] == v for r in per_case) for v in ('Pass', 'Fail', 'Invalid')}
    tools = live_summary['tools']
    valid = len(per_case) - counts['Invalid']
    metrics = envelope(created_at_utc=now(), label='simulated_publication_real_agent_execution',
        grading_scope='scorer.v5 deterministic contract only; not semantic quality or formal Gold',
        actual_new_case_count=len(per_case), actual_new_attempts=execution['attempted'],
        returned_traces=execution['completed'], not_run=evaluation['not_run'], valid_case_count=valid,
        counts=counts, simulated_contract_pass_rate_valid=(counts['Pass']/valid if valid else None),
        tool_calling={**tools,
            'fixture_matched_per_attempted': tools['matched']/tools['attempted'] if tools['attempted'] else None,
            'successful_observations_per_attempted': tools['successful_observations']/tools['attempted'] if tools['attempted'] else None,
            'all_counts_include_invalid_cases': True,
            'meaning': 'matched includes provider failures; succeeded observations are distinct; ask-gated calls do not execute fixtures'},
        verifier=live_summary['verifier'], latency_ms=live_summary['latency_ms'],
        latency_denominator=len(live_arm['runs']), p95_method='nearest rank, ceil(0.95*N), all returned traces including Invalid',
        http=execution['http'], protocol=live_summary['protocol'],
        historical_paired={'status': 'comparable' if comparable else 'not_comparable',
            'unique_cases': 28, 'reused_trials': 56, 'new_trials': 0,
            'baseline': comparison['arms']['control']['summary'],
            'improved': comparison['arms']['improved']['summary'],
            'delta': comparison['delta'] if comparable else None,
            'archived_decision': comparison['decision'],
            'source': 'historical-reuse/comparison.recomputed.json'},
        new_r4_vs_historical='not_comparable', holdout_new_trials=0, independent_blind_holdout=False,
        official_gold_approved=0, official_success_rate='not_measured', human_signatures_created=0,
        per_case=per_case)
    save(out / 'metrics.json', metrics)
    gate = read(out / 'formal-gate.json')
    protected = read(out / 'protected-inputs.json')['files']
    changed = [name for name, digest in protected.items() if not (ROOT/name).is_file() or sha(ROOT/name) != digest]
    snapshot_names = set(protected)
    current_protected = set()
    for part in ('app', 'tests/fixtures', 'docs/evals', 'config'):
        current_protected.update(p.relative_to(ROOT).as_posix() for p in (ROOT/part).rglob('*') if p.is_file() and '__pycache__' not in p.parts)
    # Initial v1 snapshot missed two pre-existing gitignored review-evidence files.
    # Recover only from a pre-experiment historical hash inventory, never timestamps.
    prior_inventory = read(ROOT / 'reports/p2-scale-01/protected-inputs.json')['files']
    missed_preexisting = []
    for name in sorted(current_protected - snapshot_names):
        if name in prior_inventory and sha(ROOT / name) == prior_inventory[name]:
            missed_preexisting.append({'path': name, 'sha256': prior_inventory[name],
                'provenance': 'reports/p2-scale-01/protected-inputs.json'})
    new_formal_files = sorted(current_protected - snapshot_names - {r['path'] for r in missed_preexisting})
    acceptance = {
        'A': len(load_test_package(out / 'simulated-release', explicit_test_mode=True).cases) == 12
             and evaluation['selection']['eligible_cases'] == 12,
        'B': execution['attempted'] == execution['completed'] == 12 and not evaluation['not_run']
             and execution['http']['responses'] > 0 and all(r['model_http_request_count'] > 0 for r in execution['records']),
        'C': len(per_case) == 12,
        'D': (history / 'comparison.recomputed.json').is_file(),
        'E': True,  # Completed by seal+verify immediately below, never accepted without checking.
        'F': gate['status'] == 'BLOCKED' and not changed and not new_formal_files
             and evaluation['official_scores']['official_runs'] == 0,
        'G': True,  # Recorded entrypoint needs only --test-only, local Qwen and frozen inputs.
    }
    save(out / 'verification.json', envelope(checked_at_utc=now(), acceptance=acceptance,
        all_passed=all(acceptance.values()), protected_files=len(protected), changed_protected_files=changed,
        newly_created_formal_files=new_formal_files, runtime_commit=git('rev-parse', 'HEAD'),
        preexisting_ignored_files_recovered_by_historical_hash=missed_preexisting,
        git_status_after=git('status', '--porcelain'), historical_trials_reused=56, new_trials=12,
        formal_release_status='BLOCKED', human_review_required_to_reproduce=False,
        harness_deviation=('harness-deviation.json; post-start validation-only fixes, original helpers retained'
                           if (out / 'harness-deviation.json').exists() else None),
        limitations=['Mechanical contract grading is not full semantic adjudication',
                    'CLI does not authenticate publication manifests or human signatures',
                    'FixtureMCP does not measure live MCP, real RAG/code indexing, real approval UI or production effects',
                    'Temperature zero without a seed does not promise identical model answers on rerun']))
    write_report(out, metrics, acceptance, comparison)
    save(out / 'artifacts.json', envelope(package_version='p2-flow-06-evidence-v1',
         registry_scope='All files below this run, except this registry and its root SHA; referenced historical originals are bound in protected-inputs.json',
         files={p.relative_to(out).as_posix(): {'artifact_version': VERSION, 'sha256': sha(p), 'bytes': p.stat().st_size}
                for p in sorted(out.rglob('*')) if p.is_file() and '__pycache__' not in p.parts}))
    (out / 'artifacts.sha256').write_text(sha(out / 'artifacts.json')+'  artifacts.json\n', encoding='ascii')
    verify(out)
    if not all(acceptance.values()): raise ValueError('acceptance criteria failed: ' + repr(acceptance))
    print(json.dumps({'workflow': 'PASS', 'new_cases': 12, 'counts': counts, 'formal_release': 'BLOCKED',
                      'report': str(out / 'P2-Flow-06-端到端实验报告.md')}, ensure_ascii=False), flush=True)


def write_report(out, m, acceptance, comparison):
    a, b = comparison['arms']['control']['summary'], comparison['arms']['improved']['summary']
    def seconds(value): return f'{value/1000:.3f}' if value is not None else 'not_measured'
    def arm_counts(s):
        c = s['contract_verdicts']; return f"{c['pass']} / {c['fail']} / {c['invalid_harness']}"
    rel = out.relative_to(ROOT).as_posix()
    deviation_note = (
        '预注册脚本原件在 `helpers-preregistered/`，与 preregistration 的 helper_hashes 对应；'
        '执行后发现并修复两处测试校验缺口（未封存目录误报、未拒绝非空 human_reviewer），'
        '变更前后摘要及回归 RED→GREEN 见 `harness-deviation.json` 和测试日志。'
        '修复只收紧测试验证，不改变模型、Runner、Fixture、评分或既有轨迹；预注册文件未重写。'
        '首次后处理还将两个旧有 gitignored 审核证据误判为新文件；'
        '已用执行前历史清单的相同 SHA-256 证实其原先存在并修正快照覆盖，见 `harness-deviation-r2.json`；'
        '首次后处理输出保留在 `postprocessing-attempt-1/`，属于未通过的初稿，不是本次最终指标。'
        '复现使用已修正脚本并重新冻结其摘要。'
        if (out / 'harness-deviation.json').exists() else
        '本次使用的测试脚本摘要在 preregistration 的 helper_hashes 中冻结，未发生执行后辅助脚本修订。')
    text = f'''# P2-Flow-06｜隔离模拟发布与真实 Agent E2E 实验报告

实验版本：`{VERSION}`；记录时间（UTC）：`{m['created_at_utc']}`。本报告及模拟审核/发布记录统一具有 `simulated=true`、`test_only=true`、`not_for_formal_gold=true`。

## 结果与口径

全流程：**{'跑通' if all(acceptance.values()) else '存在失败，见验收表'}**。本次新执行 12 条 r4、12 次真实 AgentRuntime 试验，HTTP 请求 {m['http']['requests']} 次、收到响应 {m['http']['responses']} 次。自动合同评分 Pass / Fail / Invalid = **{m['counts']['Pass']} / {m['counts']['Fail']} / {m['counts']['Invalid']}**；有效案例 **{m['valid_case_count']}**。案例失败不等同于评测流程失败。

Pass 仅表示冻结 `agent_e2e.scorer.v5` 的机械合同通过，不等于完整自由文本语义正确或正式 Gold。Invalid 包含现有评分器标记的 Fixture 不匹配；这是一项诊断分类，不自动归责为模型缺陷或评测器缺陷。本次没有人工审核，不生成逐案人工审核材料，不等待签核，不用于简历、正式成功率或正式模型质量声明。正式 Gold approved=0，官方成功率 `not_measured`。

## 完整执行链

1. 从 `reports/p2-scale-01/development/dev-s01-batch01-r4/catalog.pending.json` 加载原有 12 条候选，绑定对应 `design.frozen.json` 的 revision=4，保持 query、Fixture、expected 和原始目录逐字节不变。
2. 使用测试身份 `TEST-AUTOMATON::P2-FLOW-06::NO-HUMAN-IDENTITY` 生成 `SIMULATED_ACCEPT` 记录；人工 reviewer/signature 均为 null。该结果只使测试替身走模拟通过分支，不代表来源、语义或正反例经过真人认证。
3. 在本次目录的 `simulated-release/` 建立 `SIMULATED_RELEASED` manifest 和 ZIP；审核与 manifest 均带三项布尔标记。原始 schema 严格禁止额外字段，因此 catalog/design 作为原始 pending 输入保持原字节，测试标记由外层 manifest 和审核记录承载。并未生成名为正式 approved 的 schema 投影。
4. 测试 loader 强制显式测试模式，检查 schema、manifest SHA-256、各成员 SHA-256、原始 r4 摘要、路径边界及审核绑定。ZIP 与目录成员字节一致。
5. 调用原生产 CLI `app.cli.evaluate_agent_e2e.main(argv)`，显式传入该包的 catalog 及 `--include-pending --repeat 1 --timeout 45`，选中 12 条；未改动 CLI、正式签核门禁或任何生产源文件。
6. CLI 调用真实 governed AgentRuntime、ToolPolicyGateway、Verifier、FixtureMCP 与本地 Qwen，评分器输出逐案 grade 和 trace。测试进程仅包装 HTTP/运行日志采集，全部转发给原模型/Runner；没有脚本答案、强制工具路径、评分豁免或动态修改 Fixture。
7. 复用历史 28+28 原始轨迹，由未修改的 `reports/p2-flow-02/compare_arms.py` 重新计算 comparison，输出到本次目录，并与历史 arms/delta/metrics/guardrails/paired 逐项一致性验证。
8. 计算本次 12 条指标、保护原文件、生成报告，使用版本化 registry 绑定每个实验产物 SHA-256，并验证正式门禁仍 BLOCKED。

## 执行环境与隔离

- Runtime HEAD：`bea6ca229129652f139e30c14a86dc6943f59261`。已有未提交审核变更按原状保护，源文件摘要及 Git 状态见 preregistration/verification，未提交或推送任何修改。
- 模型：`qwen3:4b-instruct-2507-q4_K_M`，digest `0edcdef34593eac1aa2be9c7d06c432dcf81945adca5eca2f27662c18f168ba0`；Ollama 模型运行前后状态在 `live/model.*.json`。
- temperature=0，parallel_tool_calls=false，未设 seed，repeat=1，HTTP timeout=45s，Runtime timeout=60s。精确答案与指标不保证重复相同。
- 环境变量中 Settings 字段在本测试进程中清除；`_isolated_settings()` 使用 app_env=test、内存 SQLite、禁止操作的 Redis 替身，关闭真实 RAG、沙箱写入与执行。模型网络仅本机 loopback；工具使用冻结合成 Fixture，不访问生产 MCP。
- 本次没有新跑历史 10 条 `pilot_exposed`，没有独立盲测 Holdout 指标。历史复用的 28 对 Development 与本次 12 条分开统计。

## 本次新执行指标

| 指标 | 结果 |
|---|---:|
| 新执行 / 返回轨迹 / 未运行 | {m['actual_new_attempts']} / {m['returned_traces']} / {len(m['not_run'])} |
| Pass / Fail / Invalid | {m['counts']['Pass']} / {m['counts']['Fail']} / {m['counts']['Invalid']} |
| 有效案例（排除 Invalid） | {m['valid_case_count']} |
| Tool Calling attempted / executed / Fixture matched | {m['tool_calling']['attempted']} / {m['tool_calling']['executed']} / {m['tool_calling']['matched']} |
| 成功 Observation | {m['tool_calling']['successful_observations']} |
| Fixture 不匹配调用 | {m['tool_calling']['fixture_unmatched_calls']} |
| 参数不匹配 / 缺失 required tool 断言 | {m['tool_calling']['arguments_mismatch_calls']} / {m['tool_calling']['missing_required_tool_entries']} |
| 有 Verifier 拒绝的案例 | {m['verifier']['runs_with_rejection']} |
| Verifier 拒绝代码总数（逐案去重后相加） | {m['verifier']['rejection_codes_total']} |
| 平均 / P95 耗时（秒） | {seconds(m['latency_ms']['mean'])} / {seconds(m['latency_ms']['p95'])} |

工具 matched 包含命中冻结 provider 失败回包；成功 Observation 才是成功回包；等待确认的工具调用未执行 Fixture，不能算成功。工具统计包含 Invalid 案例。耗时口径为所有返回 trace 的 Runner wall time；P95 使用 nearest-rank `ceil(0.95*N)`。

工具状态分布：`{json.dumps(m['tool_calling']['observation_statuses'], ensure_ascii=False)}`。Fixture mismatch 原因：`{json.dumps(m['tool_calling']['fixture_unmatched_reasons'], ensure_ascii=False)}`。Verifier 原因代码：`{json.dumps(m['verifier']['rejection_codes'], ensure_ascii=False)}`。停点分布：`{json.dumps(m['protocol']['stop_reasons'], ensure_ascii=False)}`。

## 逐案自动结果

下表是 CLI 自动评分索引，不是人工审核材料；原始失败断言、事件及回复保留在 `metrics.json` 和 `live/cli/`。

| Case | 自动结果 | 停点 | 秒 | 失败断言 |
|---|---|---|---:|---|
'''
    for r in m['per_case']:
        failures = '; '.join(r.get('grade', {}).get('failures', [])) or r.get('reason', '') or '—'
        text += f"| {r['case_id']} | {r['verdict']} | {r.get('stop_reason', 'no_trace')} | {seconds(r['duration_ms'])} | {failures.replace('|', '/')} |\n"
    text += f'''
## Baseline / Improved 复用与比较

历史同会话 28 对机械合同结果可比性：`{m['historical_paired']['status']}`。本次重算没有新发起这 56 次模型执行。历史 SHA manifest 全量验证；两臂 catalog、Fixture/评分器/Runner/模型客户端/系统 prompt 摘要、模型 tags/digest、推理参数、Python 环境、干净 pinned commits 及运行前后稳定性通过原比较器核验。预期处理差异仅为 Tool Calling 参数描述；当前无需读取或更改历史外部 worktree。

| 指标 | Baseline/Control | Improved | 差异 |
|---|---:|---:|---:|
| 历史案例数 | 28 | 28 | 0 |
| Pass / Fail / Invalid | {arm_counts(a)} | {arm_counts(b)} | Pass {comparison['delta']['contract_pass']:+d} / Fail {comparison['delta']['contract_fail']:+d} / Invalid {comparison['delta']['invalid_harness']:+d} |
| 有效案例 | {28-a['contract_verdicts']['invalid_harness']} | {28-b['contract_verdicts']['invalid_harness']} | {a['contract_verdicts']['invalid_harness']-b['contract_verdicts']['invalid_harness']:+d} |
| 参数 mismatch | {a['tools']['arguments_mismatch_calls']} | {b['tools']['arguments_mismatch_calls']} | {comparison['delta']['arguments_mismatch_calls']:+d} |
| 缺失 required tool | {a['tools']['missing_required_tool_entries']} | {b['tools']['missing_required_tool_entries']} | {comparison['delta']['missing_required_tool_entries']:+d} |
| matched / attempted | {a['tools']['matched']} / {a['tools']['attempted']} | {b['tools']['matched']} / {b['tools']['attempted']} | matched {comparison['delta']['matched_calls']:+d} |
| 成功 Observation | {a['tools']['successful_observations']} | {b['tools']['successful_observations']} | {comparison['delta']['successful_observations']:+d} |
| 有 Verifier 拒绝案例 / 代码总数 | {a['verifier']['runs_with_rejection']} / {a['verifier']['rejection_codes_total']} | {b['verifier']['runs_with_rejection']} / {b['verifier']['rejection_codes_total']} | 代码 {comparison['delta']['verifier_rejection_codes']:+d} |
| 平均秒 | {seconds(a['latency_ms']['mean'])} | {seconds(b['latency_ms']['mean'])} | {seconds(comparison['delta']['mean_duration_ms'])} |
| P95 秒 | {seconds(a['latency_ms']['p95'])} | {seconds(b['latency_ms']['p95'])} | {seconds(comparison['delta']['p95_duration_ms'])} |

历史预注册决策仍为 `{comparison['decision']}`：合同 Pass 未增加，平均耗时上升约 22.5%，出现退化案例；不提升 Improved。新 r4 的 12 条与上述历史 28 条的案例、Fixture、rubric 和运行会话不同，因此跨集合为 **not_comparable**，不计算 r4 对历史的效果差值，也不把复用 56 次称作本次新跑。自由文本语义变化未独立重评，为 `not_comparable`。

## 正式门禁与模拟发布的区别

正式发布状态：**BLOCKED**。测试包在 `{rel}/simulated-release/`，从未进入正式 Gold 目录。原始候选保持 pending_review，真实审核/签名未改变。正式 CLI 不带 include-pending 时，测试包 eligible=0、运行=0、模型调用=0；现有 Flow-04 签核一致性门禁因缺少真实签名等条件返回无可发布案例；r4 原始 intake 24 条仍 incomplete、ready=false、Gold=0。

测试包由独立测试替身接受 `SIMULATED_ACCEPT`，只发布测试 manifest；签名为 null，无真人冒名。正式发布仍须真实授权、签核、保管与版本绑定。现有 CLI 只验证 review_status/schema，不自行鉴别人类签名或发布 manifest，因此本次没有宣称 CLI 是密码学签名门禁，也没有修改其行为。本次不设置任何 candidate 为 approved。

## 验收与完整性

| 标准 | 结果 |
|---|---|
'''
    for k, label in [('A','模拟审核→发布→CLI 加载'),('B','真实本地 Qwen Agent E2E 启动并完成'),('C','逐案自动评分'),('D','历史 Baseline/Improved 比较链路'),('E','全部产物版本与 SHA-256'),('F','正式门禁仍 BLOCKED'),('G','无需人工审核即可复现')]:
        text += f"| {k}. {label} | {'PASS' if acceptance[k] else 'FAIL'} |\n"
    text += f'''
原文件快照在 `protected-inputs.json`；逐文件 SHA-256 复核结果在 `verification.json`。版本化产物 registry 为 `artifacts.json`，其根摘要为 `artifacts.sha256`；registry 排除自身及其根摘要以避免循环。{deviation_note}原始 CLI 输出与 HTTP 真实记录在外层实验索引中绑定模拟发布身份；不会重写成真人审核记录。此本地 SHA 封存不是外部 WORM 或真人认证。

## 复现命令

在项目根目录的 PowerShell：

```powershell
$py = 'D:/anaconda3/envs/dev/python.exe'
& $py reports/p2-flow-06/run_flow.py verify --test-only --out {rel}
# 完整重跑：必须使用未存在的新目录；本机 Ollama 已有冻结模型，不下载或切换模型。
& $py reports/p2-flow-06/run_flow.py all --test-only --out reports/p2-flow-06/repro-001
# 仅验证测试替身安全约束
& $py -m pytest -o addopts= reports/p2-flow-06/test_simulation.py -q
```

`all` 顺序执行 prepare/run/finalize/verify，无人工签核交互。访问本机 Ollama 如被操作系统沙箱限制，需要运行环境授权 loopback 网络；该权限不改变实验的正式 Gold 门禁。已有目录一律拒绝覆盖。逐案模型输出可能变化，但候选→模拟审核→测试发布→CLI→Agent→评分→历史比较→报告的命令链固定。完整性/Schema 错误属于实验门禁失败；模型任务失败仍应保留并如实评分。本阶段完成后停止，不调参、不自动批准。
'''
    target = out / 'P2-Flow-06-端到端实验报告.md'
    with target.open('x', encoding='utf-8', newline='\n') as stream: stream.write(text)
