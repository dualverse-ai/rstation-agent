import fcntl
import getpass
import json
import os
from pathlib import Path
import pwd
import shutil
import stat
import subprocess
import sys

import pytest

import provider_editor
import providers


MAIN = Path(__file__).resolve().parents[1] / 'main.py'
SECRET = 'sample-do-not-print'
INITIAL = (
    '# Gemini options\r\n'
    'GEMINI_PROVIDERS=a,b\r\n'
    f'GEMINI_a_API_KEY="{SECRET}"\r\n'
    'GEMINI_a_BASE_URL=https://a.example/\r\n'
    'GEMINI_a_HTTPS_PROXY=http://user:proxy-secret@local.example\r\n'
    'GEMINI_b_API_KEY=old-key\r\n'
    'GEMINI_b_BASE_URL=https://b.example\r\n'
)
UNRELATED = (
    '\r\n# Claude options\r\n'
    'CLAUDE_PROVIDERS=other\r\n'
    'CLAUDE_other_BASE_URL=https://other.example\r\n'
    'CLAUDE_other_API_KEY=unrelated-secret\r\n'
    'UNRELATED   = "retain byte for byte"\r\n'
    '# Last line with no newline'
)


def command(data, action, account=None):
    args = [sys.executable, str(MAIN), 'providers', action, '--data-dir', str(data)]
    if account is not None:
        args.extend(['--account', account])
    return args


def cli(data, action, payload=None, account=None):
    return subprocess.run(command(data, action, account), text=True, capture_output=True,
                          input=None if payload is None else json.dumps(payload), timeout=15)


def test_one_save_rename_remove_add_reorder_and_redact(tmp_path):
    path = tmp_path / providers.FILE
    path.write_bytes((INITIAL + UNRELATED).encode())
    result = cli(tmp_path, 'edit', {'family': 'gemini', 'set': [
        {'name': 'a', 'new_name': 'renamed', 'base_url': 'https://new-a.example/'},
        {'name': 'new', 'api_key': 'second-private-key', 'base_url': 'https://new.example'},
    ], 'remove': ['b'], 'order': ['new', 'renamed']})
    assert result.returncode == 0, result.stderr
    assert result.stderr == ''
    assert all(secret not in result.stdout for secret in
               [SECRET, 'old-key', 'second-private-key', 'proxy-secret', 'unrelated-secret'])
    config = json.loads(result.stdout)
    assert config['account'] is None and config['file'] == str(path)
    assert config['families'][0] == {'family': 'gemini', 'providers': [
        {'name': 'new', 'base_url': 'https://new.example', 'key_preview': 'second**', 'enabled': True},
        {'name': 'renamed', 'base_url': 'https://new-a.example/', 'key_preview': 'sample**', 'enabled': True},
    ]}
    assert json.loads(cli(tmp_path, 'list').stdout) == config
    contents = path.read_bytes()
    assert UNRELATED.encode() in contents
    assert b'# Gemini options\r\n' in contents
    assert b'GEMINI_a_' not in contents and b'GEMINI_b_' not in contents
    renamed = providers.load(path)['gemini'][1]
    assert renamed.api_key == SECRET and 'proxy-secret' in renamed.https_proxy
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.parametrize('changes', [
    {'set': [{'name': 'a', 'new_name': 'b'}]},
    {'set': [{'name': 'a', 'api_key': 'never-print\n'}]},
    {'set': [{'name': 'a', 'api_key': '\ud800'}]},
    {'set': [{'name': 'a', 'base_url': 'https://name:never-print@new.example'}]},
    {'set': [{'name': 'a', 'base_url': 'https://new.example'}, {'name': 'new'}]},
    {'set': [{'name': 'a', 'base_url': 'https://new.example'}], 'order': ['a']},
    {'order': ['a', 'a']},
    {'set': [{'name': 'a', 'enabled': 'false'}]},
    {'set': [{'name': 'a', 'enabled': False}], 'order': ['a', 'b']},
])
def test_invalid_save_does_not_replace_file(tmp_path, changes):
    path = tmp_path / providers.FILE
    path.write_bytes(INITIAL.encode())
    inode = path.stat().st_ino
    result = cli(tmp_path, 'edit', {'family': 'gemini', **changes})
    assert result.returncode != 0 and result.stdout == ''
    assert 'never-print' not in result.stderr and 'Traceback' not in result.stderr
    assert path.read_bytes() == INITIAL.encode() and path.stat().st_ino == inode
    assert not list(tmp_path.glob('.providers-*'))


