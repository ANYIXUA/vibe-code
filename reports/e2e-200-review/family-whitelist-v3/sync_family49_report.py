"""Publish only this task's generated evidence to its owning local repository."""
from pathlib import Path
import json, shutil, hashlib
root=Path(r'D:\Temp\opencode\e2e-ab')
source=root/'family49-v3'
work=Path(r'D:\AgentAIProgect\vibe-code\reports\e2e-200-review')
dest=work/'family-whitelist-v3'
run_dest=work/'whitelist49-verify-003'
assert not dest.exists() and not run_dest.exists()
data=json.loads((source/'comparison.json').read_text('utf-8'))
assert data['new']['completed_runs']==49 and not data['source_drift'] and not data['changed_historical_files']
readme=work/'README.md'
text=readme.read_text('utf-8')
start=text.index('## 探索白名单实现')
end=text.index('## 冻结提交',start)
new=data['new']
section=f'''## 探索白名单实现与族级复验（2026-11-09，已完成）

批签范围保持 49 案；LOOSEN_ARGS 32 案不放宽，MANUAL_REVIEW 25 案与 KEEP_STRICT 17 案不变。

- 构建器采用固定的 18 工具探索族，每工具追加 3 条 blocked 通配 fixture；保留原精确 fixture 优先级。
- 排除 apply_patch/run_test/run_build/git_diff；原断言与 151 案非目标案例不变。当前数据已按族级构建器重建。
- 882 组 fixture 消费检查及 7 项结构测试通过。
- 49 案复验全部完成：Invalid **49 → 15 → {new['invalid_fixture_runs']}**；本轮诊断 Pass={new['scorable_passed_runs']}、Fail={new['scorable_runs']-new['scorable_passed_runs']}。
- 运行使用原本地 Qwen 4B 模型，repeat=1，timeout=30。所有案例保持 pending_review，正式成功率 not_measured。
- 旧逐案白名单复验 001 原件保留；002 因沙箱连接失败排除，真实复验为 003。

详见 [族级复验报告](family-whitelist-v3/最终报告.md)、[逐案对照](family-whitelist-v3/comparison.json)、[原始运行摘要](whitelist49-verify-003/summary.md)。

'''
dest.mkdir()
for name in ['最终报告.md','comparison.json','model-errors.json','verification.json','source-sha256.json','preservation-before.json','plan.md','exclusion-002.json','catalog_200_v3.json','whitelist_49_v3.json']:
    shutil.copy2(source/name,dest/name)
for name in ['continue_family49.py','family49_report.py','sync_family49_report.py']:
    shutil.copy2(root/name,dest/name)
shutil.copytree(root/'whitelist49-verify-003',run_dest)
(source/'README-before.md').write_text(text,encoding='utf-8')
readme.write_text(text[:start]+section+text[end:],encoding='utf-8')
for p in (root/'whitelist49-verify-003').rglob('*'):
    if p.is_file(): assert p.read_bytes()==(run_dest/p.relative_to(root/'whitelist49-verify-003')).read_bytes()
print('Report and 49 traces copied byte-for-byte; README updated:',dest)
