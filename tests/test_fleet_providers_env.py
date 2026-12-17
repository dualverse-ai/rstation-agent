import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import pytest

from fleet_collect import collect, configured_pool, pool_fingerprint
from fleet_dashboard import Store


REPO = Path(__file__).resolve().parents[1]
SECRETS = ('dummy-api-key', 'dummy-user', 'dummy-url-password', 'dummy-url-path',
           'dummy-url-query', 'dummy-url-fragment', 'dummy-proxy-password',
           'dummy-legacy-key', 'proxy.example', ':9443')


def write_worker(root, family, name, state, *, data_root=None):
    run = (root / 'agent_data' if data_root is None else data_root) / name
    runtime = run / name / '.runtime'
    runtime.mkdir(parents=True, exist_ok=True)
    (run / 'run.json').write_text(json.dumps({
        'workers': [{'name': name, 'kind': family, 'model': 'fixture-model'}],
    }))
    (runtime / 'state.json').write_text(json.dumps(state))
    return runtime


def definition(family, name, hostname):
    prefix = f'{family}_{name}_'
    return (
        f'{prefix}API_KEY = "dummy-api-key#literal"\n'
        f"{prefix}BASE_URL='https://dummy-user:dummy-url-password@{hostname}:9443/"
        "dummy-url-path?q=dummy-url-query#dummy-url-fragment'\n"
        f'{prefix}HTTPS_PROXY=https://example:dummy-proxy-password@proxy.example\n'
    )


def cli_fixture(tmp_path, hosts):
    # Execute the exact checked-out entry point with disposable site settings.
    app = tmp_path / 'app'
    app.mkdir()
    source = app / 'src'
    source.mkdir()
    for filename in ('fleet_dashboard.py', 'fleet_collect.py', 'oauth_quotas.py', 'site_config.py', 'common.py'):
        shutil.copyfile(REPO / 'src' / filename, source / filename)
    shutil.copyfile(REPO / 'fleet_dashboard.py', app / 'fleet_dashboard.py')
    (app / 'site.local.json').write_text('{}')
    config = tmp_path / 'fleet.json'
    config.write_text(json.dumps({'hosts': hosts}))
    transport = tmp_path / 'ssh'
    transport.write_text(f'#!{sys.executable}\n' + '''
import json
from pathlib import Path
import shlex
import subprocess
import sys

flags, host, command = sys.argv[1:5], sys.argv[5], sys.argv[6]
assert flags == ['-o', 'BatchMode=yes', '-o', 'ConnectTimeout=15']
assert len(sys.argv) == 7
fixture = Path(__file__).parent
roots = json.loads((fixture / 'fleet.json').read_text())['hosts'][host]
args = shlex.split(command)
assert args[:4] == ['python3', '-', '--host', host]
if any(isinstance(root, dict) for root in roots):
    assert len(args) == 6 and args[4] == '--roots-json'
    assert json.loads(args[5]) == roots
else:
    assert args[4:] == roots
if (fixture / (host + '.offline')).exists():
    sys.exit(1)
result = subprocess.run([sys.executable, *args[1:]],
                        input=sys.stdin.buffer.read(), capture_output=True, check=True)
(fixture / (host + '.json')).write_bytes(result.stdout)
sys.stdout.buffer.write(result.stdout)
''')
    transport.chmod(0o755)
    environment = {key: value for key, value in os.environ.items() if key != 'PYTHONPATH'}
    environment['PATH'] = str(tmp_path)
    return [sys.executable, str(app / 'fleet_dashboard.py'), '--config', str(config),
            '--data', str(tmp_path / 'data'), '--once'], environment


def run_once(command, env):
    cli = subprocess.run(command, env=env, cwd=REPO, capture_output=True, text=True,
                         check=True, timeout=30)
    assert all(secret not in cli.stdout + cli.stderr for secret in SECRETS)
    return json.loads(cli.stdout)


