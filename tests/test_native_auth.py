"""Run launcher and helper lifecycles against disposable CLI processes."""
import json
import os
from pathlib import Path
import sys
import time
import subprocess

import pytest

import coder
import council
import providers
import recovery
import native_auth
import startup_environment
from coder_service import CoderJob
from common import read, save
from council_service import CouncilJob
from launcher import build_config, check_worker_auth, parser
from recovery import ResearchManager
from station.workers.job_manager import CliJobFailure
from supervision import create_group


BINARIES = {'codex': ('codex', 'CODEX_BIN_PATH'), 'claude': ('claude', 'CLAUDE_BIN_PATH'),
            'gemini': ('agy', 'ANTIGRAVITY_BIN_PATH')}
NATIVE_ID = '11111111-1111-4111-8111-111111111111'
AUTH_FIXTURE = {
    'OPENAI_API_KEY': 'fixture-codex-key',
    'OPENAI_BASE_URL': 'https://native.example/v1',
    'CODEX_API_KEY': 'fixture-codex-config-key',
    'CODEX_ACCESS_TOKEN': 'fixture-codex-token',
    'CLAUDE_CODE_OAUTH_TOKEN': 'fixture-claude-token',
    'ANTHROPIC_API_KEY': 'fixture-claude-key',
    'GEMINI_API_KEY': 'fixture-gemini-key',
    'GOOGLE_APPLICATION_CREDENTIALS': '/fixture/google-application.json',
    'GOOGLE_GENAI_USE_VERTEXAI': 'true',
    'GOOGLE_CLOUD_PROJECT': 'fixture-project',
    'AGY_ADC_AUTH': '1',
}

ROUTES = """CODEX_PROVIDERS=primary,backup
CODEX_primary_API_KEY=fixture-primary
CODEX_primary_BASE_URL=https://primary.example/v1
CODEX_backup_API_KEY=fixture-backup
CODEX_backup_BASE_URL=https://backup.example/v1
"""

STUB = 'EXPECTED = '+repr(AUTH_FIXTURE)+'\n'+r'''
import json
import os
from pathlib import Path
import sys

args = sys.argv[1:]
kind = Path(sys.argv[0]).name
sid = '11111111-1111-4111-8111-111111111111'
work = Path.cwd()
role = None
if kind == 'agy':
    name = args[args.index('--agent')+1]
    role = (work/'.agents/agents'/f'{name}.md').read_text()
settings = ('HOME', 'CODEX_HOME', 'CLAUDE_CONFIG_DIR', 'ANTIGRAVITY_GEMINI_DIR',
            'DBUS_SESSION_BUS_ADDRESS', 'XDG_RUNTIME_DIR')
present = {key: os.environ[key] == value for key, value in EXPECTED.items() if key in os.environ}
forbidden = [key for key in os.environ if key.startswith(('RSTATION_WORKER_', 'RSTATION_PROVIDER_RELAY', 'BACKUP_'))
             and key != 'RSTATION_WORKER_LIVE_INPUT']
context = json.loads(args[args.index('--settings')+1]) if kind == 'agy' else None
with (work/'invocations.jsonl').open('a') as f:
    print(json.dumps(dict(args=args, kind=kind, role=role, env={k: os.environ.get(k) for k in settings},
                          forbidden=forbidden, auth=present, context=context)), file=f)

def emit(value):
    print(json.dumps(value), flush=True)

if kind == 'codex':
    if 'app-server' in args:
        for line in sys.stdin:
            req = json.loads(line)
            method = req['method']
            if 'id' not in req:
                continue
            with (work/'rpc.jsonl').open('a') as f:
                print(line.strip(), file=f)
            if method == 'initialize':
                emit(dict(id=req['id'], result={}))
            elif method in ('thread/start', 'thread/resume'):
                emit(dict(id=req['id'], result=dict(thread=dict(id=sid))))
            elif method == 'turn/start':
                emit(dict(id=req['id'], result=dict(turnId='turn')))
                emit(dict(method='turn/completed', params=dict(turn=dict(status='completed'))))
                break
    else:
        sys.stdin.read()
        emit(dict(type='thread.started', thread_id=sid))
        emit(dict(type='item.completed', item=dict(type='agent_message', text='Hello')))
        emit(dict(type='turn.completed'))
else:
    if '--input-format' in args:
        json.loads(sys.stdin.readline())
    if kind == 'claude':
        emit(dict(type='system', subtype='init', session_id=sid))
        emit(dict(type='result', result='Hello', session_id=sid, is_error=False))
    else:
        emit(dict(event='result', result=dict(status='SUCCESS', response='Hello', conversation_id=sid)))
'''