def test_account_files_do_not_inherit_shared_keys(tmp_path):
    shared = tmp_path / providers.FILE
    shared.write_bytes(INITIAL.encode())
    account = getpass.getuser()
    target = tmp_path / f'providers.{account}.env'
    empty = json.loads(cli(tmp_path, 'list', account=account).stdout)
    assert empty['file'] == str(target) and empty['account'] == account
    assert all(not group['providers'] for group in empty['families'])
    failed = cli(tmp_path, 'edit', {'family': 'gemini', 'set': [
        {'name': 'a', 'base_url': 'https://own.example'}]}, account)
    assert failed.returncode != 0 and not target.exists()
    assert cli(tmp_path, 'edit', {'family': 'gemini', 'set': [
        {'name': 'a', 'base_url': 'https://own.example', 'api_key': 'own-key-private'}]}, account).returncode == 0
    implicit = cli(tmp_path, 'list')
    assert json.loads(implicit.stdout)['account'] == account
    assert 'own-ke**' in implicit.stdout and 'sample**' not in implicit.stdout
    assert shared.read_bytes() == INITIAL.encode()
    assert cli(tmp_path, 'list', account='../outside').returncode != 0


def test_list_redacts_legacy_url_and_rejects_account_symlink(tmp_path):
    shared = tmp_path / providers.FILE
    shared.write_text('GEMINI_PROVIDERS=a\nGEMINI_a_API_KEY=fake-key\n'
                      'GEMINI_a_BASE_URL=https://user:pass@a.example/v1?key=secret#private\n')
    result = cli(tmp_path, 'list')
    assert result.returncode == 0
    assert json.loads(result.stdout)['families'][0]['providers'][0]['base_url'] == 'https://a.example/v1'
    target = tmp_path / 'providers.other.env'
    target.symlink_to(shared)
    result = cli(tmp_path, 'list', account='other')
    assert result.returncode != 0 and result.stdout == ''
    original = shared.read_bytes()
    result = cli(tmp_path, 'edit', {'family': 'gemini', 'order': ['a']}, account='other')
    assert result.returncode != 0 and result.stdout == ''
    assert target.is_symlink() and shared.read_bytes() == original


@pytest.mark.parametrize('enabled', [True, False])
@pytest.mark.parametrize('length, visible', [(1, 0), (5, 4), (6, 5), (7, 6), (19, 6)])
def test_key_preview_hides_at_least_one_character(tmp_path, enabled, length, visible):
    key = 'abcdefghijklmnopqrs'[:length]
    result = cli(tmp_path, 'edit', {'family': 'gemini', 'set': [
        {'name': 'a', 'api_key': key, 'base_url': 'https://a.example', 'enabled': enabled}]})
    assert result.returncode == 0, result.stderr
    preview = key[:visible] + '**'
    for response in (result, cli(tmp_path, 'list')):
        row = json.loads(response.stdout)['families'][0]['providers'][0]
        assert row['enabled'] is enabled
        assert row['key_preview'] == preview and key not in row['key_preview']


