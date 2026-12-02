import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from antigravity import STREAM_CANCELLED, completed_turn
from common import read, save
import gemini_failover as failover
from recovery import ResearchManager
from test_antigravity import config, drain, environment
from worker_control import process_requests, queue_request


def case(tmp_path, monkeypatch):
    monkeypatch.setattr(failover, 'ROOT', tmp_path)
    c, e = config(tmp_path), environment(tmp_path)
    c['workers'][0]['model'] = 'gemini-4-carbon'
    save(tmp_path / 'run.json', c)
    name, sid = 'gemini_1', 'synthetic-checkpoint-session'
    folder = tmp_path / name / '.runtime'
    save(folder / 'state.json', dict(spawn=1, resumes=0, launches=3, token=sid,
                                     next=0, route_count=0, status='continuing'))
    manager = ResearchManager(tmp_path, c, e)
    state = manager.states[name]
    failover.begin(state, manager.provider_pool(name), 0, manager.worker(name)['model'])
    state['gemini_rotation']['session'] = sid
    manager.persist(name)
    path = failover.latest_launch(manager, name).transcript_path
    path.parent.mkdir()
    events = [
        dict(event='init', conversation_id=sid),
        dict(event='step_update', step_update=dict(conversation_id=sid, step_type='user_input',
                                                    step_index=1, state='DONE')),
        dict(event='step_update', step_update=dict(conversation_id=sid, step_type='agent_response',
                                                    step_index=2, state='DONE', text_delta='A reply.')),
        dict(event='result', result=dict(conversation_id=sid, status='SUCCESS', response='A reply.')),
        dict(event='result', result=dict(conversation_id=sid, status='ERROR', response='A reply.',
                                         finished_reason='interrupted', error=STREAM_CANCELLED)),
    ]
    return manager, name, path, events


def write_journal(path, events):
    path.write_text(''.join(json.dumps(event) + '\n' for event in events))


def test_queued_model_change_survives_poll_and_replacement(tmp_path, monkeypatch, detached_job):
    manager, name, path, events = case(tmp_path, monkeypatch)
    assert completed_turn(events[:-1])
    assert not completed_turn(events)
    binary = Path(manager.env['ANTIGRAVITY_BIN_PATH'])
    wire = ''.join(json.dumps(event) + '\n' for event in events)
    binary.write_text(f'#!{sys.executable}\nimport time\ntime.sleep(.2)\nprint({wire!r}, end="")\n')
    assert manager.launch_cli_job(name)
    path = failover.latest_launch(manager, name).transcript_path
    request = queue_request(tmp_path, name, expected_revision=0, model='synthetic-model',
                            environment=manager.env)
    sid = manager.states[name]['token']
    drain(manager)
    original = path.read_bytes()
    assert original == wire.encode()
    assert manager.states[name]['status'] == 'retrying'
    assert read(path.parent.parent / 'worker-control-request.json')['id'] == request['id']
    c, e = manager.config, manager.env
    manager.close()
    manager = ResearchManager(tmp_path, c, e)
    folder = path.parent.parent
    process, registration = detached_job(folder)
    original_registration = registration.read_bytes()
    try:
        process_requests(manager)
        process_requests(manager)
        state = manager.states[name]
        assert state['token'] == sid
        assert state['last_error'] == STREAM_CANCELLED
        assert state['gemini_rotation']['cancelled_retry_sid'] == sid
        assert state['worker_control']['revision'] == 1
        assert manager.worker(name)['model'] == 'synthetic-model'
        assert read(folder / 'worker-control-receipt.json')['id'] == request['id']
        assert path.read_bytes() == original
        assert process.poll() is None and registration.read_bytes() == original_registration
        binary.write_text(f'''#!{sys.executable}
import json, sys
args = sys.argv
assert args[args.index('--conversation') + 1] == {sid!r}
assert args[args.index('--model') + 1] == 'gemini-api://synthetic-model'
print(json.dumps(dict(event='result', result=dict(
    conversation_id={sid!r}, status='SUCCESS', response='Resumed.'))))
''')
        assert manager.launch_cli_job(name)
        drain(manager)
        assert state['status'] == 'continuing' and state['token'] == sid
        assert process.poll() is None and registration.read_bytes() == original_registration
    finally:
        manager.close()


@pytest.mark.parametrize('variant', ['exact', 'foreign', 'mismatch', 'intervening', 'tool',
                                    'stale', 'refusal', 'missing', 'used', 'wrong_path'])
def test_cancellation_retry_is_exact_and_bounded(tmp_path, monkeypatch, variant):
    manager, name, path, events = case(tmp_path, monkeypatch)
    state = manager.states[name]
    sid = state['token']
    if variant == 'foreign':
        events[-2]['result']['conversation_id'] = 'other'
    if variant == 'mismatch':
        events[-2]['result']['response'] += ' '
    if variant == 'intervening':
        events.insert(-1, events[1])
    if variant == 'tool':
        events.insert(-2, dict(event='step_update', step_update=dict(
            conversation_id=sid, step_type='tool', step_index=3, state='ACTIVE')))
    if variant == 'stale':
        state['gemini_rotation']['launch'] -= 1
    if variant == 'refusal':
        events[-2]['result']['stop_reason'] = 'refusal'
    if variant == 'missing':
        state['session_unavailable'] = True
    if variant == 'used':
        state['gemini_rotation']['cancelled_retry_sid'] = sid
    write_journal(path, events)
    if variant == 'wrong_path':
        path = tmp_path / 'other.jsonl'
        write_journal(path, events)
    try:
        assert failover.schedule(manager, name, SimpleNamespace(transcript_path=path),
                                 SimpleNamespace(category='infra_transient', resume_token=sid))
        assert (state['status'] == 'retrying') == (variant == 'exact')
        if variant == 'exact':
            assert state['last_error'] == STREAM_CANCELLED
            assert state['gemini_rotation']['next_key'] == state['gemini_rotation']['key']
    finally:
        manager.close()
