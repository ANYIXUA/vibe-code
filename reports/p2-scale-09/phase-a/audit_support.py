"""Read-only Development archive inspection; stdlib only, never runs the Agent."""
import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import re
import socket
import sys

ROOT = Path(__file__).resolve().parents[3]
OUT = Path(__file__).resolve().parent
OLD = ROOT / 'reports/p2-scale-08'
sys.stdout.reconfigure(encoding='utf-8')


def blocked(*a, **k):
    raise RuntimeError('Phase A forbids all network access')


socket.socket.connect = blocked
socket.socket.connect_ex = blocked
socket.socket.sendto = blocked
socket.socket.bind = blocked
socket.create_connection = blocked


def rel(p):
    return p.relative_to(ROOT).as_posix()


def read(p):
    p = Path(p)
    if 'holdout' in str(p).casefold():
        raise RuntimeError('Holdout path forbidden: ' + str(p))
    return json.loads(p.read_text(encoding='utf-8-sig'))


def write(name, data):
    (OUT / name).write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + '\n', encoding='utf-8')


def snapshot():
    manifest = read(OLD / 'freeze/freeze-manifest.json')
    paths = {p for p in OLD.rglob('*') if p.is_file()}
    paths.update(ROOT / n for n in manifest['files'] if 'holdout' not in n.casefold())
    assert not any('holdout' in str(p).casefold() for p in paths)
    files = {rel(p): sha256(p.read_bytes()).hexdigest() for p in sorted(paths)}
    drift = [n for n, h in manifest['files'].items() if 'holdout' not in n.casefold() and files[n] != h]
    return {'files': files, 'protected_scale08_files': sum(n.startswith('reports/p2-scale-08/') for n in files),
            'frozen_input_drift': drift, 'holdout_payload_read': False}


def strip_ids(value, mapping):
    if isinstance(value, dict):
        return {k: strip_ids(v, mapping) for k, v in value.items()}
    if isinstance(value, list):
        return [strip_ids(v, mapping) for v in value]
    if isinstance(value, str):
        for a, b in sorted(mapping.items(), key=lambda x: -len(x[0])):
            value = value.replace(a, b)
        # Run/task identity is not a model decision; retain every business value.
        value = re.sub(r'\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b', '<uuid>', value)
        return value
    return value


def extract():
    manifest = read(OLD / 'freeze/freeze-manifest.json')
    catalog = read(ROOT / 'reports/p2-scale-04/dataset-v4/catalog.pending.json')['scenarios']
    cases = {c['id']: c for c in catalog}
    assert set(cases) == set(manifest['planned_case_ids']) and len(cases) == 160
    rows = []
    for index, cid in enumerate(manifest['planned_case_ids'], 1):
        row = {'case_id': cid, 'index': index, 'task': cases[cid]['query'],
               'expected': cases[cid]['expected'], 'fixtures': cases[cid]['mcp_fixtures'], 'runs': {}}
        for run in ['run-01', 'run-02']:
            base = OLD / 'online' / run
            p = base / 'traces' / f'{index:03}.json'
            raw = read(p)
            t = raw['trace']
            s = read(base / 'scores' / p.name)
            assert cid == t['case_id'] == s['case_id']
            mapping = {}
            calls = []
            verifications = []
            for ei, e in enumerate(t['event_records']):
                payload = e.get('payload', {})
                if e['event'] == 'tool_policy_decided':
                    calls.append({'event_index': ei, 'turn': next((x['payload'].get('turn') for x in reversed(t['event_records'][:ei]) if x['event'] == 'tool_call_started'), None),
                                  'tool': payload['tool'], 'arguments': payload.get('arguments_summary'),
                                  'policy': payload['permission_action'], 'reason': payload.get('reason'),
                                  'call_id': payload.get('tool_call_id')})
                if e['event'] == 'tool_call_completed':
                    o = payload['observation']
                    mapping[o['tool_call_id']] = f'CALL_T{o.get("turn")}'
                    if o.get('model_tool_call_id'):
                        mapping[o['model_tool_call_id']] = f'MODEL_CALL_T{o.get("turn")}'
                    same = next((c for c in reversed(calls) if c['call_id'] == o['tool_call_id']), None)
                    if same is not None:
                        same['observation'] = o
                v = payload.get('verification') or payload.get('result', {}).get('verification')
                if v:
                    verifications.append({'event_index': ei, 'event': e['event'], 'turn': payload.get('turn'), 'verification': v})
            http = []
            for ex in s['http_exchanges']:
                hp = base / 'http' / f'exchange-{ex:05}.json'
                h = read(hp)
                messages = h['request']['messages']
                turn = next((int(m[1]) for x in messages if x['role'] == 'system' and isinstance(x.get('content'), str)
                             and (m := re.match(r'Execution budget: turn (\d+) of ', x['content']))), None)
                msg = (h.get('response') or {}).get('choices', [{}])[0].get('message', {})
                tools = []
                for tc in msg.get('tool_calls') or []:
                    mapping[tc['id']] = f'MODEL_CALL_T{turn}'
                    f = tc.get('function', {})
                    try:
                        args = json.loads(f.get('arguments', '{}'))
                    except ValueError:
                        args = f.get('arguments')
                    tools.append({'tool': f.get('name'), 'arguments': args})
                content = msg.get('content') or ''
                decision = None
                try:
                    decision = json.loads(content.strip().removeprefix('```json').removesuffix('```').strip())
                except ValueError:
                    pass
                http.append({'path': rel(hp), 'exchange': ex, 'turn': turn,
                             'kind': 'agent_decision' if turn is not None else 'entity_or_auxiliary',
                             'request': h['request'], 'message': msg, 'tools': tools, 'content': content,
                             'parsed_content': decision, 'failure': h.get('failure'), 'status': h.get('status'),
                             'response_complete': h.get('response_complete'),
                             'finish_reason': (h.get('response') or {}).get('choices', [{}])[0].get('finish_reason'),
                             'latency_ms': h.get('latency_ms'), 'wall_limit_seconds': h.get('wall_limit_seconds')})
            result = {'trace_path': rel(p), 'score_path': rel(base / 'scores' / p.name),
                      'outcome': s['outcome'], 'invalid_reason': s['invalid_reason'],
                      'terminal_status': t['terminal_status'], 'stop_reason': t['stop_reason'],
                      'final_answer': t['final_answer'], 'verifier_accepted': t['verifier_accepted'],
                      'score_failures': s['grade']['failures'], 'calls': calls,
                      'observations': t['observation_records'], 'matched_fixtures': raw['matched_fixtures'],
                      'fixture_unmatched': t['fixture_unmatched_records'], 'fixture_faults': raw['fixture_contract_faults'],
                      'verifications': verifications, 'http': http,
                      'events': [{'event_index': i, **e} for i, e in enumerate(t['event_records'])
                                 if e['event'] not in {'failed', 'completed', 'tool_call_completed', 'tool_policy_decided'}],
                      'id_mapping': mapping}
            row['runs'][run] = result
        a, b = [row['runs'][n]['outcome'] for n in ['run-01', 'run-02']]
        row['group'] = 'both_pass' if a == b == 'Pass' else 'exactly_one_pass' if 'Pass' in (a, b) else 'neither_pass'
        rows.append(row)
    write('review-dossier.json', rows)
    print('Cases', len(rows), 'groups', dict(Counter(r['group'] for r in rows)))
    print('Stops', {run: dict(Counter(r['runs'][run]['stop_reason'] for r in rows)) for run in ['run-01', 'run-02']})


