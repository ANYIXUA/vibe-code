"""Read-only full quality verification; never imports or calls a model client."""
from pathlib import Path
import json
import sys
import build as b

def verify(folder):
    manifest=b.read(folder/'manifest.json')
    assert (folder/'manifest.sha256').read_text().split()[0]==b.sha(folder/'manifest.json')
    for path,digest in manifest['files'].items():assert b.sha(folder/path)==digest,path
    for path,digest in b.read(folder/'protected-inputs.json').items():assert b.sha(b.ROOT/path)==digest,path
    assert b.sha(Path(b.__file__))==manifest['source_code_sha256']
    checked=0;fixture_count=0;route_count=0
    domains={}
    for split,part,count in [('development','development',160),('holdout','holdout-quarantine',40)]:
        base=folder/part
        catalog=b.load_catalog(base/'catalog.pending.json');assert len(catalog.cases)==count
        assert all(c.review_status=='pending_review' for c in catalog.cases)
        sources=b.read(base/'sources.frozen.json')['sources']
        domains[split]={s['domain'] for s in sources}
        for p in sorted((base/'batches').glob('*.design.json')):
            for e in b.read(p)['cases']:
                b.old.validate_provenance(e)
                source_key=e['provenance']['basis_sources'][0]['key']
                assert any(s['key']==source_key and s['source_family']==e['source_family'] for s in sources)
                assert b.check_entry(e)['pass'],e['case']['id']
                c=b.validate_case(e['case'],known_tools=b.TOOLS)
                covered=set()
                for r in e['routes']:
                    adapter=b.FixtureMCP(c.mcp_fixtures)
                    for step in r['steps']:
                        before=list(adapter._remaining)
                        result=adapter(step['tool_name'],step['arguments'])
                        assert not adapter.unmatched_records
                        for f in before:
                            if f not in adapter._remaining:
                                covered.add(c.mcp_fixtures.index(f))
                    route_count+=1
                assert covered==set(range(len(c.mcp_fixtures))),(c.id,'uncovered fixture')
                bad=b.FixtureMCP(c.mcp_fixtures)
                bad('__undeclared_quality_probe__',{})
                assert bad.unmatched_records[0].mismatch_reason=='tool_undeclared'
                fixture_count+=len(covered);checked+=1
    assert not domains['development']&domains['holdout']
    r4=b.read(b.ROOT/'reports/p2-scale-01/development/dev-s01-batch01-r4/design.frozen.json')
    assert b.old.inspect_design(r4)['pass']
    active=b.read(folder/'development/catalog.pending.json')['scenarios']
    for e in r4['cases']:assert next(c for c in active if c['id']==e['case']['id'])==e['case']
    assert checked==188
    print(json.dumps({'verified_candidates':checked+12,'new_fixture_entries_all_covered':fixture_count,
                      'new_legal_routes':route_count,'source_digests':'PASS','holdout_domain_isolation':'PASS',
                      'model_calls':0,'gold_approved':0,'manifest_sha256':b.sha(folder/'manifest.json')}))

if __name__=='__main__':verify(Path(sys.argv[1]).resolve())
