"""Run the prelocked internal pilot once; no publication or production writes."""
import hashlib
import json
import os
import subprocess
import sys
import urllib.request
from collections import Counter
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def now():
    return datetime.now(timezone.utc).isoformat()


def read(p):
    return json.loads(p.read_text(encoding='utf-8'))


def sha(p):
    with p.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def save(p, v):
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open('x', encoding='utf-8', newline='\n') as stream:
        json.dump(v, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write('\n')


def model_state():
    result = {}
    for endpoint in ('version', 'tags', 'ps'):
        with urllib.request.urlopen('http://127.0.0.1:11434/api/'+endpoint, timeout=5) as stream:
            result[endpoint] = json.load(stream)
    return result


def main():
    plan = read(HERE / 'preregistration.json')
    control = Path(plan['control_worktree'])
    assert subprocess.check_output(['git','-C',str(control),'rev-parse','HEAD'],text=True).strip() == plan['control_commit']
    assert not subprocess.check_output(['git','-C',str(control),'status','--porcelain'],text=True).strip()
    for relative, digest in plan['locked_files'].items():
        assert sha(HERE / relative) == digest, relative
    for relative, digest in plan['helpers_sha256'].items():
        assert sha(HERE / relative) == digest, relative
    run = HERE / 'run'
    run.mkdir(exist_ok=False)
    sys.path.insert(0,str(control))
    from app.core.config import Settings
    from app.evals.agent_e2e_schema import load_catalog, SCORER_VERSION
    from app.evals.agent_e2e_runner import run_case, _isolated_settings
    from app.evals.agent_e2e_local_model import LocalToolCallingModel
    from app.evals.agent_e2e_grader import grade_case, summarize_results
    from app.services.codeagent_mcp_tools import redact_sensitive_data
    assert Path(sys.modules[run_case.__module__].__file__).resolve().is_relative_to(control.resolve())
    names = set(Settings.model_fields)
    for field in Settings.model_fields.values():
        alias = field.validation_alias
        if isinstance(alias, str):
            names.add(alias)
        else:
            names.update(getattr(alias,'choices',()))
    names = {key.casefold() for key in names}
    for key in tuple(os.environ):
        if key.casefold() in names:
            del os.environ[key]
    settings = _isolated_settings()
    state = model_state()
    assert any(m['name']==plan['model_id'] and m['digest']==plan['model_digest'] for m in state['tags']['models'])
    save(run/'model.before.json',state)
    capture = [sys.executable,str(ROOT/'reports/p2-flow-02/capture_env.py'),
               '--arm','flow05_control_internal_pilot','--catalog',str(HERE/'freeze/holdout.catalog.pending.json')]
    subprocess.run(capture+['--out',str(run/'environment.before.json')],cwd=control,check=True)
    started = now()
    save(run/'invocation.json',{'started_at_utc':started,'experiment_version':plan['experiment_version'],
          'label':'internal_pilot','preregistration_sha256':sha(HERE/'preregistration.json'),
          'cwd':str(control),'runner_module':str(sys.modules[run_case.__module__].__file__),
          'settings':{'database':'sqlite:///:memory:','redis':'offline forbidden-operation sentinel',
                      'sandbox_write_enabled':settings.codeagent_sandbox_write_enabled,
                      'sandbox_execution_enabled':settings.codeagent_sandbox_execution_enabled,
                      'rag_node_enabled':settings.rag_node_enabled},
          'official_success_rate':'not_measured'})
    class RecordedModel(LocalToolCallingModel):
        def __init__(self):
            super().__init__(plan['endpoint'],plan['model_id'],plan['timeout_seconds_http'])
            self.exchanges=[]

        def _transport(self,payload):
            entry={'started_at_utc':now(),'request':payload}
            self.exchanges.append(entry)
            try:
                raw=super()._transport(payload)
                entry['response']=raw
                return raw
            except Exception as exc:
                entry['error_type']=type(exc).__name__
                raise
            finally:
                entry['finished_at_utc']=now()
    records,grades=[],[]
    for split,name in [('development','development.accept4.pending.json'),('holdout','holdout.catalog.pending.json')]:
        catalog=load_catalog(HERE/'freeze'/name)
        for case in catalog.cases:
            if (run/split/(case.id+'.json')).exists():
                raise RuntimeError('Refusing to rerun an existing trial')
            print('START '+split+' '+case.id,flush=True)
            model=RecordedModel()
            record={'case_id':case.id,'split':split,'label':'internal_pilot','repetition':1,
                    'started_at_utc':now(),'catalog_sha256':sha(HERE/'freeze'/name),
                    'scorer_version':SCORER_VERSION,'execution_verdict_original':None}
            try:
                trace=run_case(case,model,settings=settings)
                grade=grade_case(case,trace)
                grades.append(grade)
                verdict='Invalid' if grade.invalid_harness else 'Pass' if grade.passed else 'Fail'
                record.update(trace=asdict(trace),catalog_grade=asdict(grade),
                              mechanical_verdict=verdict,execution_verdict_original=verdict)
            except Exception as exc:
                record.update(collection_error={'type':type(exc).__name__},mechanical_verdict='Invalid')
            record.update(finished_at_utc=now(),model_http_exchanges=model.exchanges,
                          model_http_request_count=len(model.exchanges))
            target=run/split/(case.id+'.json')
            save(target,redact_sensitive_data(record))
            records.append({'case_id':case.id,'split':split,'path':target.relative_to(HERE).as_posix(),
                            'sha256':sha(target),'mechanical_verdict':record['mechanical_verdict'],
                            'model_http_request_count':len(model.exchanges),
                            'collection_error':record.get('collection_error')})
            print('END '+split+' '+case.id+' '+record['mechanical_verdict']+
                  ' http='+str(len(model.exchanges)),flush=True)
    summary=asdict(summarize_results(grades,repeats=1))
    assert summary['official_runs']==0 and summary['official_success_rate'] is None
    save(run/'execution-index.json',{'experiment_version':plan['experiment_version'],'label':'internal_pilot',
         'started_at_utc':started,'finished_at_utc':now(),'planned':plan['scope']['planned_total'],
         'attempted':len(records),'traces_returned':len(grades),'records':records,
         'mechanical_counts':dict(Counter(r['mechanical_verdict'] for r in records)),
         'raw_summary':summary,'official_success_rate':'not_measured','retries':0})
    subprocess.run(capture+['--out',str(run/'environment.after.json')],cwd=control,check=True)
    save(run/'model.after.json',model_state())
    mismatches=[path for path,digest in read(HERE/'protected-inputs.json').items() if sha(Path(path))!=digest]
    save(run/'integrity.after.json',{'checked_at_utc':now(),'protected_inputs':len(read(HERE/'protected-inputs.json')),
         'mismatches':mismatches,'control_commit':subprocess.check_output(['git','-C',str(control),'rev-parse','HEAD'],text=True).strip(),
         'control_status_porcelain':subprocess.check_output(['git','-C',str(control),'status','--porcelain'],text=True).strip(),
         'no_tuning_performed':True,'publication_performed':False})
    assert not mismatches
    print(json.dumps({'attempted':len(records),'counts':dict(Counter(r['mechanical_verdict'] for r in records)),
                      'official_success_rate':'not_measured','publication_performed':False}),flush=True)


if __name__=='__main__':
    main()
