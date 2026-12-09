import json
from contextlib import ExitStack
import os
from pathlib import Path
import subprocess
import sys
import time
from urllib.parse import urlsplit

import pytest

import main
import providers
from common import pid_token, read, save
from gpu import live_registered_job
from recovery import ResearchManager
from test_provider_relay import api


KEYS = ('mock-provider-credential-a', 'mock-provider-credential-b')
NATIVE = """
import json, os, pathlib, sys, time
from urllib.request import Request, urlopen
work = pathlib.Path.cwd()
url = os.environ['ANTHROPIC_BASE_URL']
request = Request(url + '/v1/messages', b'{}', {'x-api-key': os.environ['ANTHROPIC_API_KEY']})
with urlopen(request, timeout=5) as response:
    upstream = response.read().decode()
proxy = {key: value for key, value in os.environ.items() if key.lower() in
         ('http_proxy', 'https_proxy', 'all_proxy', 'rstation_worker_claude_http_proxy', 'rstation_worker_claude_https_proxy')}
with (work / 'launches.jsonl').open('a') as log:
    print(json.dumps(dict(url=url, proxy=proxy, upstream=upstream, pid=os.getpid(), argv=sys.argv[1:])), file=log)
number = len((work / 'launches.jsonl').read_text().splitlines())
while not (work / f'finish-{number}').exists():
    time.sleep(.02)
failed = number == 1
print(json.dumps(dict(type='system', subtype='init', session_id='fixture-sid')), flush=True)
print(json.dumps(dict(type='result', session_id='fixture-sid', is_error=failed,
      result='HTTP 503 Service Unavailable' if failed else 'Hello')), flush=True)
sys.exit(int(failed))
"""


def settings(path, a, b=None, proxy=None):
    lines = [
        'CLAUDE_PROVIDERS=' + ('a,b' if b else 'a'),
        f'CLAUDE_a_API_KEY={KEYS[0]}',
        f'CLAUDE_a_BASE_URL={a}',
    ]
    if proxy:
        lines.append(f'CLAUDE_a_HTTP_PROXY={proxy}')
    if b:
        lines += [f'CLAUDE_b_API_KEY={KEYS[1]}', f'CLAUDE_b_BASE_URL={b}']
    path.write_text('\n'.join(lines) + '\n')


def roster(tmp_path, kind='claude'):
    run = tmp_path / 'roster'
    options = main.parser().parse_args(['start', 'fixture', '--name', 'roster', '--codex', '0',
        '--claude', str(int(kind == 'claude')), '--gemini', str(int(kind == 'gemini'))])
    config = main.build_config(options, {'category': 'closed_ended'})
    config.update(live_input=False, replacement_managed=True, council=False, coder=False,
                  gpu_coord_file=str(tmp_path / 'gpu.json'))
    save(run / 'run.json', config)
    return run, config, run / f'{kind}_1'


def wait_for(probe, child):
    until = time.monotonic() + 12
    while time.monotonic() < until:
        assert child.poll() is None
        if result := probe():
            return result
        time.sleep(.05)
    raise AssertionError('Controller did not reach the expected state')


@pytest.fixture
def upstreams():
    calls = [[], [], []]
    with ExitStack() as stack:
        proxy, backup, edited = [stack.enter_context(api(rows, payload=label.encode()))
                                 for rows, label in zip(calls, ('primary', 'backup', 'edited'))]
        yield proxy, backup, edited, calls


