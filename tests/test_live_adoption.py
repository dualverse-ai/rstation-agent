import json
from contextlib import suppress
import os
from pathlib import Path
import hashlib
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from checkpoint_retirement import retire
from common import ROOT, alive, lock, pid_token, read, save
from live_adoption import discover
from live_watchdog import descendants, process
from recovery import ResearchManager
from worker_control import process_requests, queue_request


WRAPPER = """
import json, os, subprocess, sys, time
from pathlib import Path
from common import pid_token, save
from types import SimpleNamespace
from worker_control import offer_checkpoint
kind, work, sid = sys.argv[2], Path(sys.argv[4]), sys.argv[10]
program = os.environ['FIXTURE_PROGRAM']
name = {'codex':'codex', 'claude':'claude', 'gemini':'agy'}[kind]
if kind == 'gemini' and os.environ.get('FIXTURE_BRIDGE'):
    import socket
    bridge = socket.socket()
    bridge.bind(('127.0.0.1', 0))
    bridge.listen()
    os.environ['GOOGLE_GEMINI_BASE_URL'] = f'http://127.0.0.1:{bridge.getsockname()[1]}'
command = ['bash','-c','exec -a "$1" "${@:2}"','fixture',name, os.environ['FIXTURE_PYTHON']]
if kind == 'codex':
    command = [os.environ['FIXTURE_CODEX_NATIVE']]
child = subprocess.Popen([*command, program, str(work), kind])
save(work/'.runtime/live_input.json', dict(pid=child.pid,token=pid_token(child.pid),backend=kind))
def write(event):
    print(json.dumps(event), flush=True)
if kind == 'codex':
    write(dict(type='thread.started', thread_id=sid))
    write(dict(type='turn.started'))
    write(dict(type='turn.completed'))
elif kind == 'claude':
    write(dict(type='system',subtype='init',session_id=sid))
    write(dict(type='assistant',message={'content':[{'type':'tool_use','id':'running'}]}))
else:
    write(dict(event='init',conversation_id=sid))
    if os.environ.get('FIXTURE_GEMINI_CHECKPOINT'):
        write(dict(event='result', result=dict(status='SUCCESS', conversation_id=sid, response='Complete.')))
    else:
        write(dict(step_update={'step_type':'tool','step_index':1,'state':'ACTIVE'}))
while not (work.parent/'done').exists():
    if (work/'offer').exists():
        if kind == 'gemini' and os.environ.get('FIXTURE_GEMINI_CHECKPOINT'):
            request = json.loads((work/'.runtime/worker-control-request.json').read_text())
            assert len(request['pool_sha256']) == 64
        if (work/'.runtime/worker-control-request.json').exists():
            offer_checkpoint(SimpleNamespace(args=SimpleNamespace(workspace=work),busy=False,output=b''))
    time.sleep(.02)
child.wait(timeout=5)
"""

NATIVE = r"""
import ctypes, os, subprocess, sys, time
from pathlib import Path
from common import lock
work, kind = Path(sys.argv[1]), sys.argv[2]
if kind == 'experiment':
    index = sys.argv[3]
    held = lock(work/f'{index}.lock')
    inherited = ctypes.c_int()
    assert ctypes.CDLL(None).prctl(2, ctypes.byref(inherited), 0, 0, 0) == 0
    (work/f'{index}.parent-death-signal').write_text(str(inherited.value))
    while not (work.parent/'done').exists() and not (work/'finish-experiments').exists():
        with (work/f'{index}.writes').open('a') as stream:
            stream.write('tick\n')
        time.sleep(.02)
    sys.exit()
children = []
helper = Path(os.readlink('/proc/self/exe')).with_name('codex-code-mode-host')
if kind == 'codex':
    setup_group = os.setpgrp if os.environ['FIXTURE_HELPER_PGID'] == 'own' else None
    children.append(subprocess.Popen([str(helper), __file__, str(work), 'helper'],
                                     preexec_fn=setup_group))
    for index in (() if os.environ.get('FIXTURE_NO_RESEARCH') else ('a', 'b')):
        children.append(subprocess.Popen(
            ['bash','-c','"$@" & wait','fixture',os.environ['FIXTURE_PYTHON'],__file__,
             str(work),'experiment',index], start_new_session=True))
elif kind != 'helper' and not (kind == 'gemini' and os.environ.get('FIXTURE_GEMINI_CHECKPOINT')):
    children.append(subprocess.Popen(['sleep','30']))
while not (work.parent/'done').exists():
    if kind == 'helper' and not children and (work/'start-helper-tool').exists():
        children.append(subprocess.Popen(['sleep','30']))
        (work/'helper-tool-started').touch()
    if kind == 'codex' and (work/'start-late-tool').exists() and not (work/'late-tool-started').exists():
        children.append(subprocess.Popen(['sleep','30']))
        (work/'late-tool-started').touch()
    time.sleep(.02)
for child in children:
    if kind != 'codex' or child.args[0] == 'sleep':
        child.terminate()
    child.wait(timeout=5)
"""


