import hashlib
import os
import subprocess
import time

import pytest

from app.services.codeagent_local_tools import LocalToolGateway
from app.services.codeagent_tool_gateway import ToolCallContext, ToolCallRequest


def call(gateway, name, **arguments):
    context = ToolCallContext('task', 'session', 'local', (), 'user', 'user', 'codeagent')
    return gateway.execute(ToolCallRequest('call', context, name, arguments))


def test_reads_are_scoped_and_versioned(tmp_path):
    (tmp_path / 'src').mkdir()
    source = b'first\r\nneedle\r\nthird\r\n'
    (tmp_path / 'src' / 'normal.txt').write_bytes(source)
    (tmp_path / '.env').write_text('needle secret')
    (tmp_path / '.git').mkdir()
    (tmp_path / '.git' / 'config').write_text('needle metadata')
    (tmp_path / 'binary.txt').write_bytes(b'needle\x00')
    gateway = LocalToolGateway(tmp_path)
    listing = call(gateway, 'list_repository_files', limit=1).result
    assert [entry['path'] for entry in listing['entries']] == ['src']
    page = call(gateway, 'list_repository_files', cursor=listing['next_cursor']).result
    assert [entry['path'] for entry in page['entries']] == ['binary.txt']
    result = call(gateway, 'view_source_code', file_path='src/normal.txt', line_start=2, line_end=2).result
    assert result['lines'] == [{'line_number': 2, 'text': 'needle'}]
    assert result['next_line_start'] == 3
    assert result['content_sha256'] == hashlib.sha256(source).hexdigest()
    found = call(gateway, 'grep_search_pattern', pattern='needle').result['matches']
    assert [(item['file_path'], item['line_number']) for item in found] == [('src/normal.txt', 2)]
    assert found[0]['content_sha256'] == result['content_sha256']
    for name in ['../outside', '.env', '.git/config', 'binary.txt']:
        assert call(gateway, 'view_source_code', file_path=name).status == 'failed'


def test_link_is_hidden_from_local_tools(tmp_path):
    (tmp_path / 'target.txt').write_text('needle')
    try:
        (tmp_path / 'link.txt').symlink_to(tmp_path / 'target.txt')
    except OSError:
        pytest.skip('creating a symlink requires a Windows privilege')
    gateway = LocalToolGateway(tmp_path)
    assert call(gateway, 'view_source_code', file_path='link.txt').status == 'failed'
    entries = call(gateway, 'list_repository_files').result['entries']
    assert [entry['path'] for entry in entries] == ['target.txt']


def test_readonly_deadline_and_cancelled_fail_before_any_effect(tmp_path):
    class UnusedRunner:
        def run(self, argv, *, change_sequence):
            pytest.fail('a read-only invocation cannot call the check runner')

    gateway = LocalToolGateway(tmp_path, read_only=True, checks=UnusedRunner())
    assert call(gateway, 'run_test', argv=['pytest']).status == 'permission_denied'
    assert call(gateway, 'apply_patch', operation='create', file_path='x', content='x').status == 'permission_denied'
    assert not list(tmp_path.iterdir())
    for options in ({'deadline': time.monotonic() - 1}, {'cancelled': lambda: True}):
        stopped = LocalToolGateway(tmp_path, **options)
        assert call(stopped, 'list_repository_files').status != 'succeeded'


