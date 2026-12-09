import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
from types import SimpleNamespace
import time
import uuid

import pytest

import controller_upgrade as upgrade
from common import ROOT, read, save
from worker_control import snapshot
from recovery import ResearchManager
from test_recovery_ladder import NAME, OLD, NEW, slot
from test_workers import drain
from worker_control import fresh_state_record, recover_fresh_session, workspace_identity


def fixture(folder, identity, phase, backend, route=2, previous_launch=17):
    request_id = '73651cb9-de8b-4578-b2f9-89f5a2c08fb7'
    request = dict(id=request_id, spec=dict(action='fresh', expected_revision=identity['control_revision'],
                   expected_session=OLD), worker=folder.parent.name, workspace=workspace_identity(folder),
                   identity=identity, route=route, previous_launch=previous_launch, process_group=None,
                   expected_block=None, status='pending')
    native = NEW if backend == 'gemini' and phase == 'bound' else None
    if backend != 'gemini':
        native = str(uuid.uuid5(uuid.NAMESPACE_OID, request_id))
    sid = native if phase == 'bound' else None
    fresh = dict(id=request_id, native_id=native, request=request, route=route, workspace=request['workspace'],
                 previous_session_id=OLD, phase=phase)
    launches = previous_launch
    if phase != 'ready':
        launches += 1
        fresh['launch'] = f'launch_{launches:06d}'
    if backend == 'gemini':
        fresh.update(backend=backend)
        if 'pool_sha256' in identity:
            fresh['route_key'] = 'a' * 64
    control = dict(session_id=sid, request_id=request_id, revision=identity['control_revision'] + 1,
                   base_sha256=identity['base_sha256'], settings={})
    if 'pool_sha256' in identity:
        control.update(pool_sha256=identity['pool_sha256'], provider_route=identity['pin'])
    return dict(fresh_session=fresh, worker_control=control, token=sid, launches=launches)


@pytest.fixture
def trusted_approval(monkeypatch):
    def register(state):
        fresh = state['fresh_session']
        approval = dict(request=fresh['request'], native_id=str(uuid.uuid4()))
        if fresh['phase'] != 'bound':
            fresh['native_id'] = approval['native_id']
        assert __import__('fresh_approval').valid_request(approval['request'])
        monkeypatch.setattr('worker_control.approved',
                            lambda key: dict(approval) if key == fresh['id'] else None)
    return register


def crash_journal(slot, events, trusted_approval):
    manager, config, _, work = slot
    config['workers'][0]['model'] = 'gemini-3.1-pro-preview'
    save(manager.run / 'run.json', config)
    folder = work / '.runtime'
    state = manager.states[NAME]
    state.update(fixture(folder, snapshot(config, NAME, state), 'started', 'gemini', route='backup'),
                 status='starting', pid=None)
    trusted_approval(state)
    state.pop('blocked_reason', None)
    state.pop('gemini_rotation', None)
    journal = folder / state['fresh_session']['launch'] / 'transcript.jsonl'
    journal.parent.mkdir()
    journal.write_text(''.join(json.dumps(event) + '\n' for event in events))
    assert fresh_state_record(folder, state)
    recover_fresh_session(folder, state)
    manager.persist(NAME)
    return state


def test_prior_sid_only_crash_journal_relaunches_fresh(slot, trusted_approval):
    manager, config, env, work = slot
    state = crash_journal(slot, [{'event': 'init', 'conversation_id': OLD}], trusted_approval)
    assert state['blocked_reason'] == 'fresh_session_unconfirmed'
    assert state['fresh_session']['phase'] == 'unconfirmed'
    assert state['token'] is None
    assert state['fresh_session']['native_id'] not in (None, OLD)
    assert state['worker_control']['session_id'] is None
    previous_launches = state['launches']

    restarted = ResearchManager(manager.run, config, env)
    try:
        assert restarted.states[NAME]['status'] == 'retrying'
        assert restarted.states[NAME].get('blocked_reason') is None
        restarted.launch_cli_job(NAME)
        drain(restarted)
        assert restarted.states[NAME]['launches'] == previous_launches + 1
        assert restarted.states[NAME]['token'] == NEW
        args = read(work / 'fresh.json')['args']
        assert '--conversation' not in args
        assert OLD not in args
    finally:
        restarted.close()


@pytest.mark.parametrize('event', [
    pytest.param({'event': 'init', 'conversation_id': NEW}, id='two-identities'),
    pytest.param({'type': 'rstation.native_identity_conflict'}, id='explicit-event'),
])
def test_conflicting_crash_journal_stays_held(slot, event, trusted_approval):
    manager, config, env, work = slot
    state = crash_journal(slot, [{'event': 'init', 'conversation_id': OLD}, event], trusted_approval)
    assert state['blocked_reason'] == 'session_identity_conflict'
    assert state['fresh_session']['phase'] == 'unconfirmed'
    assert state['token'] is None

    restarted = ResearchManager(manager.run, config, env)
    try:
        assert restarted.states[NAME]['blocked_reason'] == 'session_identity_conflict'
        assert not restarted.launch_cli_job(NAME)
        assert restarted.states[NAME]['launches'] == state['launches']
    finally:
        restarted.close()