def eventually(predicate):
    deadline = time.monotonic() + 7
    while time.monotonic() < deadline:
        if result := predicate():
            return result
        time.sleep(.02)
    pytest.fail('Fixture did not reach expected state')


def installed_codex(directory):
    directory.mkdir()
    native = directory/'codex'
    for binary in (native, directory/'codex-code-mode-host'):
        shutil.copy('/usr/bin/python3', binary)
    return native


@pytest.fixture
def roster(tmp_path, request):
    script = tmp_path/'live_cli.py'
    script.write_text(WRAPPER)
    program = tmp_path/'native.py'
    program.write_text(NATIVE)
    run = tmp_path/'run'
    workers = [dict(name=kind, kind=kind, model='fixture') for kind in ('codex', 'claude', 'gemini')]
    config = dict(workers=workers, url='http://fixture.test', idle_seconds=0)
    save(run/'run.json', config)
    native = installed_codex(tmp_path/'installed')
    mode = getattr(request, 'param', 'research')
    env = dict(os.environ, PYTHONPATH=os.pathsep.join((str(ROOT / 'src'), str(ROOT))),
               FIXTURE_PROGRAM=str(program),
               FIXTURE_HELPER_PGID='shared' if mode == 'shared' else 'own',
               FIXTURE_PYTHON=sys.executable, FIXTURE_CODEX_NATIVE=str(native))
    if mode != 'research':
        env['FIXTURE_NO_RESEARCH'] = '1'
    if mode == 'gemini':
        env['FIXTURE_GEMINI_CHECKPOINT'] = '1'
    wrappers = []
    waiter = None
    try:
        for worker in workers:
            kind = worker['kind']
            work = run/kind
            folder = work/'.runtime'
            launch = folder/'launch_000001'
            launch.mkdir(parents=True)
            prompt = launch/'prompt.txt'
            prompt.touch()
            sid = 'fixture-' + kind
            with (launch/'transcript.jsonl').open('w') as out, (launch/'stderr.txt').open('w') as err:
                wrapper = subprocess.Popen(
                    [sys.executable, str(script), '--kind', kind, '--workspace', str(work),
                     '--prompt-file', str(prompt), '--model', 'fixture', '--conversation', sid,
                     '--', kind], env=env, cwd=work, start_new_session=True, stdout=out, stderr=err)
            wrappers.append(wrapper)
            save(folder/'state.json', dict(status='running', token=sid, pid=wrapper.pid,
                                           pid_token=pid_token(wrapper.pid), launches=1, spawn=1,
                                           resumes=0, next=0, last_process_group=wrapper.pid))
        sessions = eventually(lambda: discover(run, config, parent=os.getpid()))
        if mode == 'research':
            eventually(lambda: all((run/'codex'/f'{index}.writes').exists() for index in ('a','b')))
            owner = run/'codex/a.lock'
            receipt = run/'waiter-acquired'
            waiter = subprocess.Popen([sys.executable, '-c',
                'from common import lock; from pathlib import Path; import sys; '
                'with_lock = lock(sys.argv[1]); Path(sys.argv[2]).touch()',
                str(owner), str(receipt)], env=env)
        ledger = run/'gpu.json'
        save(ledger, dict(allocations={'remote': {'station_id': 'simulated-reservation'}}))
        yield run, config, env, sessions, waiter, ledger
    finally:
        (run/'done').touch()
        for wrapper in wrappers:
            wrapper.wait(timeout=8)
        if waiter:
            waiter.wait(timeout=8)


def research_processes(wrapper):
    return [(item['pid'], item['start']) for item in descendants(wrapper.pid).values()
            if os.getsid(item['pid']) != os.getsid(wrapper.pid)]


def helper_identity(wrapper):
    return eventually(lambda: next(
        ((item['pid'], item['start']) for item in descendants(wrapper.pid).values()
         if item['args'] and Path(item['args'][0]).name == 'codex-code-mode-host'), None
    ))


@pytest.mark.parametrize('roster', ['shared', 'own'], indirect=True)
def test_adopt_and_retire_one_worker(roster, monkeypatch):
    run, config, env, sessions, _, ledger = roster
    monkeypatch.setattr('recovery.executable', lambda *_: ('fixture', os.environ['PATH']))
    manager = ResearchManager(run, config, env, adopted=sessions)
    manager.poll_cli_jobs()
    assert manager.pending_tools['claude'] == {'running'}
    assert manager.pending_tools['gemini'] == {1}
    original = sessions['codex'].process
    helper = helper_identity(original)
    assert os.getsid(helper[0]) == os.getsid(original.native[0])
    assert os.getpgid(helper[0]) == (helper[0] if env['FIXTURE_HELPER_PGID'] == 'own' else original.pid)
    before = ledger.read_bytes()
    request = queue_request(run, 'codex', expected_revision=0, restart=True)
    folder = run/'codex/.runtime'
    process_requests(manager)
    assert original.poll() is None
    (run/'codex/offer').touch()
    eventually((folder/'worker-control-ready.json').exists)
    process_requests(manager)
    assert original.poll() == -1 and 'codex' not in manager.active_sessions
    assert not alive(*helper)
    assert set(manager.active_sessions) == {'claude', 'gemini'}
    assert all(s.process.poll() is None for s in manager.active_sessions.values())
    assert ledger.read_bytes() == before
    applied = read(folder/'worker-control-receipt.json')
    assert applied['id'] == request['id'] and applied['status'] == 'applied'
    assert manager.states['codex']['token'] == 'fixture-codex'
    assert manager._next_cli_job_launch('codex', manager._load_cli_job_state('codex')).resume_token == 'fixture-codex'
    assert set(discover(run, config)) == {'claude', 'gemini'}