def render_snapshot(snapshot):
    page = subprocess.run(['node', 'tests/test_fleet_ui.js', '--snapshot'],
                          input=json.dumps(snapshot), cwd=REPO, capture_output=True,
                          check=True, text=True, timeout=15)
    return json.loads(page.stdout)


@pytest.mark.parametrize('order', [
    ('UK_Ikun', 'HAPI', '4Router'),
    ('4Router', 'UK_Ikun', 'HAPI'),
])
def test_providers_env_once_and_renderer(tmp_path, order):
    named = tmp_path / 'first installation'
    legacy = tmp_path / 'legacy installation'
    other = tmp_path / 'second installation'
    for root in (named, legacy, other):
        (root / 'agent_data').mkdir(parents=True)
        (root / 'main.py').touch()
    now = time.time()
    write_worker(named, 'gemini', 'with_launch', {
        'status': 'blocked', 'started': now - 60, 'last_response': now - 10,
        'route_current': '4Router', 'launch_route_id': 'UK_Ikun',
    })
    write_worker(named, 'gemini', 'without_launch', {
        'status': 'blocked', 'started': now - 60, 'last_response': now - 5,
        'route_current': 'HAPI',
    })
    legacy_env = {'RSTATION_WORKER_CODEX_API_KEY': 'dummy-legacy-key',
                  'RSTATION_WORKER_CODEX_BASE_URL': 'https://legacy.example/v1'}
    (legacy / '.env').write_text(''.join(f'{key}={value}\n' for key, value in legacy_env.items()))
    write_worker(legacy, 'codex', 'legacy_worker', {
        'status': 'blocked', 'route_index': 0,
        'providers': {'pool_sha256': pool_fingerprint(configured_pool(legacy_env, 'codex'))},
    })
    (legacy / 'providers.env').write_text('CODEX_PROVIDERS=Decoy\n' +
                                          definition('CODEX', 'Decoy', 'decoy.example'))
    named_file = named / 'agent_data' / 'providers.env'
    named_file.write_text(
        "  # GEMINI_PROVIDERS=comment_only\n"
        "GEMINI_blank_API_KEY=''\nGEMINI_blank_BASE_URL=\n"
        + 'GEMINI_PROVIDERS = "' + ', '.join(order) + '"\n'
        + ''.join(definition('GEMINI', name, f'{name.lower().replace("_", "-")}.example')
                  for name in ('RightCode_a', 'HAPI', 'UK_Ikun', 'RightCode_b', '4Router'))
        + 'CODEX_PROVIDERS=HAPI\n' + definition('CODEX', 'HAPI', 'codex.example')
    )
    (other / 'agent_data' / 'providers.env').write_text(
        definition('GEMINI', 'HAPI', 'second-hapi.example')
        + 'CLAUDE_PROVIDERS=Example, MissingKey\n'
        + definition('CLAUDE', 'Example', 'claude.example')
        + 'CLAUDE_MissingKey_BASE_URL=https://missing.example\n'
    )
    command, env = cli_fixture(tmp_path, {
        'fleet-a.example': [str(named), str(legacy), str(tmp_path / 'unavailable')],
        'fleet-b.example': [str(other)],
    })
    snapshot = run_once(command, env)
    for name in ('a', 'b'):
        raw = (tmp_path / f'fleet-{name}.example.json').read_text()
        assert all(secret not in raw for secret in SECRETS)
        collected = json.loads(raw)
        for metadata in (collected['provider_keys'], collected['provider_inventory']):
            assert str(tmp_path) not in json.dumps(metadata)
    assert [(entry['host'], entry['status']) for entry in snapshot['provider_inventory']] == [
        ('fleet-a.example', 'named'), ('fleet-a.example', 'missing'),
        ('fleet-a.example', 'root_unavailable'), ('fleet-b.example', 'named'),
    ]
    workers = {worker['worker']: worker for worker in snapshot['workers']}
    keys = {key['id']: key for key in snapshot['provider_keys']}
    assert workers['with_launch']['provider_key_id'] == 'named:gemini:UK_Ikun'
    assert workers['without_launch']['provider_key_id'] is None
    assert workers['legacy_worker']['provider_key_id'] in keys
    assert keys['named:gemini:UK_Ikun']['recent_successes'] == 1
    assert keys['named:gemini:4Router']['workers'] == 0
    assert keys['named:gemini:HAPI']['hosts'] == ['fleet-a.example', 'fleet-b.example']
    assert keys['named:gemini:HAPI']['endpoint'] == 'hapi.example'
    assert keys['named:gemini:HAPI']['enabled'] is True
    assert keys['named:claude:MissingKey']['available'] is False
    assert keys['named:codex:HAPI']['endpoint'] == 'codex.example'

    rendered = render_snapshot(snapshot)
    gemini = [route for route in rendered['routes'] if route['id'].startswith('named:gemini:')]
    assert [route['name'] for route in gemini] == [
        *(name.replace('_', ' ') for name in order), 'RightCode a', 'RightCode b',
    ]
    assert [route['now'] for route in gemini[-2:]] == ['Disabled', 'Disabled']
    assert next(route for route in gemini if route['name'] == '4Router')['workers'] == 0
    assert rendered['activeWorkers'] == 3
    assert rendered['hasProviderCoverage'] is False

    # A per-root read error and a failed whole host leave earlier rows visible.
    named_file.write_bytes(b'\xffdummy-api-key')
    (tmp_path / 'fleet-b.example.offline').touch()
    failed = run_once(command, env)
    coverage = {(entry['host'], entry['root']): entry for entry in failed['provider_inventory']}
    assert coverage['fleet-a.example', 1]['status'] == 'read_error'
    assert coverage['fleet-b.example', 1]['stale'] is True
    stale = {key['id']: key for key in failed['provider_keys']}
    assert stale['named:gemini:UK_Ikun']['stale'] is True
    assert stale['named:gemini:RightCode_a']['enabled'] is None
    assert {worker['id'] for worker in failed['workers']} == {worker['id'] for worker in workers.values()}
    assert render_snapshot(failed)['hasProviderCoverage'] is False


