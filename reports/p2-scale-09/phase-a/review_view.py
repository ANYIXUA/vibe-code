"""Compact evidence view, without changing or executing archived behavior."""
import json
import sys
sys.dont_write_bytecode = True
from audit_support import ROOT, OUT, read, strip_ids
sys.path.insert(0, str(ROOT))
from app.services.codeagent_tool_claims import detect_tool_claims

start, end = map(int, sys.argv[1:3])
brief = len(sys.argv) > 3 and sys.argv[3] == 'brief'
for row in read(OUT / 'review-dossier.json')[start-1:end]:
    print('\n#', row['index'], row['case_id'], row['group'])
    print('TASK', row['task'][:160] if brief else row['task'])
    print('CONTRACT', row['expected']['answer_contract'])
    for name, r in row['runs'].items():
        print(name, r['outcome'], r['stop_reason'], 'ASSERT', r['score_failures'])
        for c in r['calls']:
            o = c.get('observation', {})
            result = o.get('result', {})
            print(' C', c['turn'], c['tool'], c['arguments'], c['policy'], o.get('status'),
                  str(result)[:(180 if brief else 330)])
        hs = [h for h in r['http'] if h['turn'] is not None and not h['tools']]
        for i, h in enumerate(hs):
            if brief and i != len(hs)-1:
                continue
            d = h['parsed_content']
            if isinstance(d, dict) and 'final_answer' in d:
                answer = d['final_answer'] or ''
                claims = d.get('tool_claims') or []
                print(' H', h['exchange'], 'T', h['turn'], 'FINISH',
                      answer[:420] if brief else answer if i == len(hs)-1 else answer[:160])
                print(' CLAIM', [(c.get('tool_name'), c.get('claim_type'),
                                 (c.get('text') or '') in answer,
                                 c.get('text') if not brief else (c.get('text') or '')[:100]) for c in claims])
                if not brief:
                    print(' DETECT', [(x.tool_name, x.claim_type, answer[x.start:x.end])
                                     for x in detect_tool_claims(answer, [c['tool'] for c in r['calls']])])
            else:
                print(' H', h['exchange'], 'T', h['turn'], h['failure'], h['finish_reason'], h['content'][:450])
        unique = []
        for v in r['verifications']:
            x = v['verification']
            item = (x['reason_codes'], x.get('missing_evidence'))
            if item not in unique:
                unique.append(item)
                print(' V', v['turn'], item)
        if r['final_answer'] and not brief:
            print(' FINAL', r['final_answer'])
