import json
import subprocess
import sys
from types import SimpleNamespace
import time

import pytest

import gemini_failover as failover
from common import read, save
from test_gemini_rotation import Manager


EMPTY = (
    'agent executor error: generating and executing: Error 400, Message: Generation ended without output. '
    'Gateway recovery is exhausted; this turn has failed (EMPTY_NATIVE_RESPONSE: phase=validate, '
    'upstream_http=200, grpc=0, frames=2, received=64B, empty=no_text)., '
    'Status: INVALID_ARGUMENT, Details: [map[@type:type.googleapis.com/google.rpc.ErrorInfo '
    'domain:gemini-app2api reason:GENERATION_FAILED]]'
)
UNAVAILABLE = ('agent executor error: generating and executing: Error 503, '
               'Message: Service unavailable, Status: UNAVAILABLE')
NO_CHANNEL = UNAVAILABLE.replace('Service unavailable', 'no available channel for model gemini-4-neon')
SIX_HOURS = 6 * 60 * 60


@pytest.fixture
def worker(tmp_path, monkeypatch):
    monkeypatch.setattr(failover, 'ROOT', tmp_path)
    manager = Manager()
    manager.run = tmp_path
    state = manager.states['w']
    state.pop('worker_control')
    state.update(launches=1, spawn=4, output_token_limit=1024, max_context_tokens=500000)
    failover.begin(state, manager.routes, 0, 'carbon')
    session = failover.latest_launch(manager, 'w')
    session.transcript_path.parent.mkdir(parents=True)
    return manager, state, session


def result(error, **fields):
    return {'event': 'result', 'result': dict(
        {'error': error, 'conversation_id': 'saved', 'status': 'ERROR',
         'finished_reason': 'error', 'response': ''}, **fields)}


def journal(session, *events):
    session.transcript_path.write_text(''.join(json.dumps(event) + '\n' for event in events))


@pytest.mark.parametrize('work', ['dead-launch', 'detached-group', 'queued-helper'])
def test_same_session_outage_retry_requires_absent_processes(worker, work):
    from common import ROOT, lock
    from gpu import registered_jobs

    manager, state, session = worker
    folder = session.transcript_path.parent.parent
    state.update(status='blocked', blocked_reason='gemini_unclassified_failure')
    state.pop('gemini_rotation')
    manager.pending_tools['w'] = {1}
    journal(session, result(UNAVAILABLE))
    child = None
    occupied = None
    try:
        if work == 'detached-group':
            child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],
                                     start_new_session=True)
            state['last_process_group'] = child.pid
        elif work == 'queued-helper':
            ledger = manager.run / 'gpu.json'
            save(manager.run / 'run.json', dict(name='fixture', workers=[dict(name='w', gpus=[0])],
                 gpu_per_agent=1, gpu_coord_file=str(ledger), gpu_job_seconds=30))
            occupied = lock(folder / 'gpu-slot-0.lock')
            output = manager.run / 'gpu.log'
            with output.open('w') as log:
                child = subprocess.Popen([sys.executable, str(ROOT / 'main.py'), '_gpu', str(manager.run),
                                          'w', '--', sys.executable, '-c', 'raise SystemExit(1)'],
                                         stdout=log, start_new_session=True)
            deadline = time.monotonic() + 5
            while 'Waiting for a shared GPU' not in output.read_text():
                assert child.poll() is None and time.monotonic() < deadline
                time.sleep(.02)
            assert child.poll() is None
            assert not list(registered_jobs(folder.parent))
            assert not read(ledger, {}).get('allocations')
        if child is not None:
            assert not failover.outage_idle(manager, 'w', state, same_session_retry=True)
            assert manager.pending_tools['w'] == {1}
            assert child.poll() is None
            child.terminate()
            child.wait(timeout=5)
        assert failover.outage_idle(manager, 'w', state, same_session_retry=True)
        assert 'w' not in manager.pending_tools
        assert failover.schedule(manager, 'w', session, SimpleNamespace(category='infra_transient'),
                                 rearm_outage=True)
        assert state['status'] == 'retrying'
        assert state['token'] == 'saved'
    finally:
        if child is not None and child.poll() is None:
            child.kill()
            child.wait(timeout=5)
        if occupied is not None:
            occupied.close()