@pytest.fixture
def disposable(tmp_path):
    home = tmp_path/'login-home'
    home.mkdir()
    env = dict(HOME=str(home), PATH=os.defpath,
               CODEX_HOME=str(home/'codex-config'), CLAUDE_CONFIG_DIR=str(home/'claude-config'),
               ANTIGRAVITY_GEMINI_DIR=str(home/'gemini-config'), XDG_RUNTIME_DIR=str(tmp_path/'xdg'),
               DBUS_SESSION_BUS_ADDRESS='unix:path=/fixture/keyring',
               **AUTH_FIXTURE)
    files = {}
    for setting, config_name in [('CODEX_HOME', 'config.toml'), ('CLAUDE_CONFIG_DIR', 'settings.json'),
                                 ('ANTIGRAVITY_GEMINI_DIR', 'settings.json')]:
        folder = Path(env[setting])
        folder.mkdir()
        for name in [config_name, 'credentials.fixture']:
            path = folder/name
            path.write_bytes(b'disposable native setting\n')
            files[path] = path.read_bytes()
    for name, variable in BINARIES.values():
        path = tmp_path/name
        path.write_text('#!'+sys.executable+'\n'+STUB)
        path.chmod(0o755)
        env[variable] = str(path)
    yield env
    assert {p: p.read_bytes() for p in home.rglob('*') if p.is_file()} == files


def make_run(tmp_path, kinds, *args):
    flags = [arg for kind in BINARIES for arg in (f'--{kind}', str(int(kind in kinds)))]
    config = build_config(parser().parse_args(['start', 'example', '--name', 'run', *flags, *args]),
                          {'category': 'open_ended'})
    run = tmp_path/'run'
    for worker in config['workers']:
        (run/worker['name']/'.runtime').mkdir(parents=True)
    save(run/'run.json', config)
    return run, config


def finish(manager):
    deadline = time.monotonic()+5
    while manager.active_sessions and time.monotonic() < deadline:
        manager.poll_cli_jobs()
        time.sleep(.02)
    assert not manager.active_sessions


def records(work, name='invocations.jsonl'):
    return [json.loads(line) for line in (work/name).read_text().splitlines()]


def assert_native(invocations, env):
    assert len(invocations) == 2
    for call in invocations:
        assert not call['forbidden']
        family = 'gemini' if call['kind'] == 'agy' else call['kind']
        expected = set(AUTH_FIXTURE) & native_auth.FAMILY_SETTINGS[family] & env.keys()
        assert call['auth'] == dict.fromkeys(expected, True)
        assert call['env'] == {key: env[key] for key in call['env']}
        assert not any('gemini-api://' in arg or 'model_provider=' in arg for arg in call['args'])