@pytest.mark.parametrize('roster', ['gemini'], indirect=True)
def test_legacy_gemini_wrapper_offers_held_checkpoint(roster, monkeypatch):
    run, config, env, sessions, _, _ = roster
    monkeypatch.setattr('recovery.executable', lambda *_: ('fixture', os.environ['PATH']))
    (run.parent/'providers.env').write_text(
        'GEMINI_PROVIDERS=fixture\nGEMINI_fixture_API_KEY=fixture-key\n'
        'GEMINI_fixture_BASE_URL=http://127.0.0.1:1\n'
    )
    manager = ResearchManager(run, config, env, adopted=sessions)
    request = queue_request(run, 'gemini', expected_revision=0, restart=True)
    folder = run/'gemini/.runtime'
    (folder.parent/'offer').touch()
    eventually(lambda: read(folder/'worker-control-ready.json', {}).get('request_id') == request['id'])
    process_requests(manager)
    assert read(folder/'worker-control-receipt.json')['status'] == 'applied'
    assert manager.states['gemini']['token'] == 'fixture-gemini'
    assert sessions['gemini'].process.poll() == -1
    assert all(sessions[name].process.poll() is None for name in ('claude', 'codex'))


@pytest.mark.parametrize('roster', ['own'], indirect=True)
@pytest.mark.parametrize('failure', ['foreground', 'sid', 'post-fence', 'helper-reused',
                                     'helper-tool', 'late-native-tool', 'unverified-helper'])
def test_retirement_defers_and_releases_owners(roster, failure, monkeypatch):
    run, config, _, sessions, _, ledger = roster
    wrapper = sessions['codex'].process
    work = run/'codex'
    folder = work/'.runtime'
    state = read(folder/'state.json')
    helper = helper_identity(wrapper)
    if failure == 'unverified-helper':
        binary = Path(os.readlink(f'/proc/{helper[0]}/exe'))
        binary.rename(binary.with_suffix('.previous'))
        shutil.copy('/usr/bin/python3', binary)
    if failure in {'foreground', 'sid'}:
        event = (dict(type='item.started',item=dict(type='command_execution',id='late'))
                 if failure == 'foreground' else dict(type='thread.started',thread_id='other'))
        with Path(sessions['codex'].transcript_path).open('a') as stream:
            stream.write(json.dumps(event) + '\n')
    if failure == 'post-fence':
        import checkpoint_retirement
        original = checkpoint_retirement.retirement_owners
        def late_change(*args):
            return original(*args) if process(wrapper.pid)['state'] != 'T' else None
        monkeypatch.setattr(checkpoint_retirement, 'retirement_owners', late_change)
    if failure in {'helper-reused', 'late-native-tool'}:
        import controller_guard
        from contextlib import contextmanager
        pin = controller_guard.controller_signals

        @contextmanager
        def intercepted(pid, token):
            if pid == helper[0]:
                if failure == 'helper-reused':
                    token = '1'
                else:
                    (work/'start-late-tool').touch()
                    eventually((work/'late-tool-started').exists)
            with pin(pid, token) as send:
                yield send

        monkeypatch.setattr(controller_guard, 'controller_signals', intercepted)
    if failure == 'helper-tool':
        (work/'start-helper-tool').touch()
        eventually((work/'helper-tool-started').exists)
    request = queue_request(run, 'codex', expected_revision=0, restart=True)
    (work/'offer').touch()
    eventually((folder/'worker-control-ready.json').exists)
    assert not retire(run, config['workers'][0], state, request)
    for pid in (wrapper.pid, wrapper.native[0]):
        eventually(lambda: process(pid)['state'] not in {'T','t'})
    assert all(s.process.poll() is None for s in sessions.values())
    assert alive(*helper)
    assert ledger.exists()


