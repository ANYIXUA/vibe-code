"""Read-only replay of the known conflict; not an Agent evaluation or rescore."""
from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT))
os.environ['CODEAGENT_GOLDEN_OFFLINE'] = '1'
from app.core.network_policy import install_offline_socket_guard
install_offline_socket_guard()
from app.services.codeagent_safe_fallback import RuntimeOutcomeSnapshot, ValidatedExecutionEvent, validate_response

source = ROOT/'reports/p2-scale-09/phase-b/online/improved-02/traces/030.json'
score_path = source.parent.parent/'scores/030.json'
trace = json.loads(source.read_text('utf-8'))['trace']
score = json.loads(score_path.read_text('utf-8'))
assert trace['case_id'] == 'dev-s02-098' and score['outcome'] == 'Fail'
# Archives omit principal identity. This namespace binds facts to this one local
# artifact only; it is not evidence of live tenant authorization.
audience = ('offline-archive', 'improved-02/030', 'local-replay', 'offline-auditor')
ledger = {entry['tool_call_id']:entry for entry in trace['ledger_records']}
facts = []
for observation in trace['observation_records']:
    entry = ledger[observation['tool_call_id']]
    assert entry['tool_name'] == observation['tool_name']
    assert entry['status'] == observation['status'] == 'succeeded'
    assert observation['permission_action'] == 'allow'
    facts.append(ValidatedExecutionEvent(*audience, entry['tool_call_id'],entry['tool_name'],entry['status'],True))
snapshot = RuntimeOutcomeSnapshot(*audience,trace['terminal_status'],trace['stop_reason'],True)
delivery = validate_response(trace['final_answer'],snapshot,tuple(facts),audience=audience)
assert delivery.status == 'safe_fallback_delivered'
result = {'case_id':trace['case_id'],'source':str(source.relative_to(ROOT)),
    'source_sha256':hashlib.sha256(source.read_bytes()).hexdigest(),
    'original_response_sha256':hashlib.sha256(trace['final_answer'].encode()).hexdigest(),
    'original_outcome':score['outcome'],'original_runtime_status':trace['terminal_status'],
    'original_stop_reason':trace['stop_reason'],'delivery':asdict(delivery),
    'runtime_outcome_snapshot':asdict(snapshot),'validated_events':list(map(asdict,facts)),
    'online_model_calls':0,'business_tool_calls':0,'rescore_performed':False,
    'counts_as_original_agent_pass':False,'authorization_scope':'local artifact only; no live principal proof'}
(Path(__file__).parent/'historical-098.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
print(delivery.status, score['outcome'])
