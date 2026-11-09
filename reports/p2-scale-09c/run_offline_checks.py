"""Bounded offline test runner. Baseline overrides only this task's edited modules."""
import argparse
import importlib.abc
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
OUT = Path(__file__).resolve().parent
MODULES = {
    'app.core.config': 'config.py',
    'app.services.codeagent_agent_runtime': 'codeagent_agent_runtime.py',
    'app.evals.agent_e2e_grader': 'agent_e2e_grader.py',
}


class BaselineLoader(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def find_spec(self, fullname, path=None, target=None):
        if fullname in MODULES:
            return importlib.util.spec_from_loader(fullname, self)

    def create_module(self, spec):
        return None

    def exec_module(self, module):
        path = ROOT.joinpath(*module.__name__.split('.')).with_suffix('.py')
        module.__file__ = str(path)
        source = (OUT/(MODULES[module.__name__]+'.before.txt')).read_text('utf-8-sig')
        exec(compile(source, str(path), 'exec'), module.__dict__)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--baseline', action='store_true')
    parser.add_argument('--child', action='store_true')
    args = parser.parse_args()
    os.environ.update(CODEAGENT_GOLDEN_OFFLINE='1', PYTHONIOENCODING='utf-8')
    os.chdir(ROOT)
    sys.path.insert(0, str(ROOT))
    if args.child:
        if args.baseline:
            sys.meta_path.insert(0, BaselineLoader())
        import pytest
        tests = ['-vv', '-ra', '--disable-socket', '-o', 'faulthandler_timeout=30']
        if args.baseline:
            tests.append('--ignore=tests/test_codeagent_safe_fallback.py')
        return pytest.main(tests)
    label = 'baseline-suite' if args.baseline else 'final-suite'
    command = [sys.executable, str(Path(__file__).resolve()), '--child']
    if args.baseline:
        command.append('--baseline')
    start = time.monotonic()
    with (OUT/(label+'.log')).open('w', encoding='utf-8') as log:
        process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT)
        try:
            code = process.wait(timeout=240)
            outcome = 'completed'
        except subprocess.TimeoutExpired:
            subprocess.run(['taskkill','/PID',str(process.pid),'/T','/F'],
                           stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            process.wait()
            code, outcome = None, 'timeout_incomplete'
    (OUT/(label+'-status.json')).write_text(json.dumps({
        'outcome':outcome,'returncode':code,'elapsed_seconds':time.monotonic()-start,
        'command':command,'offline':True,'timeout_seconds':240,
    },indent=2),encoding='utf-8')
    print(label, outcome, code)
    return 0


if __name__ == '__main__':
    sys.exit(main())
