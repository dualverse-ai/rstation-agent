import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import uuid

import pytest

from common import pid_token, read, save
from recovery import ResearchManager
from session_adoption import queue_adoption
from test_antigravity import config, drain, environment
from worker_control import base_settings, fingerprint


NAME = 'gemini_1'
SID = '11111111-2222-4333-8444-555555555555'
OTHER = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee'


@pytest.fixture
def interrupted(tmp_path):
    settings = config(tmp_path)
    settings['workers'][0]['model'] = 'gemini-4-carbon'
    settings['gemini_context_tokens'] = 300000
    env = environment(tmp_path)
    save(tmp_path / 'run.json', settings)
    work = tmp_path / NAME
    runtime = work / '.runtime'
    launch = runtime / 'launch_000003/transcript.jsonl'
    older = runtime / 'launch_000002/transcript.jsonl'
    for path in (launch, older):
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(dict(event='init', conversation_id=SID)) + '\n')
    with older.open('a') as stream:
        stream.write(json.dumps(dict(event='result', result=dict(
            status='SUCCESS', conversation_id=SID, response='Earlier unrelated success'))) + '\n')
    store = work / '.home/.gemini/antigravity-cli/conversations' / (SID + '.db')
    store.parent.mkdir(parents=True)
    with sqlite3.connect(store) as db:
        db.execute('CREATE TABLE evidence (id INTEGER)')
    manager = ResearchManager(tmp_path, settings, env)
    state = manager.states[NAME]
    state.update(status='paused', blocked_reason='session_adoption_interrupted',
                 spawn=1, launches=3, token=SID,
                 session_adoption=dict(id=str(uuid.uuid4()), session_id=SID, status='interrupted'),
                 worker_control=dict(session_id=SID, revision=2, settings={}, provider_route=None,
                                     base_sha256=fingerprint(base_settings(settings, NAME)),
                                     pool_sha256=fingerprint(manager.provider_pool(NAME))))
    manager.persist(NAME)
    pause = runtime / 'PAUSE'
    pause.touch()
    request = queue_adoption(tmp_path, NAME, SID)
    pause.unlink()
    native = Path(env['ANTIGRAVITY_BIN_PATH'])
    native.write_text(f'#!{sys.executable}\nimport json, sys\nfrom pathlib import Path\n'
                      f'assert sys.argv[sys.argv.index("--conversation") + 1] == {SID!r}\n'
                      'assert "--session-id" not in sys.argv\n'
                      'Path("native-called").write_text("once")\n'
                      f'print(json.dumps(dict(event="init", conversation_id={SID!r})))\n'
                      f'print(json.dumps(dict(event="result", result=dict(status="SUCCESS", '
                      f'conversation_id={SID!r}, response="Synthetic continuation."))))\n')
    manager.close()
    manager = ResearchManager(tmp_path, settings, env)
    try:
        yield manager, runtime, request, store, launch
    finally:
        manager.close()


def tick(manager):
    manager.poll_cli_jobs()
    return manager.launch_cli_job(NAME)


def test_queued_retry_launches_and_polls_same_sid(interrupted):
    manager, runtime, request, store, launch = interrupted
    before = {path: path.read_bytes() for path in (store, launch)}
    assert tick(manager)
    drain(manager)
    state = manager.states[NAME]
    assert state['token'] == SID and state['launches'] == 4
    assert state['session_adoption'] == dict(id=request['id'], session_id=SID, status='completed')
    assert not (runtime / 'session-adoption.json').exists()
    archive = read(runtime / 'session-adoption-history' / (request['id'] + '.json'))
    assert archive['previous_state']['blocked_reason'] == 'session_adoption_interrupted'
    assert all(path.read_bytes() == data for path, data in before.items())
    assert state['worker_control']['revision'] == 2
    assert not tick(manager)


