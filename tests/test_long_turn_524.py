import json
import sys

import pytest

from common import save
from providers import RETRY_FIRST_SECONDS as HOUR
from main import build_config, parser
from recovery import ResearchManager
import recovery
from test_workers import drain


@pytest.mark.parametrize(('kind', 'status'), [
    pytest.param(kind, status, id=kind if status == 524 else f'{kind}-504')
    for kind in ('gemini', 'claude', 'codex')
    for status in (524, 504)
])
def test_terminal_timeout_resumes_after_completed_work(tmp_path, monkeypatch, kind, status):
    options = parser().parse_args(['start', 'test_problem', '--name', 'test_run',
        '--gemini', str(int(kind == 'gemini')), '--claude', str(int(kind == 'claude')),
        '--codex', str(int(kind == 'codex'))])
    config = build_config(options, {'category': 'closed_ended'})
    config.update(live_input=False, model_api_proxy='direct', research_proxy=None, platform_proxy=None)
    config['workers'][0]['model'] = 'fixture-model'
    run = tmp_path / 'roster'
    save(run / 'run.json', config)
    binary = tmp_path / 'native'
    binary.write_text('#!' + sys.executable + '\n' + f'kind = {kind!r}\n' +
                      NATIVE.replace('HTTP 524', f'HTTP {status}'))
    binary.chmod(0o700)
    prefix = f'RSTATION_WORKER_{kind.upper()}_'
    environment = {'PATH': '/usr/bin:/bin', 'ANTIGRAVITY_BIN_PATH': str(binary),
                   'CODEX_BIN_PATH': str(binary), 'CLAUDE_BIN_PATH': str(binary),
                   prefix+'API_KEY': 'primary', prefix+'BASE_URL': 'https://primary.test',
                   prefix+'BACKUP_API_KEY': 'backup', prefix+'BACKUP_BASE_URL': 'https://backup.test'}
    now = [100000.]
    monkeypatch.setattr(recovery.time, 'time', lambda: now[0])
    manager = ResearchManager(run, config, environment)
    name = config['workers'][0]['name']
    state = manager.states[name]
    workspace = run / name
    first, backup = [route.name for route in manager.provider_pool(name)]
    sid = 'saved-session'
    state.update(token=sid, spawn=1)
    state['session_failure_streak'] = dict(token=sid, progress=now[0]-2*HOUR,
        since=now[0]-2*HOUR, failures=3, routes=[first, backup], last_launch=0)
    peer = run.parent / 'other-roster'
    peer.mkdir()
    (run.parent / '.route-success').mkdir()
    recovery.route_success.record(peer, manager._recovery_routes(name), now[0], HOUR)
    try:
        assert manager.launch_cli_job(name)
        assert state['launch_route_id'] == first
        drain(manager)
        assert state['token'] == sid
        assert state['status'] == 'retrying'
        assert not state.get('blocked_reason')
        assert 'session_recovery' not in state
        assert state['last_response'] == state['last_tool_completed'] == now[0]
        assert state['session_failure_streak']['since'] == now[0]
        assert state['session_failure_streak']['failures'] == 1
        assert not manager.pending_tools[name]
        assert state['route_current'] == backup
        now[0] = state['next']
        assert manager.launch_cli_job(name)
        drain(manager)
        assert state['status'] == 'continuing'
        now[0] += HOUR
        assert manager.launch_cli_job(name)
        assert state['launch_route_id'] == first
        drain(manager)
        assert state['status'] == 'continuing'
        (workspace / 'timeout-again').touch()
        now[0] = state['next']
        assert manager.launch_cli_job(name)
        assert state['launch_route_id'] == first
        drain(manager)
        assert state['route_current'] == backup
        (workspace / 'timeout-again').unlink()
        now[0] = state['next']
        assert manager.launch_cli_job(name)
        assert state['launch_route_id'] == backup
        drain(manager)
        assert state['status'] == 'continuing'
        assert state['token'] == sid
        assert (workspace / 'tool-output').read_text() == 'completed once'
        launch = json.loads((workspace / 'resumed.json').read_text())
        assert launch == {'sid': sid, 'prompt': 'Continue your research.', 'backup': True}
    finally:
        manager.close()




