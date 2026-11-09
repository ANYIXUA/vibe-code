"""Extract claim binding and response evidence for independent manual attribution."""
import sys
sys.dont_write_bytecode = True
from audit_support import ROOT, OUT, read, write
sys.path.insert(0, str(ROOT))
from app.services.codeagent_tool_claims import detect_tool_claims, parse_tool_claims, verify_tool_claims
from app.services.model_gateway import ModelGateway


def signal(r):
    fs = []
    for h in r['http']:
        if h['turn'] is None or h['tools']:
            continue
        d = h['parsed_content']
        answer = d.get('final_answer') if isinstance(d, dict) else h['content']
        claims = (d.get('tool_claims') or []) if isinstance(d, dict) else []
        if not isinstance(answer, str):
            answer = str(answer)
        parser_error = None
        action = None
        try:
            parsed = ModelGateway._parse_agent_decision(h['message'])
            action = parsed.action
            codes, missing, _ = verify_tool_claims(answer, parsed.tool_claims,
                [o for o in r['observations'] if o.get('turn', 0) < h['turn']])
        except Exception as e:
            codes, missing = ['offline_parse_error'], [str(e)]
            parser_error = str(e)
        dets = []
        for x in detect_tool_claims(answer, [c['tool'] for c in r['calls']]):
            same = [c for c in claims if c.get('tool_name') == x.tool_name and c.get('text') in answer]
            covering = [c for c in same if (i := answer.find(c['text'])) <= x.start and i + len(c['text']) >= x.end]
            dets.append({'tool': x.tool_name, 'type': x.claim_type, 'span': answer[x.start:x.end],
                         'covered': bool(covering), 'same_tool_exact_claims': same})
        fs.append({'turn': h['turn'], 'http': h['path'], 'finish_reason': h['finish_reason'],
                   'answer': answer, 'claims': claims, 'replay_codes': codes, 'replay_missing': missing,
                   'detections': dets, 'failure': h['failure'], 'structured': isinstance(d, dict),
                   'parser_error': parser_error, 'parsed_action': action})
    return fs


if __name__ == '__main__':
    rows = read(OUT / 'review-dossier.json')
    if len(sys.argv) == 1:
        result = {row['case_id']: {name: signal(r) for name, r in row['runs'].items()} for row in rows}
        write('claim-evidence.json', result)
        print('claim evidence', len(result))
    else:
        sig = read(OUT / 'claim-evidence.json')
        start, end = map(int, sys.argv[1:3])
        for row in rows[start-1:end]:
            print('\n#', row['index'], row['case_id'], row['group'], row['task'][:65])
            print('EXP', row['expected']['answer_contract']['required_facts'])
            for name, r in row['runs'].items():
                print(name, r['outcome'], r['stop_reason'], 'SCORE', r['score_failures'] if r['stop_reason']=='completed' else [x for x in r['score_failures'] if not x.startswith(('missing_fact:','missing_disclosure:'))])
                print('CALLS', [(c['turn'],c['tool'],c['arguments'], c['policy'], c.get('observation',{}).get('status')) for c in r['calls']])
                print('LENGTH', [h['turn'] for h in r['http'] if h['finish_reason']=='length'])
                print('DECISIONS',[(h['turn'],[x['tool'] for x in h['tools']] or (h['parsed_content'].get('action') if isinstance(h['parsed_content'],dict) else 'text'),h['failure']) for h in r['http'] if h['turn'] is not None])
                s = sig[row['case_id']][name]
                if s:
                    last=s[-1]
                    print('LAST',last['turn'],last['answer'][:170], 'REPLAY',list(dict.fromkeys(last['replay_codes'])))
                    bad=[d for d in last['detections'] if not d['covered']]
                    if last['finish_reason']!='length':
                        print('UNCOVERED', [(d['tool'],d['type'],d['span'][:110],len(d['same_tool_exact_claims'])) for d in bad])
                print('VERIFY',list(dict.fromkeys(str(v['verification']['reason_codes']) for v in r['verifications'])))
