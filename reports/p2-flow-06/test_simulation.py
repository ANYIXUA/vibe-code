import copy
import importlib.util
import json
import shutil
import sys
from pathlib import Path

import pytest


@pytest.fixture
def sim():
    path = Path(__file__).with_name('simulate.py')
    sys.path.insert(0, str(path.parent))
    spec = importlib.util.spec_from_file_location('flow06_simulation', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def package(sim, tmp_path):
    return sim.publish(tmp_path / 'simulation', sim.SOURCE)


def test_publish_is_pending_and_explicitly_test_only(sim, package):
    manifest = sim.read(package / 'manifest.json')
    assert all(manifest[k] is True for k in sim.FLAGS)
    assert manifest['status'] == 'SIMULATED_RELEASED'
    assert (package / 'catalog.pending.json').read_bytes() == sim.SOURCE.read_bytes()
    rows = sim.read(package / 'simulated-reviews.json')['records']
    assert len(rows) == 12
    assert all(all(r[k] is True for k in sim.FLAGS) and r['signature'] is None
               and r['test_identity'] == sim.IDENTITY for r in rows)
    assert len(sim.load_test_package(package, explicit_test_mode=True).cases) == 12


def test_loader_requires_explicit_test_mode(sim, package):
    with pytest.raises(ValueError):
        sim.load_test_package(package, explicit_test_mode=False)


def test_payload_and_manifest_tampering_rejected(sim, package):
    p = package / 'catalog.pending.json'
    p.write_bytes(p.read_bytes() + b'\n')
    with pytest.raises(ValueError):
        sim.load_test_package(package, explicit_test_mode=True)


def test_review_guard_rejects_missing_flag_human_signature_and_duplicates(sim, package):
    rows = sim.read(package / 'simulated-reviews.json')['records']
    catalog = sim.read(sim.SOURCE)
    for edit in ('flag', 'signature', 'identity', 'duplicate', 'empty'):
        changed = copy.deepcopy(rows)
        if edit == 'flag': changed[0]['test_only'] = False
        if edit == 'signature': changed[0]['signature'] = 'some human signature'
        if edit == 'identity': changed[0]['test_identity'] = 'human-reviewer'
        if edit == 'duplicate': changed[1] = copy.deepcopy(changed[0])
        if edit == 'empty': changed = []
        with pytest.raises(ValueError): sim.validate_reviews(changed, catalog)


def test_no_overwrite_or_package_escape(sim, package):
    with pytest.raises(FileExistsError): sim.publish(package, sim.SOURCE)
    with pytest.raises(ValueError): sim.safe_member(package, '../outside.json')
    with pytest.raises(ValueError): sim.safe_member(package, str(sim.SOURCE.resolve()))


def test_fake_human_or_absent_signature_rejected(sim, package):
    rows = sim.read(package / 'simulated-reviews.json')['records']
    catalog = sim.read(sim.SOURCE)
    for key, value in [('human_reviewer', 'FAKE-HUMAN-IDENTITY'), ('signature', 'DELETE'),
                       ('human_reviewer', 'DELETE')]:
        changed = copy.deepcopy(rows)
        if value == 'DELETE': del changed[0][key]
        else: changed[0][key] = value
        with pytest.raises(ValueError): sim.validate_reviews(changed, catalog)


def test_full_verification_rejects_unsealed_preparation(sim, package):
    import run_flow
    out = package.parent
    shutil.copytree(package, out / 'simulated-release')
    sim.save(out / 'protected-inputs.json', sim.envelope(files={}))
    with pytest.raises(ValueError, match='sealed'):
        run_flow.verify(out)


def test_snapshot_includes_ignored_formal_evidence(sim):
    import run_flow
    paths = run_flow.protected_files()
    assert 'docs/evals/reviews/p2_gold_04_batch01.sha256' in paths
    assert 'docs/evals/reviews/p2_gold_04_batch01_evidence.md' in paths