NATIVE = r"""
import json
import os
from pathlib import Path
import sys

args = sys.argv[1:]
sid = 'saved-session'
workspace = Path.cwd()
tool = workspace / 'tool-output'
route_key = {'gemini': 'GEMINI_API_KEY', 'claude': 'ANTHROPIC_API_KEY', 'codex': 'CODEX_API_KEY'}[kind]
backup = os.environ[route_key] == 'backup'
timeout = not tool.exists() or (workspace / 'timeout-again').exists()

def emit(event):
    print(json.dumps(event), flush=True)

if kind == 'gemini':
    resume = args[args.index('--conversation')+1]
    prompt = args[args.index('-p')+1]
    emit(dict(event='init', conversation_id=sid))
elif kind == 'claude':
    resume = args[args.index('--resume')+1]
    prompt = next((arg for arg in args if arg == 'Continue your research.'), '')
    emit(dict(type='system', subtype='init', session_id=sid))
else:
    resume = args[-2]
    prompt = sys.stdin.read().strip()
    emit(dict(type='thread.started', thread_id=sid))
assert resume == sid

if timeout:
    if not tool.exists():
        tool.write_text('completed once')
    if kind == 'gemini':
        for index, step in enumerate([
            dict(step_type='user_input'),
            dict(step_type='tool', tool_name='run_command', tool_info={'output': 'completed', 'exit_code': 0}),
            dict(step_type='agent_response', text_delta='partial reply'),
        ], 1):
            emit(dict(event='step_update', step_update=dict(conversation_id=sid, step_index=index, state='DONE', **step)))
        emit(dict(event='result', result=dict(conversation_id=sid, status='ERROR',
             response='partial reply', error='HTTP 524 Gateway Timeout')))
    elif kind == 'claude':
        emit(dict(type='assistant', message=dict(content=[dict(type='text', text='partial reply'),
             dict(type='tool_use', id='tool', name='Bash')])))
        emit(dict(type='user', message=dict(content=[dict(type='tool_result', tool_use_id='tool')])))
        emit(dict(type='result', session_id=sid, is_error=True, result='HTTP 524 Gateway Timeout'))
    else:
        emit(dict(type='item.completed', item=dict(type='agent_message', text='partial reply')))
        emit(dict(type='item.completed', item=dict(type='command_execution', id='tool')))
        emit(dict(type='turn.failed', error='HTTP 524 Gateway Timeout'))
else:
    assert tool.read_text() == 'completed once'
    (workspace / 'resumed.json').write_text(json.dumps(dict(sid=resume, prompt=prompt, backup=backup)))
    if kind == 'gemini':
        emit(dict(event='result', result=dict(conversation_id=sid, status='SUCCESS', response='continued')))
    elif kind == 'claude':
        emit(dict(type='result', session_id=sid, is_error=False, result='continued'))
    else:
        emit(dict(type='turn.completed'))
"""


def _manager(tmp_path, monkeypatch, now):
    options = parser().parse_args(['start', 'test_problem', '--name', 'test_run',
                                   '--claude', '1', '--codex', '0', '--gemini', '0'])
    config = build_config(options, {'category': 'closed_ended'})
    config.update(live_input=False, model_api_proxy='direct', research_proxy=None, platform_proxy=None)
    run = tmp_path / 'roster'
    save(run / 'run.json', config)
    environment = {'PATH': '/usr/bin:/bin',
                   'RSTATION_WORKER_CLAUDE_API_KEY': 'primary', 'RSTATION_WORKER_CLAUDE_BASE_URL': 'https://primary.test',
                   'RSTATION_WORKER_CLAUDE_BACKUP_API_KEY': 'backup',
                   'RSTATION_WORKER_CLAUDE_BACKUP_BASE_URL': 'https://backup.test'}
    monkeypatch.setattr(recovery.time, 'time', lambda: now[0])
    manager = ResearchManager(run, config, environment)
    return manager, next(w['name'] for w in config['workers'] if w['kind'] == 'claude')


class _Timeout:
    """A gateway timeout on a long turn, as the launcher sees it."""
    category = 'gateway_timeout'
    reason = 'HTTP 524: gateway timed out'
    resume_token = None


@pytest.mark.parametrize('status', [503, 429])
def test_provider_outage_clears_gateway_streak(tmp_path, monkeypatch, status):
    from types import SimpleNamespace

    now = [100000.]
    manager, name = _manager(tmp_path, monkeypatch, now)
    state = manager.states[name]
    try:
        state.update(token='saved-session', launches=1,
                     launch_route_id=manager.provider_pool(name)[0].name)
        assert not manager._maybe_recover_session(name, None, _Timeout())
        assert state['session_failure_streak']['failures'] == 1
        transcript = tmp_path / 'outage.jsonl'
        error = tmp_path / 'outage.stderr'
        transcript.write_text(json.dumps({'type': 'result', 'is_error': True,
                                          'result': f'HTTP {status}'}) + '\n')
        error.touch()
        session = SimpleNamespace(backend='claude', transcript_path=str(transcript),
                                  stderr_path=str(error))
        failure = manager._classify_cli_job_failure(name, session)
        assert failure.category == 'provider_unavailable'
        state['launches'] += 1
        manager._schedule_cli_job_fresh_attempt(name, session, failure)
        assert 'provider_outage' in state
        assert 'session_failure_streak' not in state
        assert state['token'] == 'saved-session'
    finally:
        manager.close()


def test_timeouts_without_progress_accumulate_and_progress_resets(tmp_path, monkeypatch):
    """Gateway-timeout decision (cto 22459): repeated 524s with NO research progress between
    them count toward the session reset; any progress restarts the count, so a worker still
    getting work done never loses its conversation to this rule."""
    now = [100000.]
    manager, name = _manager(tmp_path, monkeypatch, now)
    state = manager.states[name]
    try:
        first = manager.provider_pool(name)[0].name
        state.update(token='saved-session', last_response=now[0] - 10, launches=1, launch_route_id=first)
        for launch in range(1, 4):
            state['launches'] = launch
            now[0] += 60
            manager._maybe_recover_session(name, None, _Timeout())
        streak = state['session_failure_streak']
        assert streak['failures'] == 3
        assert streak['routes'] == [first]  # recorded by provider name, not a hash
        assert 'session_recovery' not in state  # 30 idle minutes have not passed
        # Progress between timeouts restarts the count.
        state['last_tool_completed'] = now[0]
        state['launches'] = 4
        now[0] += 60
        manager._maybe_recover_session(name, None, _Timeout())
        assert state['session_failure_streak']['failures'] == 1
        assert 'session_recovery' not in state
    finally:
        manager.close()