@pytest.mark.parametrize(('diagnostic', 'rotate'), [
    ('Error 400: novel relay framing', False),
    ('HTTP 599', False),
    ('connection refused', False),
    ('Error 401: API key expired', True),
    ('', False),
    (None, False),
])
def test_ordinary_failures_keep_saved_session(worker, diagnostic, rotate):
    manager, state, session = worker
    if diagnostic is not None:
        journal(session, result(diagnostic))
    assert failover.schedule(manager, 'w', session, SimpleNamespace(category='infra_transient'))
    assert state['token'] == 'saved' and state['status'] == 'retrying'
    assert state['retry_total'] == 1 and state['gemini_outage']['session'] == 'saved'
    assert failover.choose(state, manager.routes) == int(rotate)
    assert failover.schedule(manager, 'w', session, SimpleNamespace(category='infra_transient'))
    assert state['retry_total'] == 1


@pytest.mark.parametrize('diagnostic', [EMPTY, NO_CHANNEL], ids=['empty400', 'no_channel503'])
def test_idle_hold_rearms_exact_outage(worker, diagnostic):
    manager, state, session = worker
    state.update(status='blocked', blocked_reason='gemini_unclassified_failure')
    journal(session, result(diagnostic))
    assert failover.guard(manager, 'w')
    assert state['token'] == 'saved' and state['retry_total'] == 1
    assert 'blocked_reason' not in state
    assert state['max_context_tokens'] == 500000 and state['output_token_limit'] == 1024
    assert state['launches'] == 1 and state['spawn'] == 4
    stored = json.loads(json.dumps(state))
    manager.states['w'] = stored
    assert failover.guard(manager, 'w') and stored['retry_total'] == 1


@pytest.mark.parametrize('condition', [
    'denial', 'account', 'wrong_sid', 'malformed', 'foreign_envelope', 'stale', 'tool_text',
    'active_tool', 'active_job', 'live_native', 'pause', 'stop', 'control', 'adoption',
    'context', 'refusal_hold', 'provider_hold',
])
def test_idle_outage_preserves_holds(worker, condition, monkeypatch):
    import worker_control

    manager, state, session = worker
    state.update(status='blocked', blocked_reason='gemini_unclassified_failure')
    folder = session.transcript_path.parent.parent
    event = result(EMPTY)
    events = [event]
    if condition == 'denial':
        event['result']['permission_denied'] = True
    elif condition == 'account':
        event['result']['response'] = 'Request is blocked due to the account restrictions for prohibited use policy'
    elif condition == 'wrong_sid':
        event['result']['conversation_id'] = 'other'
    elif condition == 'malformed':
        event['result']['error'] = EMPTY.replace('grpc=0', 'grpc=1')
    elif condition == 'foreign_envelope':
        event['conversation_id'] = 'other'
    elif condition == 'stale':
        events.append({'event': 'step_update', 'step_update': {'step_type': 'agent_response'}})
    elif condition == 'tool_text':
        events = [{'event': 'step_update', 'step_update': {'step_type': 'tool', 'output': EMPTY}}]
    elif condition == 'active_tool':
        events.insert(0, {'event': 'step_update', 'step_update': {
            'step_type': 'tool', 'step_index': 1, 'state': 'RUNNING'}})
    elif condition == 'active_job':
        monkeypatch.setattr(worker_control, 'has_jobs', lambda _: True)
    elif condition == 'live_native':
        monkeypatch.setattr(worker_control, 'fresh_process_absent', lambda *_: False)
    elif condition == 'pause':
        (folder / 'PAUSE').touch()
    elif condition == 'stop':
        (manager.run / 'STOP').touch()
    elif condition == 'control':
        (folder / 'worker-control-request.json').touch()
    elif condition == 'adoption':
        (folder / 'session-adoption.json').touch()
    elif condition == 'context':
        state['gemini_rotation']['compact_pending'] = True
    elif condition == 'refusal_hold':
        state['blocked_reason'] = 'model_refusal'
    elif condition == 'provider_hold':
        state['worker_control_hold'] = {'session_id': 'saved'}
    journal(session, *events)
    ordinary = {'malformed', 'stale', 'active_job', 'account'}
    assert failover.guard(manager, 'w') == (condition in ordinary)
    deferred = {'active_tool', 'active_job', 'live_native', 'pause', 'stop', 'control', 'adoption'}
    scheduled = ordinary | deferred | {'tool_text'}
    assert ('gemini_outage' in state) == (condition in scheduled)
    assert state.get('retry_total', 0) == int(condition in scheduled)
    if condition == 'account':
        assert state['status'] == 'retrying' and state['token'] == 'saved'
        assert failover.choose(state, manager.routes) == 1
        assert 'blocked_reason' not in state