@pytest.mark.parametrize('kind,model', [('codex', ''), ('claude', 'opus'), ('gemini', 'gemini-4-neon-xhigh')])
def test_researcher_launch_and_resume(tmp_path, disposable, monkeypatch, kind, model):
    flags = [f'--{kind}-model', model] if model else []
    run, config = make_run(tmp_path, {kind}, *flags, '--disable-web')
    name = kind+'_1'
    work = run/name
    monkeypatch.setattr(ResearchManager, '_relay_environment',
                        lambda *a: pytest.fail('Native launch opened an API relay'))
    # A successful seed turn establishes a native token. Restart through the
    # production live-input wrapper to exercise the persisted launch contract.
    manager = ResearchManager(run, config, disposable, probe=True)
    try:
        assert manager.launch_cli_job(name)
        finish(manager)
        assert manager.states[name]['token'] == NATIVE_ID
    finally:
        manager.close()
    (work/'.runtime/PAUSE').touch()
    manager = ResearchManager(run, config, disposable)
    try:
        assert not manager.launch_cli_job(name)
        (work/'.runtime/PAUSE').unlink()
        manager.states[name]['next'] = 0
        assert manager.launch_cli_job(name)
        finish(manager)
        state = manager.states[name]
        assert state['auth_mode'] == 'native'
        assert state['native_model'] == model
        assert state['token'] == NATIVE_ID
        assert not {'route_current', 'launch_route_id', 'route_failed_at'} & state.keys()
    finally:
        manager.close()
    calls = records(work)
    assert_native(calls, disposable)
    if model:
        assert all(c['args'][c['args'].index('--model')+1] == model for c in calls)
    if kind == 'codex':
        assert '--model' not in calls[0]['args']
        resumed = records(work, 'rpc.jsonl')[1]
        assert resumed['method'] == 'thread/resume'
        assert resumed['params']['threadId'] == NATIVE_ID
        assert 'model' not in resumed['params']
    elif kind == 'claude':
        assert '--bare' not in calls[0]['args']
        assert calls[1]['args'][calls[1]['args'].index('--resume')+1] == NATIVE_ID
        assert 'WebSearch' in calls[1]['args']
    else:
        assert all(c['context'] == {'contextWindow': '512K'} for c in calls)
        assert calls[1]['args'][calls[1]['args'].index('--conversation')+1] == NATIVE_ID
        assert 'run_command' in calls[1]['role'] and 'search_web' not in calls[1]['role']
        assert './council' in calls[1]['role'] and './coder' in calls[1]['role']
    assert not (work/'.home').exists()


@pytest.mark.parametrize('kind,parent', [('codex', 'claude_1'), ('claude', 'gemini_1'), ('gemini', 'codex_1')])
def test_council_native_followup(tmp_path, disposable, kind, parent):
    run, config = make_run(tmp_path, {parent.rsplit('_', 1)[0]})
    council.configure(run, parent, True, disposable, statement='Consultation', notify=False)
    store = council.Store(run)
    key = parent+':advice'
    for index in (1, 2):
        store.submit(parent, 'advice', f'Question {index}', family=kind if index == 1 else None)
        session = store.snapshot()['sessions'][key]
        job = CouncilJob(store, key, session, session['turns'][-1], config, disposable)
        try:
            assert job.launch_cli_job('turn')
            finish(job)
            assert job.state['status'] == 'complete'
            assert job.state['token'] == NATIVE_ID and job.state['auth_mode'] == 'native'
            assert job.relay is None
        finally:
            job.stop()
    calls = records(job.root/'workspace')
    assert_native(calls, disposable)
    assert all('--model' not in call['args'] for call in calls)
    assert NATIVE_ID in calls[-1]['args']
    if kind == 'codex':
        assert 'read-only' in calls[0]['args']
    elif kind == 'claude':
        assert 'Read,Glob,Grep' in calls[0]['args'] and '--bare' not in calls[0]['args']
    else:
        assert 'view_file' in calls[0]['role'] and 'run_command' not in calls[0]['role']
        assert all(c['context'] == {'contextWindow': '512K'} for c in calls)


def test_local_coder_native_followup(tmp_path, disposable):
    from common import pid_token
    run, config = make_run(tmp_path, {'gemini'}, '--coder-model', 'gpt-6.2-sol')
    name = 'gemini_1'
    coder.configure(run, name, True, disposable, notify=False)
    coder.start_service(run, disposable)
    store = coder.LocalStore(run, name)
    cached = read(store.root/'environment.json')
    assert cached['CODEX_HOME'] == disposable['CODEX_HOME']
    assert not set(AUTH_FIXTURE) & cached.keys()
    # The controller supplies original native inputs from memory even when the
    # originating researcher is using a different CLI.
    ctl = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)',
                            '_controller', str(run)], env=disposable)
    save(run/'controller.json', {'pid': ctl.pid, 'token': pid_token(ctl.pid)})
    try:
        for index in (1, 2):
            store.submit(name, 'task', f'Coding request {index}')
            coder.launch_task(run, name, 'task')
            deadline = time.monotonic()+5
            while time.monotonic() < deadline:
                turn = store.snapshot()['sessions'][name+':task']['turns'][-1]
                if turn.get('notified'):
                    break
                time.sleep(.025)
            assert turn['status'] == 'complete', turn
        calls = records(run/name)
        assert_native(calls, disposable)
        assert all(c['args'][c['args'].index('--model')+1] == 'gpt-6.2-sol' for c in calls)
        assert 'resume' in calls[1]['args'] and NATIVE_ID in calls[1]['args']
        for path in store.root.rglob('*'):
            if path.is_file():
                data = path.read_bytes()
                assert all(value.encode() not in data for key, value in AUTH_FIXTURE.items()
                           if key in native_auth.NATIVE_SECRET_INPUTS)
    finally:
        ctl.terminate()
        ctl.wait(timeout=5)