def show(start, end, mode):
    for row in read(OUT / 'review-dossier.json')[start-1:end]:
        print('\n###', row['index'], row['case_id'], row['group'], row['task'])
        print('EXPECT', json.dumps(row['expected'], ensure_ascii=False))
        for name, r in row['runs'].items():
            print(name, r['outcome'], r['stop_reason'], 'SCORE', r['score_failures'])
            for c in r['calls']:
                o = c.get('observation', {})
                print(' CALL', c['turn'], c['tool'], c['arguments'], c['policy'], o.get('status'), json.dumps(o.get('result'), ensure_ascii=False))
            for h in r['http']:
                if mode == 'full' or not h['tools']:
                    print(' HTTP', h['exchange'], 'T', h['turn'], h['failure'], h['finish_reason'], h['content'])
            for v in r['verifications']:
                print(' VERIFY', v['turn'], v['verification'])
            print(' FINAL', r['final_answer'])


if __name__ == '__main__':
    cli = argparse.ArgumentParser()
    cli.add_argument('action', choices=['snapshot', 'extract', 'show', 'verify'])
    cli.add_argument('--start', type=int, default=1)
    cli.add_argument('--end', type=int, default=10)
    cli.add_argument('--mode', default='compact')
    args = cli.parse_args()
    if args.action == 'snapshot':
        assert not (OUT / 'protected-inputs-before.json').exists()
        s = snapshot()
        write('protected-inputs-before.json', s)
        print({k: v for k, v in s.items() if k != 'files'})
    elif args.action == 'extract':
        extract()
    elif args.action == 'show':
        show(args.start, args.end, args.mode)
    elif args.action == 'verify':
        before = read(OUT / 'protected-inputs-before.json')
        after = snapshot()
        changed = sorted(k for k in before['files'].keys() | after['files'].keys() if before['files'].get(k) != after['files'].get(k))
        write('protected-inputs-after.json', after)
        result = {'protected_files': len(before['files']), 'protected_scale08_files': before['protected_scale08_files'],
                  'changed_paths': changed, 'frozen_input_drift': after['frozen_input_drift'],
                  'status': 'unchanged' if not changed and not after['frozen_input_drift'] else 'FAILED',
                  'model_api_requests': 0, 'holdout_payload_read': False}
        write('preservation-verification.json', result)
        print(result)
        assert result['status'] == 'unchanged'