@pytest.mark.parametrize('commit', [False, True])
def test_controller_fence_keeps_workers_running(roster, monkeypatch, commit):
    import controller_upgrade as upgrade
    from controller_guard import stopped

    run, config, env, sessions, waiter, ledger = roster
    owners = {}
    for stem in ('controller', 'guardian'):
        owners[stem] = subprocess.Popen([sys.executable, '-c',
            'from common import lock; import sys,time; '
            'held=lock(sys.argv[1]); time.sleep(30)',
            str(run/f'{stem}.lock')], env=env, start_new_session=True)
    try:
        identities = {stem: upgrade.process_identity(p.pid) for stem, p in owners.items()}
        save(run/'guardian.json', identities['guardian'])
        source = identities['controller']
        source_lock = eventually(lambda: (run/'controller.lock').stat()
                                 if (run/'controller.lock').exists() else None)
        for stem, p in owners.items():
            eventually(lambda: upgrade.has_startup_lock(p.pid, (run/f'{stem}.lock').stat())
                       if (run/f'{stem}.lock').exists() else False)
        held = research_processes(sessions['codex'].process)
        with upgrade.fence_for_adoption(run, source, os.getuid(), source_lock,
                                        lambda: discover(run, config)) as (send, _, __):
            assert all(stopped(item['pid'], item['token'], timeout=0) for item in identities.values())
            assert all(session.process.poll() is None for session in sessions.values())
            if commit:
                send(signal.SIGKILL)
                owners['controller'].wait(timeout=5)
        if commit:
            assert set(discover(run, config)) == set(sessions)
            with lock(run/'controller.lock', True):
                with pytest.raises(BlockingIOError):
                    lock(run/'controller.lock', True)
        else:
            assert owners['controller'].poll() is None
            eventually(lambda: not stopped(source['pid'], source['token'], timeout=0))
        eventually(lambda: not stopped(identities['guardian']['pid'],
                                       identities['guardian']['token'], timeout=0))
        assert all(alive(*identity) for identity in held)
        assert waiter.poll() is None and ledger.exists()
    finally:
        for p in owners.values():
            if p.poll() is None:
                p.terminate()
            p.wait(timeout=5)