def test_standalone_cli_uses_only_packaged_sources(tmp_path, monkeypatch):
    for filename in ('provider_editor.py', 'providers.py', 'common.py'):
        shutil.copyfile(MAIN.parent / 'src' / filename, tmp_path / filename)
    monkeypatch.delenv('PYTHONPATH', raising=False)
    monkeypatch.delenv('RSTATION_AGENT_DATA', raising=False)
    args = [sys.executable, str(tmp_path / 'provider_editor.py')]
    payload = {'family': 'gemini', 'set': [
        {'name': 'a', 'base_url': 'https://a.example', 'api_key': 'fixture-only-key'}]}
    saved = subprocess.run([*args, 'edit'], input=json.dumps(payload), capture_output=True,
                           text=True, cwd=tmp_path, timeout=15)
    assert saved.returncode == 0, saved.stderr
    config = json.loads(saved.stdout)
    assert config['file'] == str(tmp_path / 'agent_data' / providers.FILE)
    data = tmp_path / 'agent_data'
    monkeypatch.setenv('RSTATION_AGENT_DATA', str(data))
    listed = subprocess.run([*args, 'list'], capture_output=True, text=True, timeout=15)
    assert listed.returncode == 0, listed.stderr
    assert json.loads(listed.stdout) == config


def test_remove_and_rename_skip_stale_overrides(tmp_path):
    path = tmp_path / providers.FILE
    path.write_bytes(INITIAL.encode() + b'GEMINI_extra_API_KEY=fake-key\n'
                     b'GEMINI_extra_BASE_URL=https://extra.example\n')
    run = tmp_path / 'roster'
    worker = run / 'worker'
    worker.mkdir(parents=True)
    (run / providers.FILE).write_text('GEMINI_PROVIDERS=extra,b\n')
    (worker / providers.FILE).write_text('GEMINI_PROVIDERS=a,extra\n')
    provider_editor.edit(tmp_path, None, {'family': 'gemini', 'remove': ['extra']})
    assert [route.name for route in providers.for_worker(run, worker.name, 'gemini')] == ['a']
    provider_editor.edit(tmp_path, None, {'family': 'gemini', 'set': [{'name': 'a', 'new_name': 'renamed'}]})
    assert [route.name for route in providers.for_worker(run, worker.name, 'gemini')] == ['b']
    provider_editor.edit(tmp_path, None, {'family': 'gemini', 'remove': ['b']})
    assert [route.name for route in providers.for_worker(run, worker.name, 'gemini')] == ['renamed']
    assert 'GEMINI_extra_' not in path.read_text()


def worker_names(run, family='gemini'):
    return [[route.name for route in providers.for_worker(run, name, family)]
            for name in ('first', 'second')]


def test_global_order_replaces_multiple_overrides_for_one_account_and_family(tmp_path, monkeypatch):
    run = tmp_path / 'roster'
    (run / 'first').mkdir(parents=True)
    (run / 'second').mkdir()
    overrides = {
        run / providers.FILE: 'GEMINI_PROVIDERS=a\nCLAUDE_PROVIDERS=other\n',
        run / 'first' / providers.FILE: 'GEMINI_PROVIDERS=b\n',
    }
    for path, value in overrides.items():
        path.write_text(value)
    (tmp_path / providers.FILE).write_text(INITIAL + UNRELATED)
    target = tmp_path / 'providers.pool.env'
    target.write_text(INITIAL + UNRELATED)
    monkeypatch.setattr(pwd, 'getpwuid', lambda uid: type('Account', (), {'pw_name': 'pool'})())

    assert worker_names(run) == [['b'], ['a']]
    assert cli(tmp_path, 'edit', {'family': 'gemini', 'order': ['b', 'a']}, 'pool').returncode == 0
    assert worker_names(run) == [['b', 'a'], ['b', 'a']]
    assert cli(tmp_path, 'edit', {'family': 'gemini', 'set': [
        {'name': 'b', 'new_name': 'new_b'}], 'remove': ['a']}, 'pool').returncode == 0
    assert worker_names(run) == [['new_b'], ['new_b']]
    assert worker_names(run, 'claude') == [['other'], ['other']]
    assert all(path.read_text() == value for path, value in overrides.items())
    target.unlink()
    assert worker_names(run) == [['b'], ['a']]