@pytest.mark.parametrize('gate', ['detached_job', 'control_request'])
def test_gated_outage_alerts_across_restart_and_rearms_after_clear(worker, monkeypatch, gate):
    import gemini_outage
    import worker_control

    manager, state, session = worker
    folder = session.transcript_path.parent.parent
    hold = folder / 'worker-control-request.json'
    if gate == 'control_request':
        hold.touch()
    job = gate == 'detached_job'
    monkeypatch.setattr(worker_control, 'has_jobs', lambda _: job)
    monkeypatch.setattr(failover.time, 'time', lambda: 1000)
    clock = [100]
    monkeypatch.setattr(failover.time, 'monotonic', lambda: clock[0])
    journal(session, result(NO_CHANNEL))
    state_path = folder / 'state.json'
    writes = []

    def persist(current):
        writes.append(current['status'])
        save(state_path, current)

    manager.persist = lambda name: persist(manager.states[name])
    assert failover.schedule(manager, 'w', session, SimpleNamespace(category='provider_unavailable'))
    incident = state['gemini_outage']
    restarted = Manager()
    restarted.run = manager.run
    restarted.states['w'] = read(state_path)
    restarted.persist = lambda name: persist(restarted.states[name])
    assert failover.guard(restarted, 'w') == (gate == 'detached_job')
    assert writes == ['retrying'] * (2 if gate == 'detached_job' else 1)
    state = restarted.states['w']
    assert state['gemini_outage'] == incident and state['retry_total'] == 1
    boundary = incident['started_at'] + SIX_HOURS
    gemini_outage.publish(restarted, 'w', now=boundary)
    outbox = folder / 'admin-outbox'
    assert not outbox.exists()
    gemini_outage.publish(restarted, 'w', now=boundary + 1)
    gemini_outage.publish(restarted, 'w', now=boundary + 200)
    queued, = outbox.iterdir()
    assert read(queued)['id'] == incident['id']
    hold.unlink(missing_ok=True)
    job = False
    clock[0] += 5
    assert failover.guard(restarted, 'w')
    assert state['token'] == 'saved' and state['retry_total'] == 1
    assert state['gemini_outage'] == incident


