"""Synthetic controller transitions using local fixture processes."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import shlex
import signal
import subprocess
import sys
import time
from contextlib import contextmanager

import pytest

HERE = Path(__file__).resolve().parent
TARGET = HERE.parent
BASELINE_ROLES = ('gemini_legacy', 'gemini_current', 'claude_legacy', 'gemini_alternate')
sys.path[:0] = [str(TARGET / 'src'), str(TARGET)]

import controller_upgrade
from common import alive, pid_token, read, save
from controller_guard import code_revision
from recovery import routes
from test_recovery_ladder import NAME, OLD, slot
from test_controller_guard import cleanup

TARGET_REVISION = code_revision()

CLAUDE_CLI = """
import json
from pathlib import Path
import sys

args = sys.argv[1:]
sid = args[args.index('--resume') + 1]
Path('resume.json').write_text(json.dumps({'args': args}))
for event in [
    {'type': 'system', 'subtype': 'init', 'session_id': sid},
    {'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': 'tool1', 'name': 'Bash'}]}},
    {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 'tool1'}]}},
    {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'Hello'}]}},
    {'type': 'result', 'session_id': sid, 'is_error': False, 'result': 'Hello'},
]:
    print(json.dumps(event), flush=True)
"""

def copy_release(tree, copy):
    shutil.copytree(tree, copy, ignore=shutil.ignore_patterns(
        '__pycache__', '.git', '.venv', '.env', '.env.*', '.internal',
        '.personal-cli', '.codex', '.claude', '.gemini', '.home', 'agent_data',
        'providers.env', 'providers.*.env', 'site.local.json'))


def revision(tree):
    return subprocess.check_output(
        [sys.executable, '-B', '-c', 'from controller_guard import code_revision; print(code_revision())'],
        cwd=tree, env={'PATH': os.defpath, 'PYTHONPATH': str(tree / 'src')}, text=True).strip()


@pytest.fixture(scope='session')
def releases(tmp_path_factory):
    private = os.environ.get('RSTATION_PARTC_BASELINES')
    base = os.environ.get('RSTATION_PARTC_OVERLAY_BASE')
    if not private or not base:
        pytest.skip('Set RSTATION_PARTC_BASELINES and RSTATION_PARTC_OVERLAY_BASE for private qualification')
    manifest = TARGET / '.internal/partc-revisions.json'
    if not manifest.is_file():
        pytest.skip('Private qualification requires .internal/partc-revisions.json')
    baselines = json.loads(manifest.read_text())
    root = tmp_path_factory.mktemp('releases')
    sources = {}
    for name in BASELINE_ROLES:
        folder = baselines[name]['directory']
        expected = baselines[name]['revision']
        assert re.fullmatch(r'[\w-]+', folder) and re.fullmatch(r'[0-9a-f]{16}', expected)
        copy = root / name
        copy_release(Path(base), copy)
        for source in (Path(private) / folder).glob('*.py'):
            shutil.copyfile(source, copy / source.name)
        computed = revision(copy)
        assert computed == expected
        sources[name] = copy
    return sources


def until(check, timeout=14):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.25)
    raise AssertionError('Synthetic process did not reach the expected checkpoint')


def make_bundle(tmp_path):
    shared = tmp_path / 'account-shared'
    bundle = tmp_path / 'protected-bundle'
    copy_release(TARGET, shared)
    python = shared / '.venv/bin/python'
    python.parent.mkdir(parents=True)
    python.write_text('#!/bin/sh\nexec ' + shlex.quote(sys.executable) + ' "$@"\n')
    python.chmod(0o755)
    (python.parent.parent / 'pyvenv.cfg').write_text('home = /usr/bin\n')
    copy_release(shared, bundle)
    shutil.copytree(shared / '.venv', bundle / '.venv')
    manifest = bundle / 'release.sha256'
    names = ('main.py', 'src/launcher.py', 'src/controller_guard.py', 'src/controller_upgrade.py',
             'src/startup_environment.py', 'src/common.py', 'src/gpu.py')
    manifest.write_text(''.join(f'{hashlib.sha256((bundle / name).read_bytes()).hexdigest()}  {name}\n'
                                for name in names))
    return shared, bundle, manifest


def test_current_bundle_manifest_matches_source_layout(tmp_path, monkeypatch):
    shared, bundle, manifest = make_bundle(tmp_path)
    monkeypatch.setattr(controller_upgrade, 'checked_path', lambda path: path.resolve(strict=True))
    assert revision(shared) == revision(bundle) == TARGET_REVISION
    assert controller_upgrade.verified_manifest(bundle, manifest)
    manifest.write_text(''.join(line for line in manifest.read_text().splitlines(keepends=True)
                                if not line.endswith('  src/launcher.py\n')))
    with pytest.raises(ValueError, match='omits required source files'):
        controller_upgrade.verified_manifest(bundle, manifest)


class Roster:
    def __init__(self, tmp_path, fixture, tree, name, pinned=False, start_source=True):
        manager, config, env, work = fixture
        self.tmp = tmp_path
        self.name = name
        self.source_tree = tree
        self.run = work.parent
        self.worker = NAME
        state = manager.states[NAME]
        if name == 'claude_legacy':
            state.pop('providers', None)
            self.worker = 'claude_1'
            claude_work = self.run / self.worker
            work.rename(claude_work)
            work = claude_work
            config['workers'][0].update(name=self.worker, kind='claude', model='opus')
            fake_claude = tmp_path / 'fake-claude'
            fake_claude.write_text('#!' + sys.executable + '\n' + CLAUDE_CLI)
            fake_claude.chmod(0o700)
            env.update(CLAUDE_BIN_PATH=str(fake_claude), RSTATION_WORKER_CLAUDE_API_KEY='fixture-claude',
                       RSTATION_WORKER_CLAUDE_BASE_URL='http://127.0.0.1:1')
        self.runtime = work / '.runtime'
        self.env = dict(env, HOME=str(tmp_path), RSTATION_AGENT_DATA=str(self.run.parent))
        from conftest import write_mock_providers
        write_mock_providers(self.run.parent / 'providers.env', env)
        fake_cli = Path(env['ANTIGRAVITY_BIN_PATH'])
        fake_cli.write_text(fake_cli.read_text().replace(
            'if not prompt:\n    sys.exit(1)', 'if not prompt:\n    prompt = "synthetic"').replace(
                "print(json.dumps(dict(event='result', result=dict(conversation_id=sid, status='SUCCESS'",
                "print(json.dumps(dict(step_update=dict(step_type='tool', step_index=1, state='DONE'))), flush=True)\n"
                "print(json.dumps(dict(event='result', result=dict(conversation_id=sid, status='SUCCESS'"))
        self.pool = [hashlib.sha256((route['base_url'].rstrip('/') + '\0' + route['api_key']).encode()).hexdigest()
                     for route in routes('gemini', env)]
        self.shared, self.bundle, self.manifest = make_bundle(tmp_path)

        self.store = tmp_path / 'store'
        self.store.mkdir()
        self.processes = []
        config.update(name=self.run.name, replacement_managed=True, live_input=False,
                      gpu_coord_file=str(tmp_path / 'gpu-coord.json'), council=False, coder=False)
        config['workers'][0]['gpus'] = [0]
        save(self.run / 'run.json', config)
        self.run.chmod(0o700)
        self.runtime.joinpath('PAUSE').touch()
        state.update(status='paused', pid=None, launches=1, token=OLD,
                                    gemini_rotation={'enabled': [self.pool[1]],
                                                     'next_key': self.pool[1], 'session': OLD})
        save(self.runtime / 'state.json', state)
        self.cli(self.bundle, 'retain')
        if pinned:
            self.pin()
        if start_source:
            self.start_source()

    def start_source(self):
        self.source = self.spawn(self.source_tree, 'controller')
        self.original = until(lambda: self.receipt('controller', self.source.pid))
        self.guardian = until(lambda: self.receipt('guardian'))
        # The original controller starts its guardian normally. Replace that
        # test-owned guardian with one using an isolated upgrade store.
        self.retire_guardian(self.guardian)
        self.old_guard_proc = self.spawn(self.source_tree, 'guardian')
        self.guardian = until(lambda: self.receipt('guardian', self.old_guard_proc.pid))

    def receipt(self, role, pid=None):
        value = read(self.run / (role + '.json'), {}) or {}
        if (pid is None or pid == value.get('pid')) and alive(value.get('pid'), value.get('token')):
            return value
        return None

    def command(self, tree, action, *extra):
        return [sys.executable, '-B', str(HERE / 'partc_local_process.py'),
                str(tree), str(self.run), str(self.store), action, *map(str, extra)]

    def cli(self, tree, action, *extra):
        return subprocess.run(self.command(tree, action, *extra), env=self.env,
                              check=True, capture_output=True, text=True, timeout=15)

    def spawn(self, tree, action, *extra):
        log = self.tmp / (action + '.log')
        with log.open('ab') as stream:
            child = subprocess.Popen(self.command(tree, action, *extra), env=self.env,
                                     start_new_session=True, stdout=stream, stderr=stream)
        self.processes.append(child)
        return child

    def native(self, mode):
        child = self.spawn(self.source_tree, 'native', mode)
        marker = self.tmp / 'tool.pid'
        if mode in {'tool', 'group'}:
            until(marker.exists)
        launch = self.runtime / 'launch_000001'
        launch.mkdir(exist_ok=True)
        event = ({'step_update': {'step_type': 'tool', 'step_index': 1, 'state': 'RUNNING'}}
                 if mode == 'journal' else {})
        if mode == 'journal' and self.worker == 'claude_1':
            event = {'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': 'tool1'}]}}
        (launch / 'transcript.jsonl').write_text(json.dumps(event) + '\n')
        state = read(self.runtime / 'state.json')
        save(self.runtime / 'state.json', dict(state, pid=child.pid, pid_token=pid_token(child.pid)))
        return child

    def pin(self):
        # Pin this roster to its second provider: an order-only override beside the run.
        (self.run / 'providers.env').write_text('GEMINI_PROVIDERS=backup\n')
        self.pinned_route = 'backup'

    def start_handoff(self, wait=15):
        return self.spawn(self.bundle, 'handoff', self.shared, self.manifest,
                          self.original['pid'], self.original['token'], wait)

    def complete(self, issuer):
        assert issuer.wait(timeout=42) == 0, (self.tmp / 'handoff.log').read_text()
        record = json.loads((self.tmp / 'handoff.log').read_text().splitlines()[-1])
        new = until(lambda: self.receipt('controller', record['observed']['pid']))
        assert new['code_revision'] == record['observed']['revision'] == TARGET_REVISION
        assert not alive(self.original['pid'], self.original['token'])
        assert not alive(self.guardian['pid'], self.guardian['token'])
        guardian = until(lambda: self.receipt('guardian'))
        assert guardian['code_revision'] == TARGET_REVISION
        assert controller_upgrade.has_startup_lock(guardian['pid'], (self.run / 'guardian.lock').stat())
        assert guardian['controller_pid'] == new['pid']
        return record, new

    def archive(self, record):
        result = json.loads(self.cli(self.bundle, 'archive', record['id']).stdout)
        assert result['live_at_archive']
        assert (self.store / (record['id'] + '.completed.json')).is_file()

    def retire_guardian(self, guardian):
        os.kill(guardian['pid'], signal.SIGTERM)
        until(lambda: not alive(guardian['pid'], guardian['token']))

    def first_launch(self):
        (self.runtime / 'PAUSE').unlink()
        def first():
            value = read(self.runtime / 'state.json', {})
            if (value.get('launches', 0) >= 2
                    and (self.worker == 'claude_1' or value.get('launch_route_id'))):
                return value
        state = until(first)
        resumed = until(lambda: read(self.runtime.parent / 'resume.json', {}))
        args = resumed['args']
        flag = '--resume' if self.worker == 'claude_1' else '--conversation'
        assert args[args.index(flag) + 1] == OLD
        until(lambda: (progress if (progress := read(self.runtime / 'state.json', {}))
                       .get('last_tool_completed') and progress.get('last_response') else None))
        return state

    def close(self):
        (self.run / 'STOP').touch()
        for role in ('guardian', 'controller'):
            entry = self.receipt(role)
            if entry:
                os.kill(entry['pid'], signal.SIGTERM)
                until(lambda: not alive(entry['pid'], entry['token']))
        for process in reversed(self.processes):
            cleanup(process)


@contextmanager
def roster(tmp_path, slot, releases, name='gemini_legacy', pinned=False, start_source=True):
    run = Roster(tmp_path, slot, releases[name], name, pinned, False)
    try:
        if start_source:
            run.start_source()
        yield run
    finally:
        run.close()


def test_issuer_rejects_manifest_missing_required_startup_source(tmp_path, slot, releases):
    with roster(tmp_path, slot, releases) as run:
        run.manifest.write_text(''.join(line for line in run.manifest.read_text().splitlines(keepends=True)
                                        if not line.endswith('  src/startup_environment.py\n')))
        process = run.start_handoff()
        assert process.wait(timeout=10) != 0
        assert 'Release manifest omits required source files.' in (tmp_path / 'handoff.log').read_text()
        assert not list(run.store.glob('*.json'))
        assert run.receipt('controller', run.source.pid)
        assert run.receipt('guardian', run.guardian['pid'])


@pytest.mark.parametrize('name', ['gemini_legacy', 'gemini_current'])
@pytest.mark.parametrize('pinned', [True, False])
def test_first_shared_launch_routes(tmp_path, slot, releases, name, pinned):
    with roster(tmp_path, slot, releases, name, pinned) as run:
        record, _ = run.complete(run.start_handoff())
        first = run.first_launch()
        assert 'route_legacy' not in first
        assert 'launch_route_ids' not in first
        assert first['launch_route_id'] == ('backup' if pinned else 'primary')
        run.archive(record)


@pytest.mark.parametrize('name', BASELINE_ROLES)
def test_idle_guardian_and_future_reload(tmp_path, slot, releases, name):
    with roster(tmp_path, slot, releases, name) as run:
        assert revision(run.shared) == revision(run.bundle) == TARGET_REVISION
        run.cli(run.bundle, 'ownership', run.shared)
        record, new = run.complete(run.start_handoff())
        guardian = run.receipt('guardian')
        run.first_launch()
        (run.runtime / 'PAUSE').touch()
        until(lambda: not read(run.runtime / 'state.json', {}).get('pid'))
        run.archive(record)
        with (run.shared / 'src/controller_guard.py').open('a') as stream:
            stream.write('\n# synthetic later source revision\n')
        assert revision(run.shared) != TARGET_REVISION
        assert json.loads(run.cli(run.bundle, 'reload').stdout)
        later = until(lambda: (item if (item := run.receipt('controller')) and item['pid'] != new['pid']
                               else None))
        assert later['code_revision'] == TARGET_REVISION
        assert run.receipt('guardian', guardian['pid'])['code_revision'] == TARGET_REVISION


@pytest.mark.parametrize('protection', ['tool', 'group', 'journal', 'timeout', 'gpu'])
@pytest.mark.parametrize('name', BASELINE_ROLES)
def test_busy_handoff(tmp_path, slot, releases, name, protection):
    with roster(tmp_path, slot, releases, name) as run:
        if protection == 'gpu':
            helper = run.spawn(run.source_tree, 'native', 'gpu')
            gpu_pid = int(until(lambda: (tmp_path / 'gpu.pid').read_text()
                                if (tmp_path / 'gpu.pid').exists() else None))
            gpu_token = pid_token(gpu_pid)
            save(run.runtime / 'gpu-jobs/work.json',
                 dict(helper_pid=helper.pid, helper_token=pid_token(helper.pid),
                      pid=gpu_pid, token=gpu_token, owner='synthetic'))
            process = run.start_handoff(wait=45)
            # The same deadline on a short attempt proves pre-publication waiting.
            assert not json.loads(run.cli(run.bundle, 'reload').stdout)
            assert process.poll() is None and not list(run.store.glob('*.json'))
            assert run.receipt('controller', run.source.pid)
            assert run.receipt('guardian', run.guardian['pid'])
            assert alive(gpu_pid, gpu_token) and helper.poll() is None
            (tmp_path / 'tool-done').touch()
            until(lambda: not alive(gpu_pid, gpu_token))
            run.runtime.joinpath('gpu-jobs/work.json').unlink()
            record, _ = run.complete(process)
            run.archive(record)
            return
        native = run.native('tool' if protection == 'timeout' else protection)
        process = run.start_handoff(wait=4 if protection == 'timeout' else 45)
        pending = until(lambda: (state if (state := read(run.run / 'guardian.json', {}))
                                .get('upgrade', {}).get('status') == 'waiting_for_idle' else None))
        assert pending['controller_pid'] == run.source.pid
        assert process.poll() is None and native.poll() is None
        if protection != 'journal':
            tool = int((tmp_path / 'tool.pid').read_text())
            assert alive(tool, pid_token(tool))
            assert Path(f'/proc/{tool}/stat').read_text().rsplit(')', 1)[1].split()[0] not in {'T', 't'}
        if protection == 'timeout':
            assert process.wait(timeout=10) != 0
            assert 'Handoff ended before source exit.' in (tmp_path / 'handoff.log').read_text()
            assert run.receipt('controller', run.source.pid) and native.poll() is None
            assert run.receipt('guardian', run.guardian['pid'])
            assert alive(tool, pid_token(tool))
            record, = run.store.glob('*.json')
            assert read(record)['started'] is None and read(record)['observed'] is None
        else:
            (tmp_path / 'tool-done').touch()
            if protection == 'journal':
                (run.runtime / 'launch_000001/transcript.jsonl').write_text('{}\n')
            record, _ = run.complete(process)
            run.archive(record)