@pytest.mark.parametrize('contents', [None, '', '# comment\n', 'CODEX_PROVIDERS=\nCODEX_primary_API_KEY=""\n'])
def test_unconfigured_family_uses_native(tmp_path, contents):
    if contents is not None:
        (tmp_path/'providers.env').write_text(contents)
    assert providers.for_worker(tmp_path/'run', 'codex_1', 'codex') == []


@pytest.mark.parametrize('contents', [
    'CODEX_PROVIDERS=primary\n',
    'CODEX_primary_API_KEY=orphan\n',
    'CODEX_PROVIDERS=\nCODEX_RETIRED_PROVIDERS=primary\n',
    'CODEX_PROVIDERS primary\n',
    'CODEX_PROVIDERS=,\n',
    'CODEX_PROVIDERS=primary\nCODEX_primary_API_KEY=k\nCODEX_primary_BASE_URL=ftp://provider.example\n',
])
def test_explicit_broken_settings_cannot_start_native(tmp_path, contents):
    (tmp_path/'providers.env').write_text(contents)
    with pytest.raises(ValueError):
        providers.auth_mode(providers.for_worker(tmp_path/'run', 'codex_1', 'codex'))


def test_mixed_auth_api_rotation_and_removed_file_preserve_session(tmp_path, disposable):
    run, config = make_run(tmp_path, {'codex', 'claude'})
    route_file = tmp_path/'providers.env'
    route_file.write_text(ROUTES)
    manager = ResearchManager(run, config, disposable, probe=True)
    try:
        assert check_worker_auth(run, config['workers'][0], disposable) == 'api'
        assert check_worker_auth(run, config['workers'][1], disposable) == 'native'
        state = manager.states['codex_1']
        state.update(token=NATIVE_ID, auth_mode='api', launches=1, status='running',
                     launch_route_id='primary')
        failure = CliJobFailure('provider_unavailable', True, 'HTTP 503', NATIVE_ID)
        manager._schedule_cli_job_resume('codex_1', None, failure)
        assert state['route_current'] == 'backup'
        assert state['token'] == NATIVE_ID and state['auth_mode'] == 'api'
        state['next'] = 0
        route_file.unlink()
        assert not manager.launch_cli_job('codex_1')
        assert state['token'] == NATIVE_ID and state['auth_mode'] == 'api' and state['launches'] == 1
        assert not (run/'codex_1/invocations.jsonl').exists()
        assert manager.launch_cli_job('claude_1')
        finish(manager)
        assert manager.states['claude_1']['auth_mode'] == 'native'
    finally:
        manager.close()


def test_supervisor_creation_selects_native_codex(tmp_path, disposable, monkeypatch):
    import launcher
    run, _ = make_run(tmp_path, {'gemini'})
    monkeypatch.setenv('RSTATION_AGENT_DATA', str(tmp_path))
    monkeypatch.setattr(launcher, 'prepare_workspaces',
                        lambda path, config: (path/'supervisor/.runtime').mkdir(parents=True))
    monkeypatch.setattr(launcher, 'start_controller', lambda *args: None)
    clean = {key: value for key, value in disposable.items() if key != 'CODEX_API_KEY'}
    create_group('example', [run.name+':gemini_1'], clean, check=False, invitations={})
    supervisor = tmp_path/'example_supervisor'
    config = read(supervisor/'run.json')
    assert config['workers'][0]['auth_mode'] == 'native'
    manager = ResearchManager(supervisor, config, disposable, probe=True)
    try:
        for _ in range(2):
            manager.states['supervisor']['next'] = 0
            assert manager.launch_cli_job('supervisor')
            finish(manager)
        assert manager.states['supervisor']['token'] == NATIVE_ID
        calls = records(supervisor/'supervisor')
        assert_native(calls, disposable)
        assert 'resume' in calls[-1]['args']
    finally:
        manager.close()


