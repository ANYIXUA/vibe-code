"""Explicit Development-only entrypoint; Holdout cannot be selected."""
import argparse
import os
from pathlib import Path
import sys
import build as b

def main():
    p=argparse.ArgumentParser();p.add_argument('--dataset',type=Path,required=True);p.add_argument('--output',type=Path,required=True)
    a=p.parse_args();dataset=a.dataset.resolve();output=a.output.resolve()
    if not dataset.is_relative_to(b.HERE) or not output.is_relative_to(b.HERE/'evaluations'):
        p.error('dataset must be under p2-scale-02; output must be under p2-scale-02/evaluations')
    manifest=b.read(dataset/'manifest.json');catalog=dataset/'development/catalog.pending.json'
    assert b.sha(catalog)==manifest['development_sha256']
    cases=b.load_catalog(catalog).cases
    assert len(cases)==160 and all(c.review_status=='pending_review' and not c.id.startswith('hold') for c in cases)
    from app.core.config import Settings
    keys=set(Settings.model_fields)
    for field in Settings.model_fields.values():
        alias=field.validation_alias
        if isinstance(alias,str):keys.add(alias)
        else:keys.update(getattr(alias,'choices',()))
    keys={k.casefold() for k in keys}
    for k in list(os.environ):
        if k.casefold() in keys:del os.environ[k]
    from app.cli.evaluate_agent_e2e import main as evaluate
    return evaluate(['--catalog',str(catalog),'--output-dir',str(output),'--include-pending','--repeat','1',
                     '--model-base-url','http://127.0.0.1:11434/v1','--model','qwen3:4b-instruct-2507-q4_K_M','--timeout','45'])

if __name__=='__main__':sys.exit(main())