def test_bound_gemini_resumes_saved_native_sid_on_hapi(slot, trusted_approval):
    manager, config, _, work = slot
    # The native mock uses pipes only. The Neon alias starts a loopback bridge.
    config['workers'][0]['model'] = 'gemini-3.1-pro-preview'
    save(manager.run / 'run.json', config)
    folder = work / '.runtime'
    state = manager.states[NAME]
    pool = manager.provider_pool(NAME)
    identity = snapshot(config, NAME, state)
    bound = fixture(folder, identity, 'bound', 'gemini', route='backup')
    hapi = pool[1].name
    state.update(bound, status='continuing', gemini_rotation={}, next=0)
    trusted_approval(state)
    state.pop('blocked_reason', None)
    state.update(route_order=[route.name for route in pool], route_current=hapi, route_failed_at=time.time())
    manager.persist(NAME)

    record = fresh_state_record(folder, state)
    assert record and record['native_id'] == NEW
    manager.launch_cli_job(NAME)
    drain(manager)
    args = read(work / 'resume.json')['args']
    assert args[args.index('--conversation') + 1] == NEW
    assert state['launch_route_id'] == hapi
    assert manager.states[NAME]['token'] == NEW


def private_baseline(role):
    copies = os.environ.get('PARTC_PRIVATE_COPIES')
    manifest = ROOT / '.internal/partc-revisions.json'
    if not copies or not manifest.is_file():
        pytest.skip('Private compatibility requires local fixture copies and a revision manifest')
    directory = json.loads(manifest.read_text())[role]['directory']
    assert Path(directory).name == directory and directory not in ('', '.', '..')
    return Path(copies) / directory


@pytest.mark.parametrize('private,expected_count', [('gemini_current', 32), ('gemini_legacy', 16)])
def test_private_fresh_states_are_accepted(tmp_path, private, expected_count):
    tree = private_baseline(private)
    folder = tmp_path / NAME / '.runtime'
    folder.mkdir(parents=True)
    identity = dict(base_sha256='a' * 64, pool_sha256='b' * 64, model='fixture', control_revision=3,
                    session_id=OLD, pin=None, provider_revision=0)
    cases = {}
    for phase in ('ready', 'started', 'unconfirmed', 'bound'):
        for backend in ('gemini', 'claude'):
            for route in (1, 2):
                for previous in (0, 17):
                    label = f'{phase}/{backend}/{route}/{previous}'
                    cases[label] = fixture(folder, identity, phase, backend, route, previous)
    code = '''
import json, sys
from pathlib import Path
from worker_control import fresh_state_record
folder = Path(sys.argv[1])
cases = json.load(sys.stdin)
print(json.dumps({name: record['native_id'] for name, state in cases.items()
                  if (record := fresh_state_record(folder, state)) is not None}))
'''

    def accepted(source):
        result = subprocess.check_output([sys.executable, '-B', '-c', code, str(folder)],
            cwd=source, env={'PATH': os.defpath, 'PYTHONPATH': os.pathsep.join((
                str(source / 'src' if (source / 'src').is_dir() else source), str(ROOT / 'src')))},
            input=json.dumps(cases), text=True)
        return json.loads(result)

    baseline = accepted(tree)
    revised = accepted(ROOT)
    assert len(baseline) == expected_count
    assert {name: revised[name] for name in baseline.keys() & revised.keys()} == baseline


@pytest.mark.parametrize('private', [None, 'gemini_current', 'gemini_legacy', 'claude_legacy', 'gemini_alternate'])
def test_rollback_issuer_fences_legacy_gpu_slots(tmp_path, monkeypatch, private):
    run = tmp_path / 'run'
    folder = run / NAME / '.runtime'
    folder.mkdir(parents=True)
    save(run / 'run.json', {'workers': [{'name': NAME, 'gpus': [0]}], 'gpu_per_agent': 2})
    (run / 'controller.lock').touch()
    bundle = tmp_path / 'legacy'
    if private is None:
        bundle.mkdir()
        (bundle / 'src').mkdir()
        (bundle / 'src/gpu.py').write_text('# Legacy GPU module has no idle_gpu_slots.\n')
        shutil.copyfile(ROOT / 'src/common.py', bundle / 'src/common.py')
        (bundle / 'vendor').symlink_to(ROOT / 'vendor')
    else:
        shutil.copytree(private_baseline(private), bundle, ignore=shutil.ignore_patterns('__pycache__'))
        if not (bundle / 'vendor').is_dir():
            shutil.copytree(ROOT / 'vendor', bundle / 'vendor')
    monkeypatch.setattr(upgrade, 'OWNER', os.geteuid())
    monkeypatch.setattr(upgrade, 'probe', lambda _: (bundle, Path(sys.executable)))
    monkeypatch.setattr(upgrade, 'verified_manifest', lambda *args, **kwargs: 'a' * 64)
    monkeypatch.setattr(upgrade, 'process_identity', lambda *args: {})
    monkeypatch.setattr(upgrade, 'source_uid', lambda _: os.geteuid())
    monkeypatch.setattr(upgrade, 'controller_credentials', lambda _: {})
    monkeypatch.setattr(upgrade, 'has_startup_lock', lambda *args: True)
    monkeypatch.setattr(upgrade, 'explicit_environment', lambda _: {})
    def startup_probe(label, *_args, **_kwargs):
        if label == 'Startup environment probe':
            return json.dumps([None, '1:2:3:4:5']).encode()
        return b'1234567890abcdef\n'

    monkeypatch.setattr(upgrade, 'startup_probe', startup_probe)
    held = (folder / 'gpu-slot-0.lock').open('a+')
    fcntl.flock(held, fcntl.LOCK_EX)
    released = threading.Event()

    def release():
        held.close()
        released.set()

    class Issued(Exception):
        pass

    def issue(*args, **kwargs):
        assert released.is_set()
        for index in range(2):
            with (folder / f'gpu-slot-{index}.lock').open('a+') as handle:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        raise Issued

    monkeypatch.setattr(upgrade, 'issue', issue)
    timer = threading.Timer(0.4, release)
    timer.start()
    try:
        args = SimpleNamespace(bundle=bundle, manifest=None, run=run, environment='fixture', pid=1,
                               token='test', boot='test', wait=4)
        with pytest.raises(Issued):
            upgrade.handoff(args)
    finally:
        timer.join()