def test_disabled_definitions_survive_family_save_and_can_be_reenabled(tmp_path):
    path = tmp_path / providers.FILE
    path.write_text('GEMINI_PROVIDERS=a,b,c\n' + ''.join(
        f'GEMINI_{name}_API_KEY=fixture-{name}-private\nGEMINI_{name}_BASE_URL=https://{name}.example\n'
        for name in 'abcde'))
    run = tmp_path / 'roster'
    (run / 'first').mkdir(parents=True)
    (run / 'second').mkdir()
    (run / providers.FILE).write_text('GEMINI_PROVIDERS=b,c\n')
    (run / 'first' / providers.FILE).write_text('GEMINI_PROVIDERS=b,a\n')

    before = json.loads(cli(tmp_path, 'list').stdout)['families'][0]['providers']
    assert [(row['name'], row['enabled']) for row in before] == [
        ('a', True), ('b', True), ('c', True), ('d', False), ('e', False)]
    result = cli(tmp_path, 'edit', {'family': 'gemini', 'set': [
        {'name': 'b', 'enabled': False}]})
    assert result.returncode == 0, result.stderr
    assert worker_names(run) == [['a'], ['c']]

    # Restore the original three enabled routes, then submit a full-family save
    # with two disabled definitions, including a disabled rename.
    assert cli(tmp_path, 'edit', {'family': 'gemini', 'set': [
        {'name': 'b', 'enabled': True}]}).returncode == 0
    result = cli(tmp_path, 'edit', {'family': 'gemini', 'set': [
        {'name': 'a', 'base_url': 'https://updated.example'}, {'name': 'b'}, {'name': 'c'},
        {'name': 'd', 'new_name': 'renamed'}, {'name': 'e'}], 'order': ['c', 'b', 'a']})
    assert result.returncode == 0, result.stderr
    rows = json.loads(result.stdout)['families'][0]['providers']
    assert [(row['name'], row['enabled']) for row in rows] == [
        ('c', True), ('b', True), ('a', True), ('e', False), ('renamed', False)]
    assert rows[-2] == before[-1]
    assert rows[-1] == {**before[-2], 'name': 'renamed'}
    assert worker_names(run) == [['c', 'b', 'a'], ['c', 'b', 'a']]

    result = cli(tmp_path, 'edit', {'family': 'gemini', 'set': [
        {'name': 'renamed', 'enabled': True}], 'remove': ['e']})
    assert result.returncode == 0, result.stderr
    assert worker_names(run) == [['c', 'b', 'a', 'renamed'], ['c', 'b', 'a', 'renamed']]
    settings = providers._read(path)
    assert settings['GEMINI_renamed_API_KEY'] == 'fixture-d-private'
    assert not any(key.startswith(('GEMINI_d_', 'GEMINI_e_')) for key in settings)


def test_explicit_empty_order_takes_precedence_over_legacy_override(tmp_path):
    (tmp_path / providers.FILE).write_text(INITIAL)
    run = tmp_path / 'roster'
    run.mkdir()
    (run / providers.FILE).write_text('GEMINI_PROVIDERS=b\n')
    provider_editor.edit(tmp_path, None, {'family': 'gemini', 'set': [
        {'name': 'a', 'enabled': False}, {'name': 'b', 'enabled': False}], 'order': []})
    assert worker_names(run) == [[], []]


@pytest.mark.skipif(os.geteuid() != 0, reason='requires operator privileges for real foreign ownership')
def test_privileged_operator_preserves_real_foreign_ownership(tmp_path):
    account = pwd.getpwnam('nobody')
    tmp_path.chmod(0o750)
    source = tmp_path / providers.FILE
    source.write_text(INITIAL)
    source.chmod(0o600)
    target = tmp_path / f'providers.{account.pw_name}.env'
    target.write_text(INITIAL)
    os.chown(target, account.pw_uid, account.pw_gid)
    target.chmod(0o600)
    inode = target.stat().st_ino
    result = cli(tmp_path, 'edit', {'family': 'gemini', 'order': ['b', 'a']}, account.pw_name)
    assert result.returncode == 0, result.stderr
    details = target.lstat()
    assert stat.S_ISREG(details.st_mode) and details.st_ino != inode
    assert stat.S_IMODE(details.st_mode) == 0o600
    assert (details.st_uid, details.st_gid) == (account.pw_uid, account.pw_gid)
    assert source.read_bytes() == INITIAL.encode() and SECRET not in result.stdout