@pytest.mark.parametrize('capability', ['coder', 'council'])
def test_saved_api_helper_rejects_removed_provider_file(tmp_path, disposable, capability):
    run, config = make_run(tmp_path, {'claude'})
    route_file = tmp_path/'providers.env'
    route_file.write_text(ROUTES)
    module, job_type = ((coder, CoderJob) if capability == 'coder' else (council, CouncilJob))
    options = {} if capability == 'coder' else {'models': {'codex': ['gpt-6.2-sol']}, 'statement': 'Task'}
    module.configure(run, 'claude_1', True, disposable, notify=False, **options)
    store = module.Store(run)
    store.submit('claude_1', 'saved', 'Task', family='codex')
    session = store.snapshot()['sessions']['claude_1:saved']
    assert session['auth_mode'] == 'api'
    route_file.unlink()
    job = job_type(store, 'claude_1:saved', session, session['turns'][0], config, disposable)
    try:
        assert not job.launch_cli_job('turn')
        assert job.state['status'] == 'failed'
        assert job.state['launches'] == 0 and job.relay is None
    finally:
        job.stop()


def test_native_session_retries_without_switching_to_new_api_route(tmp_path, disposable):
    run, config = make_run(tmp_path, {'codex'})
    name = 'codex_1'
    manager = ResearchManager(run, config, disposable, probe=True)
    try:
        assert manager.launch_cli_job(name)
        finish(manager)
        state = manager.states[name]
        failure = CliJobFailure('provider_unavailable', True, 'HTTP 503', NATIVE_ID)
        manager._schedule_cli_job_resume(name, None, failure)
        assert state['token'] == NATIVE_ID and state['status'] == 'retrying'
        assert not {'route_order', 'route_current', 'route_failed_at'} & state.keys()
        (tmp_path/'providers.env').write_text(ROUTES)
        state['next'] = 0
        assert not manager.launch_cli_job(name)
        assert state['launches'] == 1 and state['auth_mode'] == 'native'
    finally:
        manager.close()


def test_api_relay_snapshot_rotation_and_removal(tmp_path):
    from provider_relay import ProviderRelay
    run = tmp_path/'run'
    route_file = tmp_path/'providers.env'
    route_file.write_text(ROUTES)
    relay = ProviderRelay(run, 'codex_1', 'codex', {}, 'example-model')
    first = relay.snapshot()
    assert first.provider.name == 'primary'
    relay.failed(first)
    assert relay.snapshot().provider.name == 'backup'
    route_file.unlink()
    with pytest.raises(ValueError, match='No provider configured'):
        relay.snapshot()


def test_saved_default_model_is_pinned_when_native_cli_reports_it(tmp_path, disposable):
    run, config = make_run(tmp_path, {'claude'})
    binary = Path(disposable['CLAUDE_BIN_PATH'])
    binary.write_text(binary.read_text().replace("subtype='init', session_id=sid",
                                                 "subtype='init', session_id=sid, model='fixture-model'"))
    name = 'claude_1'
    for _ in range(2):
        manager = ResearchManager(run, config, disposable, probe=True)
        try:
            manager.states[name]['next'] = 0
            assert manager.launch_cli_job(name)
            finish(manager)
            assert manager.states[name]['native_model'] == 'fixture-model'
        finally:
            manager.close()
    calls = records(run/name)
    assert '--model' not in calls[0]['args']
    assert calls[1]['args'][calls[1]['args'].index('--model')+1] == 'fixture-model'
    assert NATIVE_ID in calls[1]['args']


