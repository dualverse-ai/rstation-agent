import json
import os
import time
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from common import read, save
import gemini_failover
from gemini_outage import pending
import recovery
import route_success
from recovery import ResearchManager
from station.workers.job_manager import CliJobFailure
from main import parser, build_config
from test_workers import drain
from providers import ordered

NAME = "gemini_1"
OLD = "65ae01e2-ee55-4315-8025-76b4d32195cf"
NEW = "9e8d60a0-626c-4823-ae9b-eed9cf7bf5aa"
OTHER = "1c57c9b0-d139-4977-ab50-c69748a6b1db"

@pytest.fixture
def slot(tmp_path):
    run = tmp_path / 'test_run'
    work = run / NAME
    folder = work / '.runtime'
    options = parser().parse_args(['start', 'test_problem', '--name', 'test_run',
                                   '--codex', '0', '--claude', '0', '--gemini', '1'])
    config = build_config(options, {'category': 'closed_ended'})
    config.update(live_input=True, gemini_context_tokens=500000)
    save(run / 'run.json', config)
    binary = tmp_path / 'mock-agt'
    binary.write_text('#!' + sys.executable + '\n' + f'''
import json, os, pathlib, sys
args = sys.argv[1:]
resume = '--conversation' in args
prompt = sys.stdin.readline()
if not prompt:
    sys.exit(1)
work = pathlib.Path.cwd()
(work / ('resume.json' if resume else 'fresh.json')).write_text(json.dumps(dict(
    args=args, cwd=str(work), home=os.environ['HOME'], prompt=prompt)))
sid = args[args.index('--conversation') + 1] if resume else {NEW!r}
mode = (work / 'mock-mode').read_text() if (work / 'mock-mode').exists() else ''
if not resume:
    with (work / 'fresh-starts').open('a') as count:
        count.write('started\\n')
    if mode == 'missing':
        sys.exit(1)
    if mode == 'old':
        sid = {OLD!r}
    if mode == 'conflict':
        print(json.dumps(dict(event='init', conversation_id=sid,
                              result=dict(conversation_id={OTHER!r}))), flush=True)
        sys.exit(1)
print(json.dumps(dict(event='init', conversation_id=sid)), flush=True)
if mode == 'outage' and not resume:
    print(json.dumps(dict(event='result', result=dict(conversation_id=sid, status='ERROR',
        finished_reason='error', response='', error='HTTP 503 Service Unavailable'))), flush=True)
    sys.exit(1)
print(json.dumps(dict(event='result', result=dict(conversation_id=sid, status='SUCCESS', response='Hello'))), flush=True)
''')
    binary.chmod(0o700)
    env = dict(PATH=os.defpath, ANTIGRAVITY_BIN_PATH=str(binary),
               RSTATION_WORKER_GEMINI_API_KEY='fake-primary',
               RSTATION_WORKER_GEMINI_BASE_URL='http://127.0.0.1:1',
               RSTATION_WORKER_GEMINI_BACKUP_API_KEY='fake-backup',
               RSTATION_WORKER_GEMINI_BACKUP_BASE_URL='http://127.0.0.1:2')
    save(folder / 'state.json', dict(spawn=1, resumes=0, launches=1, token=OLD, next=0,
         route_count=0, route_index=1, status='blocked', blocked_reason='gemini_unclassified_failure'))
    manager = ResearchManager(run, config, env)
    state = manager.states[NAME]
    routes = manager.provider_pool(NAME)
    state['gemini_rotation'] = dict(key=routes[1].name, next_key=routes[0].name,
                                    session=OLD, await_idle=True, compact_pending=True)
    manager.persist(NAME)
    try:
        yield manager, config, env, work
    finally:
        manager.close()


@pytest.fixture
def ladder(slot, monkeypatch):
    manager, config, _, work = slot
    state = manager.states[NAME]
    state.pop('blocked_reason', None)
    state.pop('gemini_rotation', None)
    state.update(status='retrying', next=0)
    clock = [100000.0]
    monkeypatch.setattr(recovery.time, 'time', lambda: clock[0])
    return manager, config, work, clock