def test_running_controller_reads_provider_edits_at_next_launch(tmp_path, upstreams):
    proxy, backup, edited, calls = upstreams
    run, _, work = roster(tmp_path)
    path = tmp_path / 'providers.env'
    settings(path, 'http://primary.invalid', backup, proxy)
    binary = tmp_path / 'mock-claude'
    binary.write_text('#!' + sys.executable + '\n' + NATIVE)
    binary.chmod(0o700)
    clock = tmp_path / 'clock'
    clock.write_text('100000')
    root = str(Path(main.__file__).resolve().parents[1])
    fixture = """
import pathlib, sys
import main, recovery, controller_guard, startup_environment
from unittest.mock import patch
root = pathlib.Path(sys.argv[1])
main.ROOT = recovery.ROOT = root
recovery.time.time = lambda: float((root / 'clock').read_text())
controller_guard.ensure_guardian = lambda *args: None
with patch.object(startup_environment, 'runtime', lambda run, fallback: fallback()):
    main.main(sys.argv[2:])
"""
    env = {key: value for key, value in os.environ.items() if not key.lower().endswith('_proxy')}
    env.update(CLAUDE_BIN_PATH=str(binary), PYTHONPATH=os.pathsep.join((root, str(Path(root) / 'src'))),
               RSTATION_AGENT_DATA=str(run.parent))
    command = [sys.executable, '-c', fixture, str(tmp_path)]
    log = tmp_path / 'controller.log'
    with log.open('wb') as output:
        child = subprocess.Popen([*command, '_controller', str(run)], env=env,
                                 stdout=output, stderr=subprocess.STDOUT)
    launch_log = work / 'launches.jsonl'
    state = work / '.runtime/state.json'

    def launches():
        return [json.loads(line) for line in launch_log.read_text().splitlines()] if launch_log.exists() else []

    def advance(value):
        clock.with_suffix('.tmp').write_text(str(value))
        clock.with_suffix('.tmp').replace(clock)

    try:
        wait_for(lambda: len(launches()) == 1, child)
        assert urlsplit(launches()[0]['url']).hostname == '127.0.0.1'
        assert launches()[0]['upstream'] == 'primary'
        # A proxied provider reaches the worker only through its local router, never as a
        # global proxy, and never as a per-provider variable.
        first_proxy = launches()[0]['proxy']
        assert first_proxy.get('HTTP_PROXY', '').startswith('http://127.0.0.1:')
        assert proxy not in first_proxy.values()
        assert not any(key.lower().startswith('rstation_worker') for key in first_proxy)
        assert read(run / 'controller.json')['pid'] == child.pid
        (work / 'finish-1').touch()
        wait_for(lambda: read(state, {}).get('route_current') == 'b', child)
        advance(read(state)['next'])
        wait_for(lambda: len(launches()) == 2, child)
        assert launches()[1]['upstream'] == 'backup'
        (work / 'finish-2').touch()
        wait_for(lambda: read(state, {}).get('status') == 'continuing', child)
        advance(100000 + providers.RETRY_FIRST_SECONDS)
        wait_for(lambda: len(launches()) == 3, child)
        assert launches()[2]['upstream'] == 'primary'
        old_native = launches()[2]['pid']
        settings(path, edited)
        refresh = subprocess.run([*command, 'providers', 'refresh'], env=env, check=True,
                                 capture_output=True, text=True)
        assert 'claude: 1. a' in refresh.stdout
        assert '2. b' not in refresh.stdout
        assert read(state)['pid'] == old_native
        (work / 'finish-3').touch()
        wait_for(lambda: read(state, {}).get('status') == 'continuing', child)
        advance(read(state)['next'])
        wait_for(lambda: len(launches()) == 4, child)
        assert launches()[3]['upstream'] == 'edited'
        assert launches()[3]['proxy'] == {}
        for launch in launches()[1:]:
            assert urlsplit(launch['url']).hostname == '127.0.0.1'
            assert launch['argv'][launch['argv'].index('--resume') + 1] == 'fixture-sid'
        assert [len(rows) for rows in calls] == [2, 1, 1]
        assert [next(value for key, value in rows[-1][1].items() if key.lower() == 'x-api-key')
                for rows in calls] == [KEYS[0], KEYS[1], KEYS[0]]
        assert read(run / 'controller.json')['pid'] == child.pid
        assert read(state)['launch_route_id'] == 'a'
        assert all(key not in refresh.stdout + refresh.stderr for key in KEYS)
    finally:
        (work / 'finish-4').touch()
        (run / 'STOP').touch()
        try:
            child.wait(timeout=12)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
    assert child.returncode == 0, log.read_text()
    for file in tmp_path.rglob('*'):
        if file.is_file() and file != path:
            contents = file.read_bytes()
            assert all(key.encode() not in contents for key in KEYS), file.relative_to(tmp_path)


def test_load_drops_old_routes_with_native_and_gpu_processes_alive(tmp_path, monkeypatch):
    run, config, work = roster(tmp_path, 'gemini')
    path = tmp_path / 'providers.env'
    path.write_text('GEMINI_PROVIDERS=a,b\nGEMINI_a_API_KEY=fake-a\n'
                    'GEMINI_a_BASE_URL=https://a.invalid\nGEMINI_b_API_KEY=fake-b\n'
                    'GEMINI_b_BASE_URL=https://b.invalid\n')
    monkeypatch.setattr('recovery.ROOT', tmp_path)
    native = subprocess.Popen(['/bin/sleep', '120'])
    gpu = subprocess.Popen(['/bin/sleep', '120'])
    folder = work / '.runtime'
    state_path = folder / 'state.json'
    old, backup = 'c' * 64, 'd' * 64
    old_routes = dict(launch_route_id=backup, launch_route_ids=[old, backup],
                      route_next=backup, route_policy=[[old, backup], None, None], route_trial=old,
                      gemini_rotation=dict(version=1, key=backup, observations={backup: {'status': 'ok'}}))
    record = dict(owner='test-owner', job='fixture', pid=gpu.pid, token=pid_token(gpu.pid),
                  helper_pid=os.getpid(), helper_token=pid_token(os.getpid()), gpus=[0])
    gpu_path = folder / 'gpu-jobs/fixture.json'
    save(gpu_path, record)
    save(state_path, dict(spawn=1, resumes=0, launches=8, token='saved-sid',
                          next=0, status='running', pid=native.pid, pid_token=pid_token(native.pid),
                          **old_routes))
    signals = []
    try:
        with monkeypatch.context() as guarded:
            guarded.setattr(os, 'kill', lambda *args: signals.append(args))
            guarded.setattr(os, 'killpg', lambda *args: signals.append(args))
            manager = ResearchManager(run, config, {'ANTIGRAVITY_BIN_PATH': '/bin/true'})
            loaded = manager.states[work.name]
            assert not old_routes.keys() & loaded.keys()
            assert read(state_path) == loaded
            assert loaded['pid'] == native.pid
            assert read(gpu_path) == record
            assert live_registered_job([work])
            assert providers.ordered(manager.provider_pool(work.name), loaded, 100000)[0].name == 'a'
        assert not signals
        assert native.poll() is gpu.poll() is None
    finally:
        for child in (native, gpu):
            child.terminate()
            child.wait()