def test_once_keeps_separate_agent_data_roots_on_the_same_host(tmp_path):
    launcher = tmp_path / 'shared launcher'
    launcher.mkdir()
    (launcher / 'main.py').touch()
    (launcher / 'providers.env').write_text('GEMINI_PROVIDERS=Decoy\n' +
                                            definition('GEMINI', 'Decoy', 'decoy.example'))
    roots = []
    for route in ('First', 'Second'):
        data_root = tmp_path / f'{route} data'
        write_worker(launcher, 'gemini', 'same_worker', {
            'status': 'blocked', 'launch_route_id': route,
        }, data_root=data_root)
        (data_root / 'providers.env').write_text(f'GEMINI_PROVIDERS={route}\n' +
                                                 definition('GEMINI', route, f'{route.lower()}.example'))
        roots.append({'root': str(launcher), 'agent_data': str(data_root)})

    host = 'fleet-a.example'
    command, env = cli_fixture(tmp_path, {host: roots})
    snapshot = run_once(command, env)
    assert [(item['root'], item['status']) for item in snapshot['provider_inventory']] == [
        (1, 'named'), (2, 'named'),
    ]
    workers = snapshot['workers']
    assert len({worker['id'] for worker in workers}) == 2
    assert {worker['provider_key_id'] for worker in workers} == {
        'named:gemini:First', 'named:gemini:Second',
    }
    assert {(key['id'], key['endpoint'], key['workers']) for key in snapshot['provider_keys']} == {
        ('named:gemini:First', 'first.example', 1), ('named:gemini:Second', 'second.example', 1),
    }
    raw = (tmp_path / f'{host}.json').read_text()
    assert all(secret not in raw for secret in SECRETS)


