import json
import os
import pwd
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import common
from antigravity import model_selector
from main import parser, build_config
from recovery import ResearchManager
from station.workers.job_manager import CliJobLaunchDecision
from test_council import fake_cli, setup_run


NATIVE_SETTINGS = {
    'codex': ('CODEX_BIN_PATH', 'CODEX_API_KEY', 'CODEX_BASE_URL'),
    'claude': ('CLAUDE_BIN_PATH', 'ANTHROPIC_API_KEY', 'ANTHROPIC_BASE_URL'),
    'gemini': ('ANTIGRAVITY_BIN_PATH', 'GEMINI_API_KEY', 'GOOGLE_GEMINI_BASE_URL'),
}
PRIMARY_URL = 'https://primary.example/v1'
BACKUP_URL = 'https://backup.example/v1'


def edit_providers(data, kind, entries, *, account=None, order=None):
    command = [sys.executable, str(ROOT/'main.py'), 'providers', 'edit']
    if account is not None:
        command.extend(['--account', account])
    payload = {'family': kind, 'set': entries}
    if order is not None:
        payload['order'] = order
    result = subprocess.run(command, env={**os.environ, 'RSTATION_AGENT_DATA': str(data)},
                            input=json.dumps(payload), capture_output=True, text=True,
                            check=True, timeout=15)
    return json.loads(result.stdout)


def provider(name, key, address):
    return {'name': name, 'api_key': key, 'base_url': address}


def research_manager(data, kind, env):
    run = data/'run'
    args = parser().parse_args(['start', 'example_problem', '--name', 'test_run', '--no-council',
                               *[option for family in NATIVE_SETTINGS
                                 for option in ('--'+family, str(int(kind == family)))]])
    config = build_config(args, {'category': 'open_ended'})
    return ResearchManager(run, config, {**env, NATIVE_SETTINGS[kind][0]: fake_cli(data, kind)}, probe=True)


def launch_spec(manager, name):
    decision = CliJobLaunchDecision('fresh', 1, 0, None, 0)
    claimed = manager._claim_cli_job_launch(name, 'launch_000001', decision)
    assert claimed is not None
    spec = manager._build_cli_job_launch_spec(name, 'launch_000001', decision, claimed)
    return spec, decision


def test_recommended_roster_and_helpers():
    args = parser().parse_args(['start', 'example_problem'])
    config = build_config(args, {'category': 'open_ended'})
    assert [(w['kind'], w['name']) for w in config['workers']] == [('codex', 'codex_1'), ('claude', 'claude_1'), ('gemini', 'gemini_1')]
    assert config['url'] == 'https://rstation.ai'
    assert config['coder'] and config['council'] and not args.supervisor


@pytest.mark.parametrize('kind', ['codex', 'claude', 'gemini'])
def test_public_primary_and_backup_settings(tmp_path, kind):
    listing = edit_providers(tmp_path, kind, [provider('primary', 'primary-test', PRIMARY_URL),
                                              provider('backup', 'backup-test', PRIMARY_URL)])
    family = next(row for row in listing['families'] if row['family'] == kind)
    assert [row['name'] for row in family['providers'] if row['enabled']] == ['primary', 'backup']
    manager = research_manager(tmp_path, kind, {'PATH': os.environ['PATH']})
    name = kind+'_1'
    _, key, address = NATIVE_SETTINGS[kind]
    try:
        assert [(route.api_key, route.base_url) for route in manager.provider_pool(name)] == [
            ('primary-test', PRIMARY_URL), ('backup-test', PRIMARY_URL),
        ]
        spec, decision = launch_spec(manager, name)
        assert (spec.env[key], spec.env[address]) == ('primary-test', PRIMARY_URL)
        work = manager.run/name
        assert Path(spec.workspace_root) == work
        assert spec.env['HOME'] == str(work/'.home')
        assert spec.env['CODEX_HOME'] == str(work/'.codex')
        assert spec.env['CLAUDE_CONFIG_DIR'] == str(work/'.claude')
        assert spec.model_name == manager.worker(name)['model']
        prepared = manager._prepare_cli_job_launch(spec, decision, manager._get_cli_job_backend)
        selected_model = prepared.command[prepared.command.index('--model')+1]
        assert selected_model == (model_selector(spec.model_name) if kind == 'gemini' else spec.model_name)

        edit_providers(tmp_path, kind, [{'name': 'backup', 'base_url': BACKUP_URL}], order=['backup', 'primary'])
        spec, _ = launch_spec(manager, name)
        assert (spec.env[key], spec.env[address]) == ('backup-test', BACKUP_URL)
        assert [route.name for route in manager.provider_pool(name)] == ['backup', 'primary']
    finally:
        manager.close()


