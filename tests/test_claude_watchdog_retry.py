import json
from dataclasses import replace
from pathlib import Path
import subprocess
import sys
import time

import pytest

from common import pid_token, read, save
from controller_guard import reclaim_idle_clis
from live_cli import CLAUDE_WATCHDOG_EXIT
from test_worker_control import setup
from test_workers import drain
from worker_control import process_requests, queue_request


NAME = 'claude_1'


@pytest.fixture
def worker(tmp_path, monkeypatch, request):
    config, env, manager = setup(tmp_path, 'claude')
    config['live_input'] = True
    config['idle_seconds'] = getattr(request, 'param', .2)
    save(tmp_path / 'run.json', config)
    (tmp_path / 'providers.env').write_text('CLAUDE_PROVIDERS=backup\n')
    queue_request(tmp_path, NAME, expected_revision=0, model='fixture-model', environment=env)
    process_requests(manager)
    wrapper = tmp_path / 'fast_watchdog.py'
    wrapper.write_text(
        'import sys\n'
        f'sys.path.insert(0, {str(Path(__file__).resolve().parents[1] / "src")!r})\n'
        'from live_cli import main\n'
        'from live_watchdog import NativeWatchdog\n'
        'check = NativeWatchdog.check\n'
        'def fast_check(self, *args, **kwargs):\n'
        '    self.next_check = 0\n'
        '    return check(self, *args, **kwargs)\n'
        'NativeWatchdog.check = fast_check\n'
        'sys.argv.pop(1)\n'
        'main()\n'
    )
    prepare = manager._prepare_cli_job_launch

    def prepare_fixture(*args):
        launch = prepare(*args)
        return replace(launch, command=[launch.command[0], str(wrapper), *launch.command[1:]])

    monkeypatch.setattr(manager, '_prepare_cli_job_launch', prepare_fixture)
    try:
        yield manager, Path(env['CLAUDE_BIN_PATH']), tmp_path / NAME
    finally:
        manager.close()


def native(binary, script, sid):
    binary.write_text(f'#!{sys.executable}\n'
                      'import json,os,pathlib,sys,time\n'
                      'work = pathlib.Path.cwd()\n'
                      'sys.stdin.readline()\n'
                      f'sid = {sid!r}\n'
                      'def emit(event): print(json.dumps(event), flush=True)\n'
                      + script)


INIT = "emit({'type': 'system', 'subtype': 'init', 'session_id': sid})\n"
RETRIES = "for _ in range(6): emit({'type': 'system', 'subtype': 'api_retry'})\n"
STALL = 'time.sleep(60)\n'


def test_controller_reclaim_cannot_confirm_a_dead_wrapper(worker):
    manager, _, work = worker
    process = subprocess.Popen([sys.executable, '-c', 'pass'], start_new_session=True)
    token = pid_token(process.pid)
    process.wait()
    manager.states[NAME].update(pid=process.pid, pid_token=token)
    manager.persist(NAME)
    assert not reclaim_idle_clis(work.parent, manager.config,
                                 expected_process=(process.pid, token))


def test_watchdog_schedules_same_claude_session_and_resumes_successfully(worker, monkeypatch):
    manager, binary, work = worker
    monkeypatch.setattr(manager, '_check_provider_retry_stalls', lambda: None)
    state = manager.states[NAME]
    sid = state['token']
    native(binary, INIT + RETRIES + STALL, sid)
    assert manager.launch_cli_job(NAME)
    stalled = manager.active_sessions[NAME]
    drain(manager)
    assert stalled.process.returncode == CLAUDE_WATCHDOG_EXIT
    assert state['api_retries'] == 6
    assert state['token'] == sid and state['status'] == 'retrying'
    assert state['resumes'] == 1 and not manager.launch_cli_job(NAME)
    assert 'worker_control_hold' not in state
    assert 0 < state['next'] - time.time() <= 20

    native(binary, INIT +
           "(work / 'resumed.json').write_text(json.dumps([sys.argv, os.environ['ANTHROPIC_BASE_URL']]))\n"
           "emit({'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 'fixture'}]}})\n"
           "emit({'type': 'result', 'subtype': 'success', 'session_id': sid})\n" + STALL, sid)
    state['next'] = 0
    assert manager.launch_cli_job(NAME)
    deadline = time.monotonic() + 5
    while not state.get('last_tool_completed') and time.monotonic() < deadline:
        manager.poll_cli_jobs()
        time.sleep(.01)
    assert state.get('last_tool_completed')
    argv, route = read(work / 'resumed.json')
    assert argv[argv.index('--resume') + 1] == sid
    assert argv[argv.index('--model') + 1] == 'fixture-model'
    assert route == 'http://127.0.0.1:2'
    assert state['token'] == sid
    assert state['resumes'] == 2 and state['status'] == 'running'