def test_native_council_watcher_retains_login_and_resume(tmp_path, disposable):
    from common import alive
    run, _ = make_run(tmp_path, {'codex'})
    council.configure(run, 'codex_1', True, disposable, statement='Read-only advice', notify=False)
    store = council.Store(run)
    council.start_service(run, disposable)
    try:
        for index in (1, 2):
            store.submit('codex_1', 'watcher', f'Question {index}',
                         family='gemini' if index == 1 else None)
            deadline = time.monotonic()+5
            while time.monotonic() < deadline:
                turn = store.snapshot()['sessions']['codex_1:watcher']['turns'][-1]
                if turn.get('notified'):
                    break
                time.sleep(.025)
            assert turn['status'] == 'complete', turn
        calls = records(store.root/'codex_1/watcher/workspace')
        assert_native(calls, disposable)
        assert NATIVE_ID in calls[-1]['args']
    finally:
        (run/'STOP').touch()
        ctl = read(store.root/'controller.json', {})
        deadline = time.monotonic()+5
        while alive(ctl.get('pid'), ctl.get('token')) and time.monotonic() < deadline:
            time.sleep(.05)
        assert not alive(ctl.get('pid'), ctl.get('token'))


def test_native_and_api_preflight_pins_mode(tmp_path, disposable, monkeypatch):
    import launcher
    run, config = make_run(tmp_path, {'codex', 'claude', 'gemini'})
    (run/'run.json').unlink()  # Preflight precedes the first saved configuration.
    (tmp_path/'providers.env').write_text(ROUTES)
    monkeypatch.setattr(launcher, 'check_machine', lambda *a: None)
    launcher.preflight(config, disposable, run)
    assert [w['auth_mode'] for w in config['workers']] == ['api', 'native', 'native']
    save(run/'run.json', config)
    (tmp_path/'providers.env').unlink()
    with pytest.raises(ValueError, match='Saved api authentication'):
        launcher.preflight(config, disposable, run)


@pytest.mark.skipif(os.geteuid() == 0, reason='Root is exempt from retained startup profiles.')
def test_native_credentials_remain_in_memory_across_startup(tmp_path, disposable):
    run = tmp_path/'run'
    run.mkdir(mode=0o700)
    supplied = {**disposable, 'GOOGLE_OAUTH_ACCESS_TOKEN': 'fixture-google-token',
                'CLOUDSDK_AUTH_ACCESS_TOKEN': 'fixture-cloud-token'}
    original = startup_environment.from_shell(supplied)
    assert all(original[key] == value for key, value in AUTH_FIXTURE.items())
    assert not any('RSTATION_WORKER_' in key for key in original)
    retained = startup_environment.retain(run, original)
    saved = read(run/startup_environment.FILE)['environment']
    assert not native_auth.NATIVE_SECRET_INPUTS & saved.keys()
    assert retained['CLAUDE_CODE_OAUTH_TOKEN'] == supplied['CLAUDE_CODE_OAUTH_TOKEN']
    restored = startup_environment.runtime(run, lambda: original)
    assert all(restored[key] == value for key, value in AUTH_FIXTURE.items())
    assert restored['GOOGLE_OAUTH_ACCESS_TOKEN'] == supplied['GOOGLE_OAUTH_ACCESS_TOKEN']
    assert restored['CLOUDSDK_AUTH_ACCESS_TOKEN'] == supplied['CLOUDSDK_AUTH_ACCESS_TOKEN']


def test_native_auth_environment_does_not_forward_pool_credentials(disposable):
    inputs = {**disposable, 'RSTATION_PROVIDER_RELAY': '1',
              'RSTATION_WORKER_CODEX_API_KEY': 'relay-only', 'BACKUP_CODEX_API_KEY': 'backup-only'}
    clean = native_auth.environment(inputs, 'codex')
    assert not native_auth.NATIVE_INPUTS & clean.keys()
    assert not any(key.startswith(('RSTATION_WORKER_', 'RSTATION_PROVIDER_RELAY', 'BACKUP_')) for key in clean)


def test_saved_native_auth_does_not_fall_back_when_inputs_are_removed(tmp_path, disposable):
    run, config = make_run(tmp_path, {'claude'})
    name = 'claude_1'
    manager = ResearchManager(run, config, disposable, probe=True)
    try:
        assert manager.launch_cli_job(name)
        finish(manager)
    finally:
        manager.close()
    without_token = {key: value for key, value in disposable.items() if key != 'CLAUDE_CODE_OAUTH_TOKEN'}
    manager = ResearchManager(run, config, without_token, probe=True)
    try:
        manager.states[name]['next'] = 0
        assert not manager.launch_cli_job(name)
        assert manager.states[name]['token'] == NATIVE_ID
        assert manager.states[name]['launches'] == 1
    finally:
        manager.close()