@pytest.mark.parametrize('exported', ['CODEX_API_KEY', 'RSTATION_WORKER_CODEX_API_KEY'])
def test_exported_settings_override_dotenv(tmp_path, monkeypatch, exported):
    monkeypatch.setattr(common, 'ROOT', tmp_path)
    monkeypatch.delenv('RSTATION_MANAGED_ENVIRONMENT', raising=False)
    (tmp_path/'.env').write_text(f'{exported}=dotenv-decoy\nCODEX_BASE_URL={BACKUP_URL}\nLANG=file-locale\n')
    monkeypatch.setenv(exported, 'shell-decoy')
    monkeypatch.setenv('LANG', 'shell-locale')
    own = pwd.getpwuid(os.geteuid()).pw_name
    other = 'fixture_other' if own != 'fixture_other' else 'fixture_peer'
    (tmp_path/'providers.env').write_text(
        f'CODEX_PROVIDERS=primary\nCODEX_primary_API_KEY=shared-test\nCODEX_primary_BASE_URL={BACKUP_URL}\n')
    for account, key in ((own, 'account-test'), (other, 'other-test')):
        listing = edit_providers(tmp_path, 'codex', [provider('primary', key, PRIMARY_URL)], account=account)
        assert listing['account'] == account
    other_file = tmp_path/f'providers.{other}.env'
    other_contents = other_file.read_text()
    env = common.safe_environment()
    manager = research_manager(tmp_path, 'codex', env)
    try:
        spec, _ = launch_spec(manager, 'codex_1')
        assert (spec.env['CODEX_API_KEY'], spec.env['CODEX_BASE_URL']) == ('account-test', PRIMARY_URL)
        assert spec.env['LANG'] == 'shell-locale'

        monkeypatch.setenv(exported, '')
        manager.env = common.safe_environment()
        assert manager.env[exported] == ''
        edit_providers(tmp_path, 'codex', [{'name': 'primary', 'api_key': 'account-updated'}], account=own)
        spec, _ = launch_spec(manager, 'codex_1')
        assert spec.env['CODEX_API_KEY'] == 'account-updated'
        assert other_file.read_text() == other_contents

        account_file = tmp_path/f'providers.{own}.env'
        account_file.write_text(f'CODEX_PROVIDERS=primary\nCODEX_primary_BASE_URL={PRIMARY_URL}\n')
        monkeypatch.setenv(exported, 'shell-decoy')
        manager.env = common.safe_environment()
        with pytest.raises(ValueError, match='CODEX_primary_API_KEY'):
            manager.provider_pool('codex_1')
        account_file.unlink()
        spec, _ = launch_spec(manager, 'codex_1')
        assert (spec.env['CODEX_API_KEY'], spec.env['CODEX_BASE_URL']) == ('shared-test', BACKUP_URL)
    finally:
        manager.close()


def test_council_uses_only_configured_families(tmp_path):
    from common import save
    from council import configure, Store

    run, config, env = setup_run(tmp_path, families=('codex', 'claude'))
    config['workers'] = [w for w in config['workers'] if w['kind'] != 'gemini']
    save(run/'run.json', config)
    env = {key: value for key, value in env.items() if not key.startswith('RSTATION_WORKER_')}
    env['RSTATION_WORKER_GEMINI_API_KEY'] = 'unconfigured-decoy'
    configure(run, 'all', True, env, statement='Research task', notify=False)
    policy = Store(run).policy()
    assert set(policy['models']) == {'codex', 'claude'}
    assert policy['enabled'] == ['claude_1', 'codex_1']


