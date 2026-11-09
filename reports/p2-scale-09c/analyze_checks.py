"""Summarize actual saved offline test results, preserving every failed node."""
import json
from pathlib import Path
import re

OUT = Path(__file__).resolve().parent
def result(label):
    text=(OUT/(label+'.log')).read_text('utf-8',errors='replace')
    nodes={}
    for line in text.splitlines():
        match=re.match(r'^(FAILED|ERROR) (tests/\S+)(?: - (.*))?$',line)
        if match:
            nodes[match[2]]={'status':match[1],'detail':match[3] or ''}
    summary=next((line for line in reversed(text.splitlines()) if re.search(r'\d+ passed.* in ',line)), '')
    return {'summary':summary,'nodes':nodes,
            'execution':json.loads((OUT/(label+'-status.json')).read_text('utf-8'))}

baseline=result('baseline-suite')
final=result('final-suite')
comparison={'baseline':baseline,'final':final,
            'new_failing_nodes':sorted(set(final['nodes'])-set(baseline['nodes'])),
            'resolved_failing_nodes':sorted(set(baseline['nodes'])-set(final['nodes'])),
            'same_failing_node_set':set(final['nodes'])==set(baseline['nodes'])}
(OUT/'suite-comparison.json').write_text(json.dumps(comparison,ensure_ascii=False,indent=2),encoding='utf-8')
print(json.dumps({k:v for k,v in comparison.items() if k not in {'baseline','final'}},ensure_ascii=False))
print(final['summary'])
