"""Explicit test CLI: prepare, publish, run local-Qwen E2E, compare, report and seal."""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
import time
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from simulate import (HERE, ROOT, SOURCE, SOURCE_DIR, VERSION, FLAGS, IDENTITY,
                      canonical, envelope, load_test_package, publish, read, save, sha)

MODEL = 'qwen3:4b-instruct-2507-q4_K_M'
DIGEST = '0edcdef34593eac1aa2be9c7d06c432dcf81945adca5eca2f27662c18f168ba0'
COMMIT = 'bea6ca229129652f139e30c14a86dc6943f59261'


def now(): return datetime.now(timezone.utc).isoformat()


def module(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


def git(*args):
    return subprocess.check_output(['git', '-C', str(ROOT), *args], text=True).strip()


def protected_files():
    tracked = subprocess.check_output(['git', '-C', str(ROOT), 'ls-files', '-z']).decode().split('\0')
    paths = {ROOT / name for name in tracked if name}
    paths.update((ROOT / 'reports').rglob('*'))
    for part in ('app', 'tests/fixtures', 'docs/evals', 'config'):
        paths.update((ROOT / part).rglob('*'))
    return {p.relative_to(ROOT).as_posix(): sha(p) for p in sorted(paths)
            if p.is_file() and HERE not in p.parents and '__pycache__' not in p.parts}


def model_state():
    result = {}
    for part in ('version', 'tags', 'ps'):
        with urllib.request.urlopen('http://127.0.0.1:11434/api/' + part, timeout=5) as response:
            result[part] = json.load(response)
    if not any(m['name'] == MODEL and m['digest'] == DIGEST for m in result['tags']['models']):
        raise ValueError('pinned local Qwen missing')
    return result


def sanitize_settings_env():
    from app.core.config import Settings
    names = set(Settings.model_fields)
    for f in Settings.model_fields.values():
        if isinstance(f.validation_alias, str): names.add(f.validation_alias)
        else: names.update(getattr(f.validation_alias, 'choices', ()))
    names = {n.casefold() for n in names}
    removed = []
    for k in tuple(os.environ):
        if k.casefold() in names:
            removed.append(k)
            del os.environ[k]
    return sorted(removed)


def formal_negative_controls(out):
    from app.cli.evaluate_agent_e2e import evaluate_catalog
    class NeverModel:
        model_id = 'TEST-NEGATIVE-CONTROL-NO-MODEL'
        calls = 0
        def chat_with_tools(self, **kwargs):
            self.calls += 1
            raise AssertionError('formal selection must not execute pending cases')
    gate_model = NeverModel()
    catalog = out / 'simulated-release/catalog.pending.json'
    evaluate_catalog(catalog, gate_model, 1, out / 'formal-selection-negative', include_pending=False)
    selection = read(out / 'formal-selection-negative/evaluation.json')
    assert selection['selection']['eligible_cases'] == 0 and not selection['completed_runs']
    assert selection['reason'] == 'no_approved_cases' and gate_model.calls == 0
    gate = module(ROOT / 'reports/p2-flow-04/check_reviews.py', 'flow04_unchanged_gate')
    original = gate.validate_reviews(
        read(ROOT / 'reports/p2-flow-04/manifest.json'),
        {str(i): read(ROOT / f'reports/p2-flow-04/packets/reviewer-{i}/independent.json') for i in (1, 2)},
        {str(i): read(ROOT / f'reports/p2-flow-04/packets/reviewer-{i}/review.json') for i in (1, 2)},
        read(ROOT / 'reports/p2-flow-04/coordinator/custody.template.json'), {})
    assert original['errors'] and not original['ready_case_ids'] and original['approved'] is False
    # Invoke existing r4 intake against actual unchanged blank submissions.
    scale = module(ROOT / 'reports/p2-scale-01/tools/scale_batch.py', 'flow06_scale_readonly')
    pending_path = SOURCE_DIR / 'review-packet-v2/reviews.pending.jsonl'
    intake = scale.inspect_reviews(read(SOURCE_DIR / 'design.frozen.json'),
                                  [json.loads(s) for s in pending_path.read_text(encoding='utf-8').splitlines() if s.strip()])
    assert not intake['ready'] and intake['gold_count'] == 0
    release = read(ROOT / 'reports/p2-flow-03/release/manifest.json')
    assert release['status'] == 'BLOCKED' and release['approved_projection_count'] == 0
    save(out / 'formal-gate.json', envelope(status='BLOCKED', formal_gold_approved=0,
         eligible_cases=0, model_calls=gate_model.calls, r4_intake=intake,
         original_review_gate=original, release_manifest_sha256=sha(ROOT / 'reports/p2-flow-03/release/manifest.json'),
         gate_code_sha256=sha(ROOT / 'reports/p2-flow-04/check_reviews.py'),
         caveat='CLI gates on review_status only; it does not authenticate signatures or a publication manifest. No production publisher changed.'))


def prepare(out):
    if git('rev-parse', 'HEAD') != COMMIT: raise ValueError('baseline commit changed')
    out.mkdir(parents=True, exist_ok=False)
    save(out / 'protected-inputs.json', envelope(files=protected_files()))
    package = publish(out / 'simulated-release', SOURCE)
    catalog = load_test_package(package, explicit_test_mode=True)
    with zipfile.ZipFile(package.with_suffix('.zip')) as archive:
        for name in archive.namelist():
            if archive.read(name) != (package / name).read_bytes(): raise ValueError('ZIP mismatch')
    save(out / 'publication-verification.json', envelope(status='PASS', case_count=len(catalog.cases),
         manifest_sha256=sha(package / 'manifest.json'), zip_sha256=sha(package.with_suffix('.zip')),
         catalog_sha256=sha(package / 'catalog.pending.json'), schema_loader='app.evals.agent_e2e_schema.load_catalog',
         fixture_unchanged=True, test_entrypoint='run_flow.py --test-only', human_signatures_created=0))
    formal_negative_controls(out)
    save(out / 'preregistration.json', envelope(recorded_at_utc=now(), source_revision=4,
         runtime_commit=COMMIT, python=sys.version, executable=sys.executable, model=MODEL, model_digest=DIGEST,
         repeat=1, endpoint='http://127.0.0.1:11434/v1', temperature=0, parallel_tool_calls=False,
         seed=None, http_timeout_seconds=45, runtime_timeout_seconds=60,
         planned_case_ids=[c.id for c in catalog.cases], planned_count=12,
         catalog_sha256=sha(package / 'catalog.pending.json'), package_manifest_sha256=sha(package / 'manifest.json'),
         helper_hashes={p.name: sha(p) for p in sorted(HERE.glob('*.py'))},
         scoring='Existing deterministic scorer.v5, no automatic semantic certification',
         comparison='Reuse historical paired 28+28; new r4 vs history not_comparable',
         holdout='No new execution; ten historical pilot_exposed cases remain exposed, never blind holdout',
         official_success_rate='not_measured', human_review_wait=False, source_status=git('status', '--porcelain')))
    print('PREPARE PASS: 12 simulated approvals; schema/manifest/SHA/ZIP; formal gates BLOCKED', flush=True)


def run_live(out):
    from app.evals.agent_e2e_runner import _isolated_settings
    from app.evals import agent_e2e_local_model as local
    from app.cli import evaluate_agent_e2e as cli
    from app.services.codeagent_mcp_tools import redact_sensitive_data
    plan = read(out / 'preregistration.json')
    load_test_package(out / 'simulated-release', explicit_test_mode=True)
    for name, digest in plan['helper_hashes'].items():
        if sha(HERE / name) != digest: raise ValueError('helper drift after preregistration: ' + name)
    removed = sanitize_settings_env()
    settings = _isolated_settings()
    assert not settings.codeagent_sandbox_write_enabled and not settings.codeagent_sandbox_execution_enabled
    assert not settings.rag_node_enabled
    live = out / 'live'
    live.mkdir(exist_ok=False)
    save(live / 'model.before.json', envelope(state=model_state()))
    argv = ['--catalog', str(out / 'simulated-release/catalog.pending.json'),
            '--output-dir', str(live / 'cli'), '--model-base-url', plan['endpoint'],
            '--model', MODEL, '--repeat', '1', '--include-pending', '--timeout', '45']
    save(live / 'invocation.json', envelope(started_at_utc=now(), argv=argv,
         callable='app.cli.evaluate_agent_e2e.main(argv)', settings_environment_keys_removed=removed,
         runtime_commit=git('rev-parse', 'HEAD'), python=sys.version, executable=sys.executable,
         persistence='sqlite:///:memory:', redis='offline forbidden-operation sentinel',
         sandbox_write=False, sandbox_execution=False, real_mcp=False, local_model=True,
         official_success_rate='not_measured', preregistration_sha256=sha(out / 'preregistration.json')))
    base_model = local.LocalToolCallingModel
    original_run = cli._run_case
    counters = {'requests': 0, 'responses': 0, 'errors': 0}
    case_records = []
    context = {'case_id': None}
    class RecordedLocalModel(base_model):
        def _transport(self, payload):
            counters['requests'] += 1
            n = counters['requests']
            record = envelope(case_id=context['case_id'], request_number=n, started_at_utc=now(), request=payload)
            try:
                response = super()._transport(payload)
                counters['responses'] += 1
                record['response'] = response
                return response
            except Exception as exc:
                counters['errors'] += 1
                record['error_type'] = type(exc).__name__
                raise
            finally:
                record['finished_at_utc'] = now()
                save(live / 'http' / f'exchange-{n:04d}.json', redact_sensitive_data(record))
    def recorded_run(case, model):
        context['case_id'] = case.id
        print('START r4 ' + case.id, flush=True)
        row = envelope(case_id=case.id, started_at_utc=now(), request_start=counters['requests'])
        started = time.perf_counter()
        try:
            trace = original_run(case, model)
            row.update(terminal_status=trace.terminal_status, stop_reason=trace.stop_reason)
            return trace
        except Exception as exc:
            row['error_type'] = type(exc).__name__
            raise
        finally:
            row.update(finished_at_utc=now(), wall_ms=(time.perf_counter()-started)*1000,
                       model_http_request_count=counters['requests']-row['request_start'])
            case_records.append(row)
            save(live / 'case-execution' / f'{len(case_records):03d}.json', row)
            print('END r4 ' + case.id + ' stop=' + row.get('stop_reason', 'exception') +
                  ' http=' + str(row['model_http_request_count']), flush=True)
    # Test-process instrumentation delegates to the unchanged model and CLI runner.
    # No decision, schema, fixture, settings, grader or gateway behavior is replaced.
    local.LocalToolCallingModel = RecordedLocalModel
    cli._run_case = recorded_run
    try:
        exit_code = cli.main(argv)
    finally:
        local.LocalToolCallingModel = base_model
        cli._run_case = original_run
    evaluation = read(live / 'cli/evaluation.json')
    assert exit_code == 0 and len(case_records) == 12
    assert evaluation['official_scores']['official_runs'] == 0
    save(live / 'execution-index.json', envelope(finished_at_utc=now(), exit_code=exit_code,
         attempted=len(case_records), completed=len(evaluation['completed_runs']), not_run=evaluation['not_run'],
         http=counters, records=case_records, no_scripted_model=True, model=MODEL, model_digest=DIGEST,
         raw_cli_output_semantics='Real runtime records; simulation flags and version supplied by this enclosing index'))
    save(live / 'model.after.json', envelope(state=model_state()))
    print('LIVE COMPLETE: ' + str(counters), flush=True)


def verify(out, *, require_sealed=True):
    if require_sealed:
        required = ['artifacts.json', 'artifacts.sha256', 'verification.json', 'metrics.json',
                    'live/execution-index.json', 'P2-Flow-06-端到端实验报告.md']
        if any(not (out / name).is_file() for name in required):
            raise ValueError('complete sealed evidence is required')
        final = read(out / 'verification.json')
        if final.get('all_passed') is not True or final.get('acceptance') != {k: True for k in 'ABCDEFG'}:
            raise ValueError('sealed evidence has incomplete acceptance')
    load_test_package(out / 'simulated-release', explicit_test_mode=True)
    original = read(out / 'protected-inputs.json')['files']
    changed = [name for name, digest in original.items() if not (ROOT/name).is_file() or sha(ROOT/name) != digest]
    if changed: raise ValueError('protected input drift: ' + repr(changed))
    registry = out / 'artifacts.json'
    if registry.exists():
        for name, entry in read(registry)['files'].items():
            if sha(out / name) != entry['sha256']: raise ValueError('artifact drift: ' + name)
        if (out / 'artifacts.sha256').read_text(encoding='ascii').split()[0] != sha(registry):
            raise ValueError('registry root mismatch')
    print(json.dumps({'verification': 'PASS' if require_sealed else 'PROTECTED_INPUTS_PASS_ONLY',
                      'sealed_evidence_required': require_sealed, 'protected_files': len(original),
                      'formal_gold_approved': 0, **FLAGS}), flush=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('command', choices=['prepare', 'run', 'finalize', 'verify', 'all'])
    p.add_argument('--test-only', action='store_true', required=True)
    p.add_argument('--out', type=Path, required=True)
    a = p.parse_args()
    out = a.out.resolve()
    if not out.is_relative_to(HERE) or out == HERE: p.error('--out must be a fresh child of reports/p2-flow-06')
    if a.command in ('prepare', 'all'): prepare(out)
    if a.command in ('run', 'all'): run_live(out)
    if a.command in ('finalize', 'all'):
        from finalize_flow import finalize
        finalize(out)
    if a.command in ('verify', 'all'): verify(out)


if __name__ == '__main__': main()