@pytest.mark.parametrize('case', [
    'stale_launch', 'different_sid', 'stale_store', 'missing_store', 'workspace',
    'malformed', 'symlink', 'fifo', 'wrong_adoption', 'control_sid', 'refusal',
    'fresh', 'hold', 'pause', 'stop', 'queued_control', 'pending_provider', 'config',
    'pending_tool', 'missing_journal', 'journal_refusal', 'native_pid', 'process_group', 'gpu_job',
])
def test_retry_waits_or_rejects_without_launch(interrupted, case):
    manager, runtime, request, store, launch = interrupted
    state = manager.states[NAME]
    queue = runtime / 'session-adoption.json'
    run = manager.run
    process = None
    if case == 'stale_launch':
        request['expected_launches'] -= 1
    elif case == 'different_sid':
        request.update(session_id=OTHER, expected_token=OTHER)
    elif case == 'workspace':
        request['workspace']['inode'] += 1
    elif case == 'wrong_adoption':
        state['session_adoption']['session_id'] = OTHER
    elif case == 'control_sid':
        state['worker_control']['session_id'] = OTHER
    elif case == 'refusal':
        state['session_adoption']['failure_category'] = 'model_refusal'
    elif case == 'fresh':
        state['fresh_session'] = {}
    elif case == 'hold':
        state['worker_control_hold'] = dict(session_id=SID)
    elif case == 'stale_store':
        store.rename(store.with_suffix('.old'))
        store.write_bytes(store.with_suffix('.old').read_bytes())
    elif case == 'missing_store':
        store.unlink()
    elif case == 'pause':
        (runtime / 'PAUSE').touch()
    elif case == 'stop':
        (run / 'STOP').touch()
    elif case == 'queued_control':
        (runtime / 'worker-control-request.json').write_text('{}')
    elif case == 'pending_provider':
        save(run / '.provider-control/providers.json', dict(revision=1, workers={
            NAME: dict(revision=1),
        }))
    elif case == 'config':
        changed = read(run / 'run.json')
        changed['workers'][0]['model'] = 'synthetic-other-model'
        save(run / 'run.json', changed)
    elif case == 'pending_tool':
        with launch.open('a') as stream:
            stream.write(json.dumps(dict(event='step_update', step_update=dict(
                step_type='tool', step_index=1, state='ACTIVE'))) + '\n')
    elif case == 'missing_journal':
        launch.unlink()
    elif case == 'journal_refusal':
        with launch.open('a') as stream:
            stream.write(json.dumps(dict(event='result', result=dict(
                status='ERROR', denied_actions=['synthetic tool']))) + '\n')
    elif case in ('native_pid', 'process_group', 'gpu_job'):
        process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],
                                   start_new_session=True)
        if case == 'native_pid':
            save(runtime / 'live_input.json', dict(pid=process.pid, token='reused-pid'))
        elif case == 'process_group':
            state['last_process_group'] = process.pid
        else:
            save(runtime / 'gpu-jobs/test.json', dict(pid=process.pid, token=pid_token(process.pid)))
    save(queue, request)
    if case == 'malformed':
        queue.write_text('{')
    elif case == 'symlink':
        target = runtime / 'queue-target.json'
        queue.rename(target)
        queue.symlink_to(target)
    elif case == 'fifo':
        queue.unlink()
        os.mkfifo(queue)
    try:
        assert not tick(manager)
        assert state['token'] == SID and state['launches'] == 3
        assert state['blocked_reason'] in ('session_adoption_interrupted', 'session_adoption_conflict')
        assert not (runtime.parent / 'native-called').exists()
        assert not (runtime / 'session-adoption-history').exists()
    finally:
        if process is not None:
            process.terminate()
            process.wait(timeout=5)


def test_queue_cleanup_retries_after_state_commit(interrupted, monkeypatch):
    manager, runtime, request, _, _ = interrupted
    queue = runtime / 'session-adoption.json'
    unlink = Path.unlink

    def fail_once(path, *args, **kwargs):
        if path == queue:
            raise PermissionError('synthetic queue cleanup failure')
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, 'unlink', fail_once)
        assert not tick(manager)
    state = manager.states[NAME]
    assert state['session_adoption']['id'] == request['id']
    assert state['launches'] == 3 and queue.exists()
    assert tick(manager)
    drain(manager)
    assert state['launches'] == 4 and not queue.exists()