@pytest.mark.parametrize('capability', ['council', 'coder'])
def test_helper_provider_edit_applies_to_next_request_in_same_process(tmp_path, capability):
    from common import read
    from test_council import drain, turn
    from test_provider_relay import api

    run, _, env = setup_run(tmp_path)
    worker = 'claude_1'
    own = pwd.getpwuid(os.geteuid()).pw_name
    old_calls, new_calls, shared_calls = [], [], []
    release = threading.Event()
    with api(old_calls, payload=b'old response', release=release) as old, \
         api(new_calls, payload=b'new response') as new, api(shared_calls) as shared:
        edit_providers(tmp_path, 'codex', [provider('primary', 'shared-decoy', shared)])
        edit_providers(tmp_path, 'codex', [provider('primary', 'primary-decoy', shared),
                                           provider('helper', 'old-test-key', old+'/old')],
                       account=own)
        (run/worker/'providers.env').write_text('CODEX_PROVIDERS=helper\n')
        if capability == 'council':
            from council import Store, configure
            from council_service import Engine
            configure(run, worker, True, env, statement='Research task', notify=False)
            advise = {'family': 'codex'}
        else:
            from coder import LocalStore, configure, start_service, launch_task
            configure(run, worker, True, env, notify=False)
            start_service(run, {**env, 'RSTATION_WORKER_CODEX_API_KEY': 'legacy-decoy'})
            store = LocalStore(run, worker)
            assert 'RSTATION_WORKER_CODEX_API_KEY' not in read(store.root/'environment.json')
            advise = {}
        if capability == 'council':
            store = Store(run)
        store.submit(worker,'edit','Read the model response.',**advise)
        key = worker+':edit'
        home = store.root/worker/'edit'
        home.mkdir(parents=True)
        (home/'exercise-relay').write_text('2')
        engine = None
        try:
            if capability == 'council':
                engine = Engine(run,env)
            else:
                launch_task(run,worker,'edit')
            def tick():
                if engine is not None:
                    engine.tick()
            deadline = time.monotonic()+8
            while (not old_calls or not read(home/'native.json', {}).get('pid')) and time.monotonic()<deadline:
                tick()
                release.wait(.02)
            assert [path for path, _ in old_calls] == ['/old/model']
            native_pid = read(home/'native.json')['pid']
            assert old_calls[0][1]['Authorization'] == 'Bearer old-test-key'
            edit_providers(tmp_path, 'codex',
                           [{'name':'primary','base_url':new+'/new','api_key':'new-test-key'}],
                           account=own, order=['primary','helper'])
            release.set()
            if engine is not None:
                drain(engine,lambda:turn(store,key)['status']=='complete')
            else:
                deadline = time.monotonic()+8
                while turn(store,key)['status'] not in {'complete','failed'} and time.monotonic()<deadline:
                    time.sleep(.02)
                assert turn(store,key)['status']=='complete'
            assert [
                ((home/f'reply-{i}').read_text(), int((home/f'pid-{i}').read_text()))
                for i in range(2)
            ] == [('old response', native_pid), ('new response', native_pid)]
            assert [path for path, _ in new_calls] == ['/new/model']
            assert new_calls[0][1]['Authorization'] == 'Bearer new-test-key'
            assert shared_calls == []
            call = read(home/'calls.json')[0]
            assert call['key'] not in {'old-test-key','new-test-key','shared-decoy','legacy-decoy'}
            assert 'UNRELATED_SECRET' not in call['env']
            assert read(home/'native.json')['token'] == 'native-session'
        finally:
            release.set()
            if engine is not None:
                engine.close()