def test_native_gemini_budget_preserved_on_resume(tmp_path, disposable):
    run, config = make_run(tmp_path, {'gemini'}, '--gemini-context-tokens', '750000')
    name = 'gemini_1'
    work = run/name
    for requested in (750000, 300000):
        config['gemini_context_tokens'] = requested
        save(run/'run.json', config)
        manager = ResearchManager(run, config, disposable, probe=True)
        try:
            manager.states[name]['next'] = 0
            assert manager.launch_cli_job(name)
            finish(manager)
            state = manager.states[name]
            assert state['native_context_tokens'] == 900000
            assert state['token'] == NATIVE_ID
        finally:
            manager.close()
    calls = records(work)
    assert all(c['context'] == {'contextWindow': '900K'} for c in calls)
    assert all('--model' not in c['args'] for c in calls)
    assert not (work/'.home').exists()


@pytest.mark.parametrize('budget', [299999, 900001])
def test_native_gemini_rejects_unsupported_context(tmp_path, disposable, budget):
    run, config = make_run(tmp_path, {'gemini'})
    config['gemini_context_tokens'] = budget
    save(run/'run.json', config)
    manager = ResearchManager(run, config, disposable, probe=True)
    try:
        assert not manager.launch_cli_job('gemini_1')
        assert manager.states['gemini_1']['launches'] == 0
    finally:
        manager.close()


def test_legacy_provider_inventory_and_order_compatibility(tmp_path):
    from provider_editor import edit
    path = tmp_path/'providers.env'
    path.write_text('CODEX_PROVIDERS=primary,\nCODEX_primary_API_KEY=fixture\n'
                    'CODEX_primary_BASE_URL=https://user:fixture@provider.example/v1?key=fixture#legacy\n'
                    'CODEX_primary_HTTPS_PROXY=socks5://proxy.example\n'
                    'CODEX_unused_setting=legacy\n')
    run = tmp_path/'run'
    assert providers.load(path)['codex'][0].name == 'primary'
    assert providers.auth_mode(providers.for_worker(run, 'codex_1', 'codex')) == 'api'
    # Fix the legacy URL before editing (the established editor validates
    # actively changed values). Retired definitions remain inventory entries.
    path.write_text(ROUTES)
    edit(tmp_path, None, {'family': 'codex', 'set': [
        {'name': 'primary', 'enabled': False}, {'name': 'backup', 'enabled': False}], 'order': []})
    assert providers.load(path) == {}
    assert 'No providers configured' in providers.refresh(path)
    with pytest.raises(ValueError, match='explicitly disabled'):
        providers.auth_mode(providers.for_worker(run, 'codex_1', 'codex'))
    edit(tmp_path, None, {'family': 'codex', 'set': [{'name': 'primary', 'enabled': True}], 'order': ['primary']})
    assert providers.load(path)['codex'][0].name == 'primary'


def test_native_auth_module_changes_runtime_revision(tmp_path, monkeypatch):
    import controller_guard
    source = tmp_path/'src'
    source.mkdir()
    (tmp_path/'main.py').write_text('fixture')
    # No source copy or credential reads are necessary to exercise the hash.
    original = Path.read_bytes
    def read_bytes(path):
        if path.parent == source and path.name != 'native_auth.py':
            return b'fixture'
        return original(path)
    monkeypatch.setattr(Path, 'read_bytes', read_bytes)
    monkeypatch.setattr(controller_guard, 'ROOT', tmp_path)
    monkeypatch.setattr(controller_guard, 'SOURCE', source)
    path = source/'native_auth.py'
    path.write_text('first')
    first = controller_guard.code_revision()
    path.write_text('second')
    assert controller_guard.code_revision() != first


def test_legacy_url_parser_never_turns_an_explicit_route_into_native(tmp_path):
    path = tmp_path/'providers.env'
    path.write_text('CODEX_PROVIDERS=primary\nCODEX_primary_API_KEY=fixture\nCODEX_primary_BASE_URL=https://\n')
    # Preserve the legacy inventory/parser acceptance. A later invalid
    # endpoint request remains an explicit API failure.
    assert providers.load(path)['codex'][0].base_url == 'https://'
    assert providers.auth_mode(providers.for_worker(tmp_path/'run', 'codex_1', 'codex')) == 'api'