def test_writer_applies_previous_owner_before_atomic_replace(tmp_path, monkeypatch):
    target = tmp_path / 'providers.foreign.env'
    target.write_text(INITIAL)
    calls = []
    owner = 12345, 23456
    real_read = provider_editor._read

    def read_foreign(path):
        text, details = real_read(path)
        return text, type('Owner', (), dict(st_uid=owner[0], st_gid=owner[1]))()

    def fchown(fd, uid, gid):
        assert stat.S_IMODE(os.fstat(fd).st_mode) == 0o600
        assert target.read_bytes() == INITIAL.encode()
        calls.append((uid, gid))

    monkeypatch.setattr(provider_editor, '_read', read_foreign)
    monkeypatch.setattr(os, 'fchown', fchown)
    provider_editor.edit(tmp_path, 'foreign', {'family': 'gemini', 'order': ['b', 'a']})
    assert calls == [owner]
    assert [route.name for route in providers.load(target)['gemini']] == ['b', 'a']


def test_reorder_resets_recent_fallback(tmp_path):
    path = tmp_path / providers.FILE
    path.write_bytes(INITIAL.encode())
    pool = providers.load(path)['gemini']
    state = {}
    providers.failed(pool, state, 'b', 1000)
    assert providers.ordered(pool, state, 1010)[0].name == 'a'
    provider_editor.edit(tmp_path, None, {'family': 'gemini', 'order': ['b', 'a']})
    assert providers.ordered(providers.load(path)['gemini'], state, 1011)[0].name == 'b'
    assert state == {'route_order': ['b', 'a']}


@pytest.mark.parametrize('reorder', [False, True])
def test_independent_writers_keep_all_edits(tmp_path, reorder):
    path = tmp_path / providers.FILE
    path.write_bytes(INITIAL.encode())
    workers = []
    directory = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        # Queue all processes behind the same lock, then let them edit concurrently.
        fcntl.flock(directory, fcntl.LOCK_EX)
        try:
            payloads = [{'family': 'gemini', 'set': [{'name': f'route_{index}', 'enabled': not reorder,
                         'api_key': f'fixture-key-{index}', 'base_url': 'https://new.example'}]}
                        for index in range(8)]
            if reorder:
                payloads.append({'family': 'gemini', 'order': ['b', 'a']})
            for payload in payloads:
                process = subprocess.Popen(command(tmp_path, 'edit'), stdin=subprocess.PIPE,
                                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                workers.append(process)
                process.stdin.write(json.dumps(payload))
                process.stdin.close()
                process.stdin = None
        finally:
            os.close(directory)
        for process in workers:
            _, stderr = process.communicate(timeout=15)
            assert process.returncode == 0, stderr
    finally:
        for process in workers:
            if process.poll() is None:
                process.kill()
                process.communicate()
    names = [route.name for route in providers.load(path)['gemini']]
    if reorder:
        assert names == ['b', 'a']
        run = tmp_path / 'roster'
        run.mkdir()
        (run / providers.FILE).write_text('GEMINI_PROVIDERS=a,route_0\n')
        assert worker_names(run) == [['b', 'a'], ['b', 'a']]
        rows = json.loads(cli(tmp_path, 'list').stdout)['families'][0]['providers']
        names = [row['name'] for row in rows if not row['enabled']]
    else:
        assert names[:2] == ['a', 'b']
        names = names[2:]
    assert set(names) == {f'route_{index}' for index in range(8)}