def fail(manager, name, message='transient stream interruption', *, sid=None, backend='gemini', stop=None):
    state = manager.states[name]
    sid = sid or state['token']
    state['launches'] += 1
    directory = manager.run/name/'.runtime'/f"launch_{state['launches']:06d}"
    directory.mkdir(parents=True, exist_ok=True)
    transcript = directory/'transcript.jsonl'
    if backend == 'gemini':
        routes = manager.provider_pool(name)
        pool = routes
        selected = ordered(pool, state, recovery.time.time())[0]
        index = pool.index(selected)
        state.update(launch_route_id=selected.name,
                     launch_route_pool=manager._recovery_routes(name, pool), launch_resume_token=sid)
        gemini_failover.begin(state, pool, index, manager.worker(name)['model'])
        row = dict(event='result', result=dict(conversation_id=sid, response='', status='ERROR',
                                                finished_reason='error', error=message))
    else:
        row = dict(type='result', session_id=sid, is_error=True, stop_reason=stop, result=message)
    transcript.write_text(json.dumps(row)+'\n')
    stderr = directory/'stderr.log'
    stderr.write_text('')
    session = SimpleNamespace(backend=backend, transcript_path=str(transcript),
                              stderr_path=str(stderr), run_dir=str(directory), process=None, transcript_idle_timeout_reason=None)
    failure = manager._classify_cli_job_failure(name, session)
    failure.resume_token = sid
    manager._schedule_cli_job_fresh_attempt(name, session, failure)
    return session


def add_sibling(manager, config):
    other = 'gemini_2'
    config['workers'].append(dict(config['workers'][0], name=other))
    manager.states[other] = dict(manager.states[NAME], token='sibling-conversation')
    return other


@pytest.mark.parametrize('reason', ['gemini_unclassified_failure', 'model_refusal',
                                   'worker_control_failed', 'gemini_compaction_failed',
                                   'gemini_context_limit', 'session_unavailable'])
def test_legacy_holds_retry_after_load_and_poll(ladder, slot, reason):
    manager, config, work, clock = ladder
    _, _, env, _ = slot
    folder = work/'.runtime'
    state = manager.states[NAME]
    state.update(status='blocked', blocked_reason=reason, next=clock[0]-16*3600)
    manager.persist(NAME)
    loaded = ResearchManager(manager.run, config, env)
    state = loaded.states[NAME]
    assert state['status'] == 'retrying'
    assert state['token'] == OLD
    state.update(status='blocked', blocked_reason=reason, next=clock[0]-16*3600)
    loaded._after_cli_job_poll()
    assert 'blocked_reason' not in state
    fail(loaded, NAME)
    fail(loaded, NAME)
    assert state['status'] == 'retrying' and state['token'] == OLD
    pool = loaded.provider_pool(NAME)
    assert ordered(pool, state, clock[0])[0].name == pool[1].name
    assert ordered(pool, state, clock[0] + recovery.providers.RETRY_FIRST_SECONDS)[0].name == pool[0].name
    assert not list(pending(folder/'admin-outbox', NAME))


@pytest.mark.parametrize('message', ['Insufficient account balance', 'insufficient balance', 'account disabled'])
def test_relay_403_rotates_in_saved_session(ladder, message):
    manager, _, _, _ = ladder
    state = manager.states[NAME]
    error = f'agent executor error: generating and executing: Error 403, Message: {message}, Status: PERMISSION_DENIED, Details: []'
    fail(manager, NAME, error)
    assert state['status'] == 'retrying'
    assert state['token'] == OLD
    assert ordered(manager.provider_pool(NAME), state, recovery.time.time())[0].name == manager.provider_pool(NAME)[1].name