@pytest.mark.parametrize('worker', [6 * 3600], indirect=True)
def test_six_hour_api_retry_stall_uses_current_launch(worker, monkeypatch):
    manager, binary, work = worker
    state = manager.states[NAME]
    sid = state['token']
    native(binary, INIT + RETRIES + STALL, sid)
    assert manager.launch_cli_job(NAME)
    session = manager.active_sessions[NAME]
    deadline = time.monotonic() + 5
    while state.get('api_retries') != 6 and time.monotonic() < deadline:
        manager._before_cli_job_poll()
        time.sleep(.01)
    assert state['api_retries'] == 6
    state['started'] = time.time() - 6 * 3600 - 1
    manager.persist(NAME)

    # Recognize the Python fixture as the native CLI, then use the real fence.
    native_pid = read(work / '.runtime/live_input.json')['pid']
    monkeypatch.setattr('controller_guard.native_child', lambda info: info['pid'] == native_pid)
    drain(manager)
    assert session.transcript_idle_timeout_triggered
    assert state['token'] == sid and state['status'] == 'retrying'
    assert state['resumes'] == 1


def test_watchdog_resume_limit_overrides_previous_provider_retry(worker, monkeypatch):
    manager, binary, _ = worker
    monkeypatch.setattr(manager, '_check_provider_retry_stalls', lambda: None)
    state = manager.states[NAME]
    sid = state['token']
    state['resumes'] = 12
    state['worker_control']['provider_retry'] = True
    native(binary, INIT + RETRIES + STALL, sid)
    assert manager.launch_cli_job(NAME)
    drain(manager)
    assert state['resumes'] == 13 and state['status'] == 'retrying'
    assert state['next'] > time.time()
    assert not manager.launch_cli_job(NAME)
    state['next'] = 0
    assert manager.launch_cli_job(NAME)
    drain(manager)
    assert state['resumes'] == 14
    assert state['token'] == sid
    assert state['worker_control_hold']['failure_category'] == 'claude_watchdog_resume'
    assert state['status'] == 'blocked'
    assert not manager.launch_cli_job(NAME)


@pytest.mark.parametrize('script,category', [
    (INIT + "emit({'type': 'result', 'is_error': True, 'stop_reason': 'refusal'})\n",
     'model_refusal'),
    ("emit({'type': 'error', 'message': 'No session found'})\n", 'session_unavailable'),
    (RETRIES + STALL, 'infra_transient'),
    (INIT + "emit({'type': 'error', 'message': 'unrelated failure'})\n", 'infra_transient'),
])
def test_unverified_native_exit_still_holds_controlled_session(worker, monkeypatch, script, category):
    manager, binary, _ = worker
    monkeypatch.setattr(manager, '_check_provider_retry_stalls', lambda: None)
    state = manager.states[NAME]
    sid = state['token']
    native(binary, script, sid)
    assert manager.launch_cli_job(NAME)
    drain(manager)
    assert state['token'] == sid
    assert state['worker_control_hold']['failure_category'] == category
    assert not manager.launch_cli_job(NAME)


@pytest.mark.parametrize('field,value', [('launch', 'launch_000000'), ('sid', 'other-session'),
                                          ('wrapper_pid', -1)])
def test_watchdog_requires_current_launch_session_and_wrapper(worker, monkeypatch, field, value):
    manager, binary, _ = worker
    monkeypatch.setattr(manager, '_check_provider_retry_stalls', lambda: None)
    native(binary, INIT + STALL, manager.states[NAME]['token'])
    assert manager.launch_cli_job(NAME)
    classify = manager._classify_cli_job_failure

    def with_foreign_event(name, session):
        path = Path(session.transcript_path)
        rows = path.read_text().splitlines()
        event = json.loads(rows[-1])
        assert event['action'] == 'resume_native'
        event[field] = value
        path.write_text('\n'.join([*rows[:-1], json.dumps(event)]) + '\n')
        return classify(name, session)

    monkeypatch.setattr(manager, '_classify_cli_job_failure', with_foreign_event)
    drain(manager)
    assert manager.states[NAME]['worker_control_hold']['failure_category'] == 'infra_transient'


@pytest.mark.parametrize('active', ['tool', 'pause'])
def test_active_work_prevents_watchdog_stop(worker, active):
    manager, binary, work = worker
    sid = manager.states[NAME]['token']
    script = INIT + RETRIES
    if active == 'tool':
        script += ("emit({'type': 'assistant', 'message': {'content': "
                   "[{'type': 'tool_use', 'id': 'tool-1', 'name': 'RemoteTool'}]}})\n")
    else:
        (work / '.runtime/PAUSE').touch()
    native(binary, script + STALL, sid)
    assert manager.launch_cli_job(NAME)
    session = manager.active_sessions[NAME]
    deadline = time.monotonic() + .7
    while time.monotonic() < deadline:
        manager.poll_cli_jobs()
        time.sleep(.02)
    assert session.process.poll() is None
    assert manager.states[NAME]['api_retries'] == (0 if active == 'tool' else 6)


def test_detached_gpu_helper_survives_watchdog_resume(worker, monkeypatch, detached_job):
    manager, binary, work = worker
    monkeypatch.setattr(manager, '_check_provider_retry_stalls', lambda: None)
    process, registration = detached_job(work / '.runtime', helper=True)
    original = registration.read_bytes()
    state = manager.states[NAME]
    sid = state['token']
    native(binary, INIT + RETRIES + STALL, sid)
    assert manager.launch_cli_job(NAME)
    stalled = manager.active_sessions[NAME]
    drain(manager)
    assert stalled.process.returncode == CLAUDE_WATCHDOG_EXIT
    assert state['token'] == sid and state['status'] == 'retrying'
    assert process.poll() is None and registration.read_bytes() == original