def test_controller_startup_and_process_loss_keep_all_wrappers(roster):
    from controller_guard import code_revision

    run, config, env, sessions, waiter, ledger = roster
    config.update(replacement_managed=True, storage_gb=100)
    save(run/'run.json', config)
    save(run/'live-adoption.json', {'request': 'fixture'})
    source = """
import os, sys
import capabilities
import controller_guard
import main
import recovery
capabilities.ensure_services = lambda *_: {}
controller_guard.ensure_guardian = lambda *_: None
recovery.executable = lambda *_: ('fixture', os.environ['PATH'])
main.controller(sys.argv[1], keep_experiments=True)
"""
    owners = []
    try:
        for _ in range(2):
            owner = subprocess.Popen([sys.executable, '-c', source, str(run)], env=env,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            owners.append(owner)
            record = eventually(lambda: value if (value := read(run/'controller.json', {})).get('pid')
                                == owner.pid else None)
            assert record['code_revision'] == code_revision()
            assert all(s.process.poll() is None for s in sessions.values())
            assert waiter.poll() is None and ledger.exists()
            duplicate = subprocess.run([sys.executable, '-c', source, str(run)], env=env,
                                       capture_output=True, timeout=5)
            assert duplicate.returncode != 0 and b'BlockingIOError' in duplicate.stderr
            owner.kill()
            owner.wait(timeout=5)
    finally:
        for owner in owners:
            if owner.poll() is None:
                owner.kill()
            owner.wait(timeout=5)


def test_transport_listener_ownership_and_proc_denial(monkeypatch):
    from types import SimpleNamespace
    import live_adoption as adoption

    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        endpoint = f'http://127.0.0.1:{listener.getsockname()[1]}'
        monkeypatch.setattr(adoption, 'endpoints', lambda pid: [endpoint] if pid == 999 else [])
        session = SimpleNamespace(process=SimpleNamespace(pid=os.getpid(), native=(999, 'fixture')))
        # Read the real namespace's listener table while checking the native URL.
        real_listeners = adoption.listeners
        monkeypatch.setattr(adoption, 'listeners', lambda _, *args: real_listeners(os.getpid(), *args))
        assert adoption.independent_transport(session)
        session.process.pid = 999
        assert not adoption.independent_transport(session)

        def denied(_):
            raise PermissionError

        monkeypatch.setattr(adoption, 'endpoints', denied)
        assert not adoption.independent_transport(session)


CODEX_RPC = r"""
import json, os, subprocess, sys, time
from pathlib import Path
from urllib.request import Request, urlopen
work = Path.cwd()
sid = None
if not os.environ.get('RSTATION_PROVIDER_RELAY'):
    helper = Path(os.readlink('/proc/self/exe')).with_name('codex-code-mode-host')
    subprocess.Popen([str(helper), '-c', 'import time; time.sleep(120)'], preexec_fn=os.setpgrp)
    # A separate session still receives Linux's parent-death signal.
    import ctypes
    import signal

    def set_parent_death_signal():
        assert ctypes.CDLL(None).prctl(1, signal.SIGTERM, 0, 0, 0) == 0

    for index in ('a', 'b'):
        subprocess.Popen([os.environ['FIXTURE_PYTHON'], os.environ['FIXTURE_PROGRAM'],
                          str(work), 'experiment', index],
                         start_new_session=True, preexec_fn=set_parent_death_signal)
def emit(payload):
    print(json.dumps(payload), flush=True)
for line in sys.stdin:
    event = json.loads(line)
    method, params = event['method'], event.get('params', {})
    if 'id' not in event:
        continue
    result = {}
    if method == 'thread/resume':
        sid = params['threadId']
        result = dict(thread=dict(id=sid))
    if method == 'turn/start':
        assert sid and params['threadId'] == sid
        result = dict(turn=dict(id='fixture-turn'))
    emit(dict(id=event['id'], result=result))
    if method == 'turn/start':
        emit(dict(method='turn/started', params=dict(turn=dict(id='fixture-turn'))))
        if os.environ.get('RSTATION_PROVIDER_RELAY'):
            (work/'native-library-path').write_text(os.environ['LD_LIBRARY_PATH'])
            url = os.environ['CODEX_BASE_URL'].rstrip('/') + '/responses'
            reply = urlopen(Request(url, json.dumps({'sid':sid}).encode(),
                                    {'Authorization':'Bearer '+os.environ['CODEX_API_KEY']}), timeout=5)
            assert reply.read() == b'provider-response'
            emit(dict(method='item/completed', params=dict(item=dict(
                id='fixture-reply',type='agentMessage',text='routed fixture reply'))))
        emit(dict(method='turn/completed', params=dict(turn=dict(status='completed'))))
"""


SOURCE = """
import os, subprocess, sys, time
from pathlib import Path
from common import lock, pid_token, save
run, replacement, sibling, codex = map(Path, sys.argv[1:5])
held = lock(run/'controller.lock')
save(run/'controller.json', dict(pid=os.getpid(), token=pid_token(os.getpid())))
if os.environ.get('FIXTURE_CONTROLLER_RELAY'):
    import socket
    relay = socket.socket()
    relay.bind(('127.0.0.1', 0))
    relay.listen()
    os.environ['CODEX_BASE_URL'] = f'http://127.0.0.1:{relay.getsockname()[1]}'
children = []
for kind in ('codex', 'claude', 'gemini'):
    work = run/kind
    launch = work/'.runtime/launch_000001'
    launch.mkdir(parents=True)
    prompt = launch/'prompt.txt'
    prompt.touch()
    sid = 'fixture-'+kind
    script = replacement/'src/live_cli.py' if kind == 'codex' else sibling
    native = [str(codex), 'exec'] if kind == 'codex' else [kind]
    with (launch/'transcript.jsonl').open('w') as out, (launch/'stderr.txt').open('w') as err:
        wrapper = subprocess.Popen(
            [sys.executable, str(script), '--kind', kind, '--workspace', str(work),
             '--prompt-file', str(prompt), '--model', 'fixture', '--conversation', sid,
             '--', *native], cwd=work, start_new_session=True, stdout=out, stderr=err)
    children.append(wrapper)
    state = dict(status='running', token=sid, pid=wrapper.pid, pid_token=pid_token(wrapper.pid),
                 launches=1, spawn=1, resumes=0, next=0, last_process_group=wrapper.pid)
    save(work/'.runtime/state.json', state)
while not (run/'done').exists():
    time.sleep(.05)
for session in children:
    session.terminate()
    session.wait(timeout=5)
"""


def fixture_bundle(tmp_path):
    import dotenv
    import yaml

    bundle = tmp_path/'bundle'
    bundle.mkdir()
    for path in ROOT.glob('*.py'):
        shutil.copy(path, bundle)
    shutil.copytree(ROOT / 'src', bundle / 'src', ignore=shutil.ignore_patterns('__pycache__'))
    for name in ('vendor', 'prompts', 'skills'):
        shutil.copytree(ROOT/name, bundle/name, ignore=shutil.ignore_patterns('__pycache__'))
    # Simulate the privileged file owner under an ordinary UID. The issuer,
    # launcher processes, manifest validation, locks and signals are real.
    store = tmp_path/'store'
    store.mkdir(mode=0o700)
    upgrade = bundle/'src/controller_upgrade.py'
    source = upgrade.read_text().replace(
        "STORE = os.environ.get('RSTATION_UPGRADE_STORE')", f"STORE = Path({str(store)!r})"
    ).replace('OWNER = 0', 'OWNER = os.geteuid()').replace(
        'if info.st_uid != OWNER or info.st_mode & 0o022:',
        'if info.st_dev == STORE.stat().st_dev and info.st_ino == STORE.stat().st_ino '
        'and (info.st_uid != OWNER or info.st_mode & 0o022):'
    ).replace(
        'return dict(user=uid, group=account.pw_gid, extra_groups=os.getgrouplist(account.pw_name, account.pw_gid))',
        'return dict(user=uid, group=account.pw_gid)'
    )
    upgrade.write_text(source)
    venv = bundle/'.venv'
    (venv/'bin').mkdir(parents=True)
    python = venv/'bin/python'
    python.write_text(
        '#!/bin/sh\n'
        'test -z "${LD_LIBRARY_PATH+x}${LD_PRELOAD+x}${WANDB_API_KEY+x}" || exit 91\n'
        f'test "$(id -u)" = {os.getuid()} || exit 92\n'
        f'exec {shlex.quote(sys.executable)} "$@"\n'
    )
    python.chmod(0o755)
    (venv/'pyvenv.cfg').write_text('home = /usr/bin\n')
    site = venv/'lib'/f'python{sys.version_info.major}.{sys.version_info.minor}'/'site-packages'
    site.mkdir(parents=True)
    for module in (dotenv, yaml):
        shutil.copytree(Path(module.__file__).parent, site/module.__name__,
                        ignore=shutil.ignore_patterns('__pycache__'))
    manifest = tmp_path/'release.sha256'
    manifest.write_text(''.join(f'{hashlib.sha256(path.read_bytes()).hexdigest()}  '
                                f'{path.relative_to(bundle)}\n'
                                for path in sorted(bundle.rglob('*')) if path.is_file()))
    return bundle, store, manifest


@pytest.mark.parametrize('mode', ['success', 'before-commit', 'loader-rejected', 'replacement-failure',
                                  'replacement-timeout', 'witness-race', 'controller-transport'])
def test_full_issuer_handoff(tmp_path, mode):
    from controller_upgrade import boot_id, has_startup_lock
    from startup_environment import retain
    from test_provider_relay import api

    bundle, store, manifest = fixture_bundle(tmp_path)
    run = tmp_path/'run'
    run.mkdir(mode=0o700)
    config = dict(workers=[dict(name=kind, kind=kind, model='fixture', gpus=[])
                           for kind in ('codex', 'claude', 'gemini')],
                  url='http://fixture.invalid', category='open_ended', problem='fixture',
                  live_input=True, idle_seconds=0,
                  replacement_managed=True, storage_gb=100, gpu_coord_file=str(run/'gpu.json'))
    save(run/'run.json', config)
    sibling = tmp_path/'siblings/live_cli.py'
    sibling.parent.mkdir()
    sibling.write_text(WRAPPER)
    program = tmp_path/'native.py'
    program.write_text(NATIVE)
    codex = tmp_path/'codex'
    native_exe = installed_codex(tmp_path/'installed')
    codex.write_text(f'#!/bin/bash\nexec {shlex.quote(str(native_exe))} "$0.py" "$@"\n')
    codex.with_suffix('.py').write_text(CODEX_RPC)
    codex.chmod(0o700)
    # Use the supplied absolute binaries through the genuine retained probe.
    settings = dict(PATH=os.environ['PATH'], CODEX_BIN_PATH=str(codex),
                    CLAUDE_BIN_PATH=str(codex), ANTIGRAVITY_BIN_PATH=str(codex),
                    LD_LIBRARY_PATH=str(tmp_path/'libraries'), WANDB_API_KEY='fixture-service-key')
    if mode == 'loader-rejected':
        settings['LD_PRELOAD'] = 'fixture-library.so'
    retain(run, settings)
    from startup_environment import FILE
    retained = (run/FILE).read_bytes()
    env = dict(settings, PYTHONPATH=os.pathsep.join((str(bundle / 'src'), str(bundle))),
               FIXTURE_PROGRAM=str(program),
               FIXTURE_PYTHON=sys.executable, FIXTURE_BRIDGE='1')
    env.pop('LD_PRELOAD', None)
    if mode == 'controller-transport':
        env['FIXTURE_CONTROLLER_RELAY'] = '1'
    legacy_guard = """
from common import lock, pid_token, save
from pathlib import Path
import os, sys, time
run=Path(sys.argv[1])
held=lock(run/'guardian.lock')
save(run/'guardian.json', dict(pid=os.getpid(), token=pid_token(os.getpid())))
while not (run/'done').exists():
    time.sleep(.05)
"""
    source = subprocess.Popen([sys.executable, '-c', SOURCE, str(run), str(bundle),
                               str(sibling), str(codex)], env=env)
    guardian = subprocess.Popen([sys.executable, '-c', legacy_guard, str(run)], env=env)
    all_identities = []
    waiter = None
    try:
        sessions = eventually(lambda: discover(run, config, parent=source.pid))
        eventually(lambda: all((run/'codex'/f'{index}.writes').exists() for index in ('a', 'b')))
        roots = research_processes(sessions['codex'].process)
        helper = helper_identity(sessions['codex'].process)
        assert os.getpgid(helper[0]) == helper[0]
        assert os.getsid(helper[0]) == os.getsid(sessions['codex'].process.native[0])
        assert len(roots) == 2
        for pid, _ in roots:
            assert os.getsid(pid) == pid
        for name in ('a', 'b'):
            assert (run/'codex'/f'{name}.parent-death-signal').read_text() == str(signal.SIGTERM)
        for session in sessions.values():
            proc = session.process
            all_identities.extend([(proc.pid, proc.token), proc.native])
            all_identities.extend((item['pid'], item['start']) for item in descendants(proc.pid).values())
        waiter = subprocess.Popen([sys.executable, '-c',
            'import sys; from pathlib import Path; from common import lock; '
            'held=lock(sys.argv[1]); Path(sys.argv[2]).touch()',
            str(run/'codex/a.lock'), str(run/'waiter-acquired')], env=env)
        ledger = run/'gpu.json'
        save(ledger, dict(allocations={'remote': {'station_id': 'simulated-job'}}))
        original_ledger = read(ledger)
        job_record = run/'codex/.runtime/gpu-jobs/exited.json'
        save(job_record, dict(owner='fixture-exited', helper_pid=2**30, helper_token='1',
                              pid=2**30, token='1'))
        old_guardian = eventually(lambda: read(run/'guardian.json', {}))
        start = pid_token(source.pid)
        calls = []
        with api(calls) as upstream:
            (tmp_path/'providers.env').write_text(
                f'CODEX_PROVIDERS=fixture\nCODEX_fixture_API_KEY=fixture-key\nCODEX_fixture_BASE_URL={upstream}\n')
            driver = '''
import sys
import controller_upgrade as upgrade
from pathlib import Path
import argparse, traceback
original_exit = argparse.ArgumentParser.exit
def echo_error(parser, status=0, message=None):
    if sys.exc_info()[0] is not None:
        traceback.print_exc()
    return original_exit(parser, status, message)
argparse.ArgumentParser.exit = echo_error
run, mode = Path(sys.argv[2]), sys.argv.pop(1)
if mode == 'before-commit':
    def fail(*args, **kwargs):
        raise ValueError('fixture before commit')
    upgrade.issue = fail
if mode in ('replacement-failure', 'replacement-timeout'):
    class FailOnce:
        def __call__(self, command, *args, **kwargs):
            if '--upgrade-witness-fd' in command:
                index = command.index('-c') + 1
                original = 'import runpy; runpy.run_module("main", run_name="__main__")'
                if mode == 'replacement-failure':
                    replacement = 'raise SystemExit(23)'
                else:
                    replacement = """
import signal, time
from common import lock, pid_token, save
signal.signal(signal.SIGTERM, signal.SIG_IGN)
path = Path(sys.argv[2])
held = lock(path/'controller.lock', True)
save(path/'stalled.json', dict(pid=os.getpid(), token=pid_token(os.getpid())))
time.sleep(60)
"""
                command[index] = command[index].replace(original, replacement)
            return self.original(command, *args, **kwargs)
    factory = FailOnce()
    factory.original = upgrade.subprocess.Popen
    upgrade.subprocess.Popen = factory
    upgrade.REPLACEMENT_TIMEOUT = 2
if mode == 'witness-race':
    wait = upgrade.wait_for_checkpoint
    def at_deadline(child, fail, label, timeout, verify, *, cancel_witness=None):
        if cancel_witness is None:
            return wait(child, fail, label, timeout, verify)
        import time
        deadline = time.monotonic() + 5
        while not verify():
            if time.monotonic() >= deadline:
                raise AssertionError('Fixture did not reach witness.')
            time.sleep(.02)
        # The first startup observation misses the just-acquired witness.
        observed = iter((False, True))
        wait(child, fail, label, 0, lambda: next(observed) and verify(),
             cancel_witness=cancel_witness)
    upgrade.wait_for_checkpoint = at_deadline
upgrade.main()
'''
            command = [sys.executable, '-c', driver, mode, 'handoff', str(run),
                       '--bundle', str(bundle), '--manifest', str(manifest), '--adopt-live',
                       '--pid', str(source.pid), '--token', start, '--boot', boot_id(), '--wait', '10']
            result = subprocess.run(command, env=env, cwd=bundle, capture_output=True, timeout=35)
            if mode in {'before-commit', 'loader-rejected', 'controller-transport'}:
                expected = {'before-commit': b'fixture before commit', 'loader-rejected': b'loader_override',
                            'controller-transport': b'independent transport'}[mode]
                assert expected in result.stderr, result.stderr.decode()
                assert source.poll() is None and guardian.poll() is None
                assert all(process(p.pid)['state'] not in {'T', 't'} for p in (source, guardian))
                assert not list(store.glob('*.json'))
            else:
                assert (result.returncode == 0) == (mode in {'success', 'witness-race'}), result.stderr.decode()
                stalled = None
                if mode == 'replacement-timeout':
                    assert b'timed out waiting for its startup checkpoint' in result.stderr
                    stalled = read(run/'stalled.json')
                    assert not alive(stalled['pid'], stalled['token'])
                source.wait(timeout=5)
                guardian.wait(timeout=5)
                def replacement():
                    row = read(run/'controller.json', {})
                    return row if row.get('pid') != source.pid and alive(row.get('pid'), row.get('token')) else None
                adopted = eventually(replacement)
                if stalled:
                    assert adopted['pid'] != stalled['pid']
                if mode == 'witness-race':
                    receipt = json.loads(result.stdout.splitlines()[-1])
                    assert adopted['pid'] == receipt['started']['pid'] == receipt['observed']['pid']
                all_identities.append((adopted['pid'], adopted['token']))
                current_guardian = read(run/'guardian.json')
                all_identities.append((current_guardian['pid'], current_guardian['token']))
                assert current_guardian['pid'] != old_guardian['pid']
                assert has_startup_lock(adopted['pid'], (run/'controller.lock').stat())
                assert has_startup_lock(current_guardian['pid'], (run/'guardian.lock').stat())
                for kind, session in sessions.items():
                    native = read(run/kind/'.runtime/live_input.json')
                    assert (native['pid'], native['token']) == session.process.native
                with pytest.raises(BlockingIOError):
                    lock(run/'controller.lock', True)
                if mode == 'success':
                    from controller_guard import controller_signals
                    from live_adoption import independent_transport

                    assert all(independent_transport(session) for session in sessions.values())
                    # Exercise the guardian restart of an already adopted roster.
                    previous = adopted['pid'], adopted['token']
                    with controller_signals(*previous) as send:
                        send(signal.SIGTERM)
                    assert eventually(lambda: not alive(*previous))
                    adopted = eventually(replacement)
                    assert adopted['pid'] != previous[0]
                    all_identities.append((adopted['pid'], adopted['token']))
                    assert read(run/'guardian.json')['pid'] == current_guardian['pid']
                    assert has_startup_lock(adopted['pid'], (run/'controller.lock').stat())
                    assert all(session.process.poll() is None for session in sessions.values())
                    assert job_record.exists()
                    request = queue_request(run, 'codex', expected_revision=0, restart=True)
                    folder = run/'codex/.runtime'
                    ready = lambda: read(folder/'worker-control-ready.json', {}).get('request_id') == request['id']
                    eventually(ready)
                    sizes = [(run/'codex'/f'{name}.writes').stat().st_size for name in ('a', 'b')]
                    eventually(lambda: all((run/'codex'/f'{name}.writes').stat().st_size > size
                                           for name, size in zip(('a', 'b'), sizes)))
                    # Wait through controller polls after the native exposes its held checkpoint.
                    time.sleep(1.2)
                    assert not (folder/'worker-control-receipt.json').exists()
                    assert ready() and all(alive(*identity) for identity in roots)
                    assert sessions['codex'].process.poll() is None
                    assert alive(*sessions['codex'].process.native)
                    assert job_record.exists()
                    with pytest.raises(BlockingIOError):
                        lock(run/'codex/a.lock', True)
                    (run/'codex/finish-experiments').touch()
                    eventually(lambda: all(not alive(*identity) for identity in roots))
                    waiter.wait(timeout=5)
                    eventually(lambda: read(folder/'worker-control-receipt.json', {}).get('id') == request['id'])
                    eventually(lambda: not job_record.exists())
                    eventually(lambda: bool(calls))
                    transcript = folder/'launch_000002/transcript.jsonl'
                    eventually(lambda: transcript.exists() and 'routed fixture reply' in transcript.read_text())
                    assert '"thread_id": "fixture-codex"' in transcript.read_text()
                    assert (run/'codex/native-library-path').read_text() == settings['LD_LIBRARY_PATH']
                    assert not alive(*sessions['codex'].process.native)
                    assert not alive(*helper)
                    assert not alive(sessions['codex'].process.pid, sessions['codex'].process.token)
                    for kind in ('claude', 'gemini'):
                        assert sessions[kind].process.poll() is None
                    native = read(folder/'live_input.json')
                    worker = read(folder/'state.json')
                    all_identities.extend([(native['pid'], native['token']), (worker['pid'], worker['pid_token'])])
        if mode != 'success':
            sizes = {run/'codex'/f'{index}.writes': (run/'codex'/f'{index}.writes').stat().st_size for index in ('a', 'b')}
            eventually(lambda: all(path.stat().st_size > size for path, size in sizes.items()))
            assert all(alive(*identity) for identity in roots)
            assert waiter.poll() is None
            with pytest.raises(BlockingIOError):
                lock(run/'codex/a.lock', True)
        assert read(ledger)['allocations'] == original_ledger['allocations']
        assert (run/FILE).read_bytes() == retained
    finally:
        (run/'done').touch()
        for p in (source, guardian):
            if p.poll() is None:
                p.terminate()
            p.wait(timeout=7)
        if waiter:
            waiter.wait(timeout=7)
        from controller_guard import controller_signals
        for pid, token in reversed(all_identities):
            with suppress(ProcessLookupError):
                with controller_signals(pid, token) as send:
                    send(signal.SIGKILL)