def test_patches_preserve_worktree_edits_git_index_and_crlf(tmp_path):
    def git(*args):
        return subprocess.check_output(['git', '-C', str(tmp_path), *args])

    git('init', '-q')
    source = tmp_path / 'source.txt'
    source.write_bytes(b'staged\r\nchange me\r\n')
    git('add', 'source.txt')
    before_index = (tmp_path / '.git' / 'index').read_bytes()
    source.write_bytes(b'preexisting local edit\r\nchange me\r\n')
    (tmp_path / 'preexisting.txt').write_bytes(b'untracked\n')
    gateway = LocalToolGateway(tmp_path)
    version = hashlib.sha256(source.read_bytes()).hexdigest()
    replace = dict(operation='replace', file_path='source.txt', old_text='change me', new_text='updated\nline')
    assert call(gateway, 'apply_patch', **replace, expected_hash=version).status == 'failed'
    assert call(gateway, 'view_source_code', file_path='source.txt').status == 'succeeded'
    patched = call(gateway, 'apply_patch', **replace, expected_hash=version)
    assert patched.status == 'succeeded'
    assert source.read_bytes() == b'preexisting local edit\r\nupdated\r\nline\r\n'
    assert (tmp_path / '.git' / 'index').read_bytes() == before_index
    assert call(gateway, 'apply_patch', **replace, expected_hash=version).status == 'failed'
    assert call(gateway, 'apply_patch', operation='create', file_path='preexisting.txt', content='no').status == 'failed'
    assert call(gateway, 'apply_patch', operation='create', file_path='missing/no.txt', content='no').status == 'failed'
    assert call(gateway, 'apply_patch', operation='create', file_path='new.txt', content='new\n').status == 'succeeded'
    assert gateway.change_sequence == 2
    assert [entry['file_path'] for entry in gateway.changes] == ['source.txt', 'new.txt']
    diff = call(gateway, 'git_diff').result['diff']
    assert '-change me' in diff and '+updated' in diff and '+new' in diff
    assert 'preexisting' not in diff and 'staged' not in diff


def test_replace_rejects_overlaps_empty_stale_and_unseen_text(tmp_path):
    source = tmp_path / 'source.txt'
    source.write_text('aaa\nsecond\n')
    gateway = LocalToolGateway(tmp_path)
    read = call(gateway, 'view_source_code', file_path='source.txt', line_end=1).result
    spec = dict(operation='replace', file_path='source.txt', expected_hash=read['content_sha256'], new_text='ok')
    for old in ['', 'aa', 'second']:
        assert call(gateway, 'apply_patch', old_text=old, **spec).status == 'failed'
    source.write_text('aaa\nsecond\nchanged externally\n')
    assert call(gateway, 'apply_patch', old_text='aaa', **spec).status == 'failed'
    assert gateway.changes == []


def test_interrupt_during_atomic_publication_records_written_file(tmp_path, monkeypatch):
    source = tmp_path / 'source.txt'
    source.write_text('before\n')
    gateway = LocalToolGateway(tmp_path)
    version = call(gateway, 'view_source_code', file_path=source.name).result['content_sha256']
    original_replace = os.replace

    def interrupted_replace(staged, target):
        original_replace(staged, target)
        raise KeyboardInterrupt

    monkeypatch.setattr(os, 'replace', interrupted_replace)
    with pytest.raises(KeyboardInterrupt):
        call(gateway, 'apply_patch', operation='replace', file_path=source.name,
             expected_hash=version, old_text='before', new_text='after')
    assert source.read_text() == 'after\n'
    assert gateway.change_sequence == 1
    assert gateway.changes[0]['file_path'] == source.name


def test_create_does_not_overwrite_a_file_created_during_publication(tmp_path, monkeypatch):
    gateway = LocalToolGateway(tmp_path)
    publish = 'rename' if os.name == 'nt' else 'link'
    original_publish = getattr(os, publish)

    def publish_with_conflict(staged, target):
        target.write_text('external')
        original_publish(staged, target)

    monkeypatch.setattr(os, publish, publish_with_conflict)
    result = call(gateway, 'apply_patch', operation='create', file_path='example.txt', content='agent')
    assert result.error_code == 'local_edit_conflict'
    assert (tmp_path / 'example.txt').read_text() == 'external'
    assert gateway.changes == []
    assert list(tmp_path.iterdir()) == [tmp_path / 'example.txt']


def test_check_evidence_is_bound_to_actual_argv_and_change_sequence(tmp_path):
    class Runner:
        def run(self, argv, *, change_sequence):
            assert argv == ['pytest', '-q']
            assert change_sequence == 1
            return {'status': 'passed', 'argv': argv, 'exit_code': 0, 'change_sequence': change_sequence}

    gateway = LocalToolGateway(tmp_path, checks=Runner())
    call(gateway, 'apply_patch', operation='create', file_path='example.txt', content='agent')
    result = call(gateway, 'run_test', argv=['pytest', '-q'])
    assert result.status == 'succeeded'
    assert result.result['check_status'] == 'passed'
    assert gateway.test_records == [
        {'status': 'passed', 'argv': ['pytest', '-q'], 'exit_code': 0, 'change_sequence': 1}
    ]