def test_incident_backoff_progress_and_durable_outbox(worker, monkeypatch):
    import gemini_outage

    manager, state, _ = worker
    clock = [1000]
    monkeypatch.setattr(failover.time, 'time', lambda: clock[0])
    failure = SimpleNamespace(category='infra_transient', resume_token='saved')
    state_file = manager.run / 'w/.runtime/state.json'
    manager.persist = lambda name: save(state_file, manager.states[name])
    for launch, (route, next_route, delay) in enumerate(
            [(0, 0, 10), (0, 1, 10), (1, 2, 10), (2, 0, 300)], 1):
        state['launches'] = launch
        failover.begin(state, manager.routes, route, 'carbon')
        session = failover.latest_launch(manager, 'w')
        session.transcript_path.parent.mkdir(parents=True, exist_ok=True)
        journal(session, result(UNAVAILABLE if launch == 1 else EMPTY))
        assert failover.schedule(manager, 'w', session, failure)
        assert failover.choose(state, manager.routes) == next_route
        assert state['next'] == clock[0] + delay
        state = manager.states['w'] = read(state_file)
        clock[0] += delay
    assert state['token'] == 'saved' and state['retry_total'] == 4
    incident = state['gemini_outage']
    assert incident['started_at'] == 1000
    outbox = state_file.parent / 'admin-outbox'
    boundary = incident['started_at'] + SIX_HOURS
    gemini_outage.publish(manager, 'w', now=boundary - 1)
    assert not outbox.exists()
    gemini_outage.publish(manager, 'w', now=boundary)
    assert not outbox.exists()
    with monkeypatch.context() as fault:
        def fail(*_):
            raise OSError('simulated enqueue failure')
        fault.setattr(gemini_outage.os, 'link', fail)
        with pytest.raises(OSError):
            gemini_outage.publish(manager, 'w', now=boundary + 1)
    restarted = Manager()
    restarted.run = manager.run
    restarted.states['w'] = read(state_file)
    gemini_outage.publish(restarted, 'w', now=boundary + 2)
    gemini_outage.publish(restarted, 'w', now=boundary + 100)
    event, = outbox.iterdir()
    assert read(event) == dict(version=1, kind='gemini_provider_outage', id=incident['id'],
                               worker='w', started_at=1000, queued_at=boundary + 2)
    assert event.stat().st_mode & 0o777 == 0o600
    resumed = restarted.states['w']
    resumed['launches'] += 1
    failover.begin(resumed, restarted.routes, 0, 'carbon')
    failover.event_evidence(resumed, {'event': 'result', 'result': {
        'status': 'SUCCESS', 'conversation_id': 'other', 'response': 'Hello'}}, boundary + 101)
    assert resumed['gemini_outage'] == incident
    failover.event_evidence(resumed, {'event': 'result', 'result': {
        'status': 'SUCCESS', 'conversation_id': 'saved', 'response': 'Hello'}}, boundary + 102)
    assert 'gemini_outage' not in resumed
    assert list(outbox.iterdir()) == [event]


def test_receiver_retries_until_ack(worker, capsys):
    import gemini_outage

    manager, state, _ = worker
    state['gemini_rotation']['started'] = 1000
    gemini_outage.start(state, 'saved', 1000)
    gemini_outage.publish(manager, 'w', now=1000 + SIX_HOURS + 1)
    args = [str(manager.run), 'w']
    gemini_outage.receiver_cli([*args, 'list'])
    queued, = json.loads(capsys.readouterr().out)
    gemini_outage.receiver_cli([*args, 'list'])
    assert json.loads(capsys.readouterr().out) == [queued]
    for _ in range(2):
        gemini_outage.receiver_cli([*args, 'ack', queued['id']])
    gemini_outage.publish(manager, 'w', now=1000 + SIX_HOURS + 200)
    gemini_outage.receiver_cli([*args, 'list'])
    assert json.loads(capsys.readouterr().out) == []


def test_long_launch_does_not_age_new_outage(worker, monkeypatch):
    import gemini_outage

    manager, state, session = worker
    launch_started = 100
    failure_observed = launch_started + SIX_HOURS + 1
    state['gemini_rotation']['started'] = launch_started
    monkeypatch.setattr(failover.time, 'time', lambda: failure_observed)
    journal(session, result(EMPTY))
    assert failover.schedule(manager, 'w', session, SimpleNamespace(category='infra_transient'))
    assert state['gemini_outage']['started_at'] == failure_observed
    gemini_outage.publish(manager, 'w', now=failure_observed + 1)
    assert not (session.transcript_path.parent.parent / 'admin-outbox').exists()


