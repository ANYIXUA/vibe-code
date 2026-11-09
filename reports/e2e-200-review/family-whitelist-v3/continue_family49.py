"""Freeze and verify the existing family whitelist implementation; preserve prior runs."""
import sys, json, hashlib
from pathlib import Path
from collections import Counter
sys.path.insert(0, r'D:\AgentAIProgect\vibe-code')
from app.evals import agent_e2e_catalog_200 as builder
from app.evals.agent_e2e_schema import load_catalog
from app.evals.agent_e2e_fixture import FixtureMCP
from app.services.codeagent_mcp_tools import list_mcp_tools

ROOT = Path(r'D:\Temp\opencode\e2e-ab')
OUT = ROOT/'family49-v3'
OUT.mkdir(exist_ok=False)
def dump(name, value):
    (OUT/name).write_text(json.dumps(value, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
def sha(path): return hashlib.sha256(path.read_bytes()).hexdigest()
signed = set(json.loads((ROOT/'whitelist_signed.json').read_text('utf-8')))
excluded = {'apply_patch','run_test','run_build','git_diff'}
assert len(signed) == 49 and signed == set(builder.EXPLORE_WHITELIST_CASES)
assert len(builder.EXPLORE_FAMILY) == 18 and builder.EXPLORE_ATTEMPTS == 3
assert set(builder.EXPLORE_FAMILY) == {t.name for t in list_mcp_tools()} - excluded
old = json.loads(Path(builder.CATALOG_PATH).read_text('utf-8'))
new = builder.build_catalog()
original_apply = builder._apply_explore_whitelist
try:
    builder._apply_explore_whitelist = lambda cases: None
    base = builder.build_catalog()
finally:
    builder._apply_explore_whitelist = original_apply
assert len(new['scenarios']) == 200
for b,n,o in zip(base['scenarios'],new['scenarios'],old['scenarios']):
    assert b['id'] == n['id'] == o['id']
    if n['id'] not in signed:
        assert b == n == o
        continue
    prefix = len(b['mcp_fixtures'])
    assert n['mcp_fixtures'][:prefix] == b['mcp_fixtures']
    assert {k:v for k,v in n.items() if k != 'mcp_fixtures'} == {k:v for k,v in o.items() if k != 'mcp_fixtures'}
    added = n['mcp_fixtures'][prefix:]
    assert len(added) == 54
    assert Counter(f['tool_name'] for f in added) == Counter({t:3 for t in builder.EXPLORE_FAMILY})
    assert all(f['status']=='blocked' and not f.get('arguments_match') and not f.get('arguments_contains') for f in added)
    assert not excluded.intersection(f['tool_name'] for f in added)
dump('catalog_200_v3.json',new)
subset = dict(new, scenarios=[s for s in new['scenarios'] if s['id'] in signed])
dump('whitelist_49_v3.json',subset)
cat = load_catalog(OUT/'whitelist_49_v3.json')
checks=0
for case in cat.cases:
    for tool in builder.EXPLORE_FAMILY:
        fixture=FixtureMCP(tuple(f for f in case.mcp_fixtures[-54:] if f.tool_name==tool))
        for i in range(3): assert fixture(tool,{'query':str(i)}).status == 'blocked'
        assert not fixture.unmatched_records
        assert fixture(tool,{'query':'fourth'}).result['fixture_mismatch_reason'] == 'fixture_exhausted'
        checks += 1
    for f in case.mcp_fixtures[:-54]:
        args=dict(f.arguments_contains); args.update(f.arguments_match)
        result=FixtureMCP(case.mcp_fixtures)(f.tool_name,args)
        # For duplicate original matchers the first original fixture still wins.
        baseline=FixtureMCP(case.mcp_fixtures[:-54])(f.tool_name,args)
        assert result == baseline
source=Path(r'D:\AgentAIProgect\vibe-code')
files=[p for p in (source/'app').rglob('*.py')]
dump('source-sha256.json',{str(p.relative_to(source)):sha(p) for p in files})
dump('preservation-before.json',{str(p):sha(p) for d in ['whitelist49-verify-001','e2e-200-pending-001','frozen'] for p in (ROOT/d).rglob('*') if p.is_file()})
dump('verification.json',{'cases':49,'untouched_cases':151,'family':builder.EXPLORE_FAMILY,'excluded':sorted(excluded),'slots_per_tool':3,'fixture_consumer_checks':checks,'subset_sha256':sha(OUT/'whitelist_49_v3.json'),'old_catalog_sha256':sha(Path(builder.CATALOG_PATH)),'all_cases_pending':all(c.review_status=='pending_review' for c in cat.cases)})
print('Verified 49 cases, 151 unchanged cases, 882 tool/slot checks. Frozen:',OUT)