def test_conversion_replaces_only_the_converted_roots_legacy_keys(tmp_path):
    now = time.time()
    first, second = (tmp_path / name for name in ('first', 'second'))
    for root in (first, second):
        env = {'RSTATION_WORKER_GEMINI_API_KEY': 'dummy-legacy-key',
               'RSTATION_WORKER_GEMINI_BASE_URL': f'https://{root.name}.example'}
        write_worker(root, 'gemini', root.name, {
            'status': 'blocked', 'route_index': 0, 'started': now - 60,
            'providers': {'pool_sha256': pool_fingerprint(configured_pool(env, 'gemini'))},
        })
        (root / '.env').write_text(''.join(f'{key}={value}\n' for key, value in env.items()))
    host = 'fleet-a.example'
    store = Store(tmp_path / 'history.sqlite3')
    old = collect([first, second], host)
    old_keys = {worker['worker']: worker['provider_key_id'] for worker in old['workers']}
    assert len(old_keys) == 2
    assert None not in old_keys.values()
    store.record(old)

    (first / 'agent_data' / 'providers.env').write_text(
        'GEMINI_PROVIDERS=Example\n' + definition('GEMINI', 'Example', 'named.example'))
    write_worker(first, 'gemini', first.name, {
        'status': 'blocked', 'launch_route_id': 'Example', 'started': now - 60,
        'route_index': 0, 'last_response': now - 10,
        'gemini_rotation': {'version': 1, 'enabled': [old_keys[first.name]],
                            'key': old_keys[first.name], 'started': now - 60},
    })
    # Fail another root on the same host during the migration.
    second.rename(tmp_path / 'temporarily-missing')
    current = collect([first, second], host)
    store.record(current)
    snapshot = store.view()
    keys = {key['id']: key for key in snapshot['provider_keys']}
    assert set(keys) == {'named:gemini:Example', old_keys[second.name]}
    active = next(worker for worker in snapshot['workers'] if worker['worker'] == first.name)
    assert active['provider_key_id'] == 'named:gemini:Example'
    assert active['gemini_enabled'] == [old_keys[first.name]]
    assert keys['named:gemini:Example']['recent_successes'] == 1


@pytest.mark.parametrize('family', ('gemini', 'claude', 'codex'))
def test_active_provider_route_uses_only_the_current_launch(tmp_path, monkeypatch, family):
    monkeypatch.setattr('fleet_collect.alive', lambda pid, token: (pid, token) == (42, 'native'))
    state = dict(status='running', launches=2, pid=42, pid_token='native',
                 launch_route_id='Initial', route_current='Queued')
    runtime = write_worker(tmp_path, family, 'worker', state)
    (tmp_path / 'agent_data' / 'providers.env').touch()

    def current_provider():
        row, = collect([tmp_path], 'fleet-a.example')['workers']
        return row['provider_key_id'], row['provider_key_source']

    route = runtime / 'launch_000002' / 'provider-route.json'
    route.parent.mkdir()
    for launch in ('launch_000001', 'launch_000003'):
        inactive = runtime / launch / route.name
        inactive.parent.mkdir()
        inactive.write_text('{"provider":"Inactive"}')
    initial = (f'named:{family}:Initial', 'named launch record')
    assert current_provider() == initial
    route.write_text('{"provider":"Switched"}')
    assert current_provider() == (f'named:{family}:Switched', 'native provider route')
    for payload in ('{"provider":null}', '{"provider":42}', '[]', 'invalid'):
        route.write_text(payload)
        assert current_provider() == (None, None)
    route.write_text('{"provider":"Switched"}')
    write_worker(tmp_path, family, 'worker', dict(state, launches=True))
    assert current_provider() == initial
    write_worker(tmp_path, family, 'worker', dict(state, status='stopped'))
    assert current_provider() == initial
    write_worker(tmp_path, family, 'worker', dict(state, pid_token='expired'))
    assert current_provider() == initial