def test_all_routes_down_then_recover_in_both_saved_sessions(ladder):
    manager, config, _, clock = ladder
    other = add_sibling(manager, config)
    tokens = {name: manager.states[name]['token'] for name in (NAME, other)}
    sessions = {}
    for _ in range(25):
        for name in tokens:
            sessions[name] = fail(manager, name, 'HTTP 503 Service Unavailable')
            state = manager.states[name]
            assert state['token'] == tokens[name]
            assert 'session_recovery' not in state
            assert state['next'] > clock[0]
        clock[0] += 600
    for name, token in tokens.items():
        session = sessions[name]
        result = dict(event='result', result=dict(status='SUCCESS', conversation_id=token,
                                                  response='Recovered'))
        with open(session.transcript_path, 'w') as stream:
            stream.write(json.dumps(result)+'\n')
        assert manager.completed(session)
        manager._on_cli_job_completed(name, session, 0)
        assert manager.states[name]['token'] == token
        assert manager.states[name]['last_success'] == clock[0]


@pytest.mark.parametrize('wait', [
    'retry', 'compaction', 'live_child', 'write_tool', 'corrupt', 'unanchored', 'live_job', 'foreign',
])
def test_due_resume_checks_previous_launch(ladder, wait):
    import subprocess

    manager, config, work, clock = ladder
    config['workers'][0]['model'] = 'gemini-test'
    config.update(live_input=False, research_proxy=None, platform_proxy=None, model_api_proxy='direct')
    save(manager.run/'run.json', config)
    binary = Path(manager.env['ANTIGRAVITY_BIN_PATH'])
    binary.write_text(f'#!{sys.executable}\n' + """
import json
from pathlib import Path
import sys
sid = sys.argv[sys.argv.index('--conversation') + 1]
Path('resumed.json').write_text(json.dumps([sid, sys.argv[sys.argv.index('-p') + 1]]))
print(json.dumps(dict(event='result', result=dict(conversation_id=sid, status='SUCCESS', response='Recovered'))))
""")
    leader = subprocess.Popen([sys.executable, '-c', '''
import subprocess, sys
p = subprocess.Popen(['/bin/sleep', '60'])
print(p.pid, flush=True)
sys.stdin.read()
'''], start_new_session=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    child = int(leader.stdout.readline())
    leader.stdin.close()
    leader.wait(timeout=5)
    leader.stdout.close()
    try:
        if wait != 'live_child':
            os.kill(child, 15)
            deadline = time.monotonic() + 5
            from live_watchdog import group_has_work
            while group_has_work(leader.pid, set()) and time.monotonic() < deadline:
                time.sleep(.01)
        state = manager.states[NAME]
        state.update(launches=2309, last_process_group=leader.pid, pid=None,
                     status='retrying', next=clock[0]-1)
        rotation = state.setdefault('gemini_rotation', {})
        rotation['compact_launch' if wait == 'compaction' else 'await_idle'] = (
            '2309' if wait == 'compaction' else True)
        tool = 'run_command' if wait in ('retry', 'compaction', 'live_child') else 'write_to_file'
        sid = OTHER if wait == 'foreign' else OLD
        event = dict(step_update=dict(step_type='tool', tool_name=tool, state='ACTIVE',
                                     step_index=42899, conversation_id=sid))
        journal = work/'.runtime/launch_002309/transcript.jsonl'
        journal.parent.mkdir()
        journal.write_text(json.dumps(event)+'\n'+json.dumps(dict(type='watchdog', action='resume_native'))+'\n')
        if wait in ('corrupt', 'live_job', 'foreign'):
            with journal.open('ab') as stream:
                stream.write(b'{"truncated":')
        if wait == 'unanchored':
            with journal.open('ab') as stream:
                for _ in range(33):
                    stream.write(b' ' * (1024 * 1024 - 1) + b'\n')
        if wait == 'live_job':
            from common import pid_token
            save(work/'.runtime/gpu-jobs/test.json', dict(pid=os.getpid(), token=pid_token(os.getpid())))
        manager._record_pending_tools(NAME, event, 'gemini')
        assert manager.pending_tools[NAME] == {42899}
        manager.poll_cli_jobs()
        if wait in ('live_child', 'live_job'):
            assert not manager.launch_cli_job(NAME)
            assert manager.pending_tools[NAME] == {42899}
            assert rotation['await_idle'] and state['launches'] == 2309
            assert state['status'] == 'retrying' and state['token'] == OLD
            return
        if wait == 'foreign':
            assert not manager.launch_cli_job(NAME)
            assert state['blocked_reason'] == 'session_identity_conflict' and state['token'] == OLD
            assert [event['kind'] for event in pending(work/'.runtime/admin-outbox', NAME)] == [
                'session_identity_conflict',
            ]
            return
        assert manager.launch_cli_job(NAME)
        drain(manager)
        assert read(work/'resumed.json') == [OLD, 'Continue your research.']
        assert state['status'] == 'continuing'
        assert not manager.pending_tools[NAME]
        assert 'await_idle' not in rotation and 'compact_launch' not in rotation
    finally:
        try:
            os.kill(child, 15)
        except ProcessLookupError:
            pass


def test_unlaunched_worker_after_controller_change(ladder, slot):
    manager, config, work, _ = ladder
    _, _, env, _ = slot
    save(work/'.runtime/state.json', dict(spawn=0, resumes=0, launches=0, token=None, next=0))
    restarted = ResearchManager(manager.run, config, env)
    restarted._after_cli_job_poll()
    assert restarted._load_cli_job_state(NAME).fresh_launch_eligible


def test_native_refusal_alerts_and_stays_held(ladder):
    manager, config, work, clock = ladder
    config['workers'][0]['kind'] = 'claude'
    fail(manager, NAME, 'Request refused', backend='claude', stop='refusal')
    state = manager.states[NAME]
    assert state['blocked_reason'] == 'model_refusal'
    assert [event['kind'] for event in pending(work/'.runtime/admin-outbox', NAME)] == ['model_refusal']
    clock[0] += 7200
    manager._after_cli_job_poll()
    assert state['token'] == OLD and 'session_recovery' not in state


def test_gemini_refusal_survives_expired_legacy_deadline(ladder, slot):
    manager, config, work, clock = ladder
    _, _, env, _ = slot
    fail(manager, NAME, 'Model refused under its safety policy')
    state = manager.states[NAME]
    assert state['blocked_reason'] == 'model_refusal'
    state['next'] = clock[0] - 1
    manager.persist(NAME)
    restarted = ResearchManager(manager.run, config, env)
    try:
        restarted._after_cli_job_poll()
        assert restarted.states[NAME]['blocked_reason'] == 'model_refusal'
        assert restarted.states[NAME]['token'] == OLD
        assert not restarted.launch_cli_job(NAME)
        assert [event['kind'] for event in pending(work/'.runtime/admin-outbox', NAME)] == ['model_refusal']
    finally:
        restarted.close()


def test_reasoning_notice_uses_existing_retry_path(ladder):
    manager, _, _, clock = ladder
    failure = CliJobFailure('reasoning_notice_pending', True, 'notice')
    manager._schedule_cli_job_fresh_attempt(NAME, None, failure)
    state = manager.states[NAME]
    assert state['next'] == clock[0]+5
    assert state['token'] == OLD and 'blocked_reason' not in state


def test_hour_of_failures_with_healthy_sibling_archives_old_session(ladder, slot):
    manager, config, work, clock = ladder
    other = add_sibling(manager, config)
    (work/'CONTINUATION.md').write_text('Saved research')
    session = fail(manager, NAME)
    clock[0] += 3601
    sibling = manager.states[other]
    sibling.update(last_success=clock[0]-1, last_success_routes=['different-routes'])
    fail(manager, NAME)
    state = manager.states[NAME]
    assert state['token'] == OLD
    manager._on_cli_job_completed(other, session, 0)
    fail(manager, NAME)
    assert state['token'] is None
    archive = work/state['session_recovery']['archive']
    assert archive.parent == work/'.runtime/session-recovery'
    assert read(archive/'state.json')['token'] == OLD
    assert (archive/'CONTINUATION.md').read_text() == 'Saved research'
    assert manager._load_cli_job_state(NAME).resume_token is None
    _, _, environment, _ = slot
    config['workers'].pop()
    restarted = ResearchManager(manager.run, config, environment)
    assert restarted._load_cli_job_state(NAME).resume_token is None


def test_identity_conflict_alerts_immediately(ladder):
    manager, _, work, _ = ladder
    fail(manager, NAME, sid='foreign-conversation')
    state = manager.states[NAME]
    assert state['blocked_reason'] == 'session_identity_conflict' and state['token'] == OLD
    events = list(pending(work/'.runtime/admin-outbox', NAME))
    assert [event['kind'] for event in events] == ['session_identity_conflict']
    manager._after_cli_job_poll()
    assert state['blocked_reason'] == 'session_identity_conflict'


@pytest.mark.parametrize('healthy', [False, True])
def test_host_peer_success_across_two_single_worker_rosters(ladder, slot, healthy):
    manager, config, work, clock = ladder
    _, _, environment, _ = slot
    folder = manager.run.parent/'.route-success'
    folder.mkdir(mode=0o1777)
    state = manager.states[NAME]
    (work/'CONTINUATION.md').write_text('Preserve these notes')
    # The roster's own past success cannot qualify as peer evidence.
    manager._record_route_success(NAME, clock[0])
    fail(manager, NAME)
    clock[0] += 3601
    peer_run = manager.run.parent/'peer'
    if healthy:
        peer = ResearchManager(peer_run, config, environment)
        peer.states[NAME]['token'] = 'other-conversation'
        session = fail(peer, NAME)
        with open(session.transcript_path, 'w') as stream:
            json.dump(dict(event='result', result=dict(conversation_id='other-conversation',
                                                       status='SUCCESS', response='Done')), stream)
        peer._on_cli_job_completed(NAME, session, 0)
        pool = manager._recovery_routes(NAME)
        record = folder/'peer.json'
        assert read(record) == {pool: clock[0]}
        assert record.stat().st_mode & 0o777 == 0o644
        peer.close()
    broken = folder/'corrupt.json'
    (manager.run.parent/'corrupt').mkdir()
    broken.write_text('{invalid')
    assert route_success.recent_peer(manager.run, manager._recovery_routes(NAME), clock[0], 3600) == healthy
    fail(manager, NAME)
    if healthy:
        assert state['token'] is None
        archive = work/state['session_recovery']['archive']
        assert read(archive/'state.json')['token'] == OLD
        assert (archive/'CONTINUATION.md').read_text() == 'Preserve these notes'
    else:
        assert state['token'] == OLD and state['status'] == 'retrying'
        assert 'session_recovery' not in state


def test_gemini_missing_session_requires_every_route(ladder):
    manager, _, work, clock = ladder
    state = manager.states[NAME]
    state.update(launch_resume_token=OLD, launch_route_pool=manager._recovery_routes(NAME))
    routes = manager.provider_pool(NAME)
    state['route_index'] = 0
    fail(manager, NAME, 'Conversation not found')
    assert state['token'] == OLD
    state['route_index'] = 1
    fail(manager, NAME, 'HTTP 503 Service Unavailable')
    assert state['token'] == OLD
    fail(manager, NAME, 'Conversation not found')
    if state['token'] is not None:
        fail(manager, NAME, 'Conversation not found')
    assert state['token'] is None and state['next'] == clock[0]
    assert read(work/state['session_recovery']['archive']/'state.json')['token'] == OLD


def test_outbox_test_alert_round_trip(ladder, capsys):
    from gemini_outage import receiver_cli

    manager, _, work, _ = ladder
    args = [str(manager.run), NAME]
    receiver_cli([*args, 'test'])
    identity = capsys.readouterr().out.strip()
    receiver_cli([*args, 'list'])
    rows = json.loads(capsys.readouterr().out)
    assert [(row['id'], row['kind']) for row in rows] == [(identity, 'test_alert')]
    receiver_cli([*args, 'ack', identity])
    assert not list(pending(work/'.runtime/admin-outbox', NAME))







def test_unreadable_peer_evidence(ladder, monkeypatch):
    manager, _, _, clock = ladder
    data = manager.run.parent
    peer = data / 'peer'
    peer.mkdir()
    (data / '.route-success').mkdir()
    pool = manager._recovery_routes(NAME)
    route_success.record(peer, pool, clock[0], 3600)
    original = route_success.os.open

    def open_file(path, *args, **kwargs):
        if Path(path).name == 'peer.json':
            raise PermissionError(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(route_success.os, 'open', open_file)
    assert not route_success.recent_peer(manager.run, pool, clock[0], 3600)