@pytest.mark.parametrize('diagnostic', [EMPTY, UNAVAILABLE, NO_CHANNEL],
                         ids=['empty400', 'unavailable503', 'no_channel503'])
def test_terminal_classifier_reports_provider_outage(worker, diagnostic):
    from recovery import ResearchManager

    manager, _, session = worker
    session.backend = 'gemini'
    journal(session, result(diagnostic))
    failure = ResearchManager._classify_cli_job_failure(manager, 'w', session)
    assert failure.category == 'provider_unavailable' and failure.is_retryable_infra


@pytest.mark.parametrize('condition', ['denial', 'account', 'auth', 'context', 'wrong_sid',
                                      'foreign_envelope', 'wrong_status', 'conflicting_status', 'stale', 'tool_text'])
def test_terminal_classifier_rejects_untrusted_503(worker, condition):
    from recovery import ResearchManager

    fixture, _, session = worker
    manager = ResearchManager.__new__(ResearchManager)
    manager.states = fixture.states
    session.backend = 'gemini'
    session.stderr_path = session.transcript_path.with_name('stderr.txt')
    session.transcript_idle_timeout_reason = None
    event = result(NO_CHANNEL)
    events = [event]
    if condition == 'denial':
        event['result']['denied_actions'] = ['fixture']
    elif condition == 'account':
        event['result']['response'] = 'Request is blocked due to the account restrictions for prohibited use policy'
    elif condition in ('auth', 'context'):
        message = 'API key expired' if condition == 'auth' else 'prompt is too long'
        event['result']['error'] = NO_CHANNEL.replace('no available channel for model gemini-4-neon', message)
    elif condition == 'wrong_sid':
        event['result']['conversation_id'] = 'other'
    elif condition == 'foreign_envelope':
        event['conversation_id'] = 'other'
    elif condition == 'wrong_status':
        event['result']['error'] = NO_CHANNEL.replace('Status: UNAVAILABLE', 'Status: UNKNOWN')
    elif condition == 'conflicting_status':
        event['result']['error'] = NO_CHANNEL.replace('Status: UNAVAILABLE', 'Status: UNKNOWN, Status: UNAVAILABLE')
    elif condition == 'stale':
        events.append({'event': 'step_update', 'step_update': {'step_type': 'agent_response'}})
    else:
        events = [{'event': 'step_update', 'step_update': {'step_type': 'tool', 'output': NO_CHANNEL}}]
    journal(session, *events)
    assert manager._classify_cli_job_failure('w', session).category != 'provider_unavailable'


def test_idle_controller_poll_retries_outbox_write(worker, monkeypatch):
    import gemini_outage
    from recovery import ResearchManager

    fixture, state, _ = worker
    manager = ResearchManager.__new__(ResearchManager)
    manager.run, manager.states = fixture.run, fixture.states
    manager.config = {**fixture.config, 'workers': [dict(fixture.worker('w'), name='w')]}
    manager.active_sessions = {}
    manager.probe = False
    state.update(status='blocked', blocked_reason='gemini_unclassified_failure')
    wall = [1000 + SIX_HOURS + 1]
    clock = [100]
    monkeypatch.setattr(gemini_outage.time, 'time', lambda: wall[0])
    monkeypatch.setattr(gemini_outage.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(manager, 'log', lambda *_: None)
    gemini_outage.start(state, 'saved', 1000)
    outbox = manager.run / 'w/.runtime/admin-outbox'
    with monkeypatch.context() as fault:
        def fail(*_):
            raise OSError('simulated enqueue failure')
        fault.setattr(gemini_outage.os, 'link', fail)
        manager.poll_cli_jobs()
    assert list(outbox.iterdir()) == []
    manager.poll_cli_jobs()
    assert list(outbox.iterdir()) == []
    clock[0] += 30
    manager.poll_cli_jobs()
    event, = outbox.iterdir()
    assert read(event)['id'] == state['gemini_outage']['id']
    assert state['status'] == 'blocked'