def test_live_provider_switch_preserves_attributed_history(tmp_path, monkeypatch):
    monkeypatch.setattr('fleet_collect.alive', lambda pid, token: (pid, token) == (42, 'native'))
    now = time.time()
    state = dict(status='running', launches=1, pid=42, pid_token='native',
                 launch_route_id='Initial', started=now - 60, last_response=now - 10)
    runtime = write_worker(tmp_path, 'gemini', 'worker', state)
    (tmp_path / 'agent_data' / 'providers.env').write_text(
        'GEMINI_PROVIDERS=Initial,Backup\n'
        + definition('GEMINI', 'Initial', 'initial.example')
        + definition('GEMINI', 'Backup', 'backup.example'))
    route = runtime / 'launch_000001' / 'provider-route.json'
    route.parent.mkdir()
    store = Store(tmp_path / 'history.sqlite3')

    def sample(at):
        monkeypatch.setattr('fleet_collect.time.time', lambda: at)
        store.record(collect([tmp_path], 'fleet-a.example'))
        return {k['display_name']: k for k in store.view(now=at)['provider_keys']}

    assert sample(now)['Initial']['recent_successes'] == 1
    route.write_text('{"provider":null}')
    assert sample(now + 1)['Initial']['workers'] == 0
    route.write_text('{"provider":"Backup"}')
    sample(now + 2)
    keys = sample(now + 3)
    assert keys['Initial']['recent_successes'] == 1
    assert keys['Backup']['workers'] == 1
    assert keys['Backup']['last_response'] is None
    assert keys['Backup']['recent_successes'] == 0
    write_worker(tmp_path, 'gemini', 'worker', dict(state, last_response=now + 4))
    keys = sample(now + 5)
    assert keys['Initial']['recent_successes'] == 1
    assert keys['Backup']['recent_successes'] == 1


def test_full_gemini_order_takes_precedence_over_restricted_roots(tmp_path):
    roots = []
    for index, order in enumerate((('Alpha', 'Middle'), ('Zulu', 'Alpha', 'Middle'), ('Middle',))):
        root = tmp_path / f'account-{index}'
        (root / 'agent_data').mkdir(parents=True)
        (root / 'agent_data' / 'providers.env').write_text(
            'GEMINI_PROVIDERS=' + ','.join(order) + '\n'
            + ''.join(definition('GEMINI', name, f'{name.lower()}.example') for name in order))
        roots.append(root)
    store = Store(tmp_path / 'history.sqlite3')
    for index, root in enumerate(roots):
        sample = collect([root], f'fleet-{index}.example')
        assert [key['name'] for key in sample['provider_keys']] == [
            ['Alpha', 'Middle'], ['Zulu', 'Alpha', 'Middle'], ['Middle'],
        ][index]
        store.record(sample)
    snapshot = store.view()
    assert [(key['display_name'], key['order']) for key in snapshot['provider_keys']] == [
        ('Zulu', 0), ('Alpha', 1), ('Middle', 2),
    ]
    assert [route['name'] for route in render_snapshot(snapshot)['routes']] == [
        'Zulu', 'Alpha', 'Middle',
    ]


def test_named_inventory_order_and_endpoint_are_deterministic_across_hosts(tmp_path):
    first, second = (tmp_path / name for name in ('first', 'second'))
    for root, order in ((first, ('Zebra', 'Alpha')), (second, ('Alpha', 'Zebra'))):
        (root / 'agent_data').mkdir(parents=True)
        (root / 'agent_data' / 'providers.env').write_text(
            'GEMINI_PROVIDERS=' + ','.join(order) + '\n'
            + ''.join(definition('GEMINI', name, f'{root.name}.example') for name in order))
    samples = [collect([first], 'fleet-b.example'), collect([second], 'fleet-a.example')]
    for index, sequence in enumerate((samples, list(reversed(samples)))):
        store = Store(tmp_path / f'history-{index}.sqlite3')
        for sample in sequence:
            store.record(sample)
        snapshot = store.view()
        assert [(key['display_name'], key['order'], key['endpoint'])
                for key in snapshot['provider_keys']] == [
            ('Alpha', 0, 'second.example'), ('Zebra', 0, 'first.example'),
        ]
        assert all(key['hosts'] == ['fleet-a.example', 'fleet-b.example'] for key in snapshot['provider_keys'])
