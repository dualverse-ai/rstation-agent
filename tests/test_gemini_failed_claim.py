"""Scheduler and durable transaction coverage for a reviewed Gemini claim gap."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from test_antigravity import config, environment, prepare_workspaces, read, save
from common import pid_token
import gemini_failover as failover
import gemini_failed_claim as repair
import gemini_failed_claim_permit as permits
import recovery
import worker_control

NAME = 'gemini_1'
SID = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee'
REQUEST_ID = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeee1'
MODEL = 'gemini-fixture'
GAP = 13


@pytest.fixture
def incident(tmp_path, monkeypatch):
    run, installation = tmp_path / 'run', tmp_path / 'install'
    installation.mkdir()
    work = run / NAME
    folder = work / '.runtime'
    monkeypatch.setattr(failover, 'ROOT', installation)
    env = environment(tmp_path)
    env['RSTATION_GEMINI_TOOL_RESULT_HOSTS'] = 'provider.example'
    configuration = config(run)
    configuration['workers'][0]['model'] = MODEL
    save(run / 'run.json', configuration)
    prepare_workspaces(run, configuration)
    compatible_route = dict(base_url='https://provider.example', api_key='synthetic-key', http_proxy='', https_proxy='')
    old_route = {**compatible_route, 'base_url': 'https://previous.invalid', 'api_key': 'older-synthetic-key'}
    policy = {'enabled': [failover.key_id(compatible_route)], 'include_installation_profile': True}
    save(installation / 'gemini-routing.json', policy)
    pool_hash = worker_control.fingerprint([compatible_route, old_route])
    save(run / '.provider-control/providers.json', dict(
        revision=1, workers={NAME: dict(revision=1, after=[dict(compatible_route, id='first'),
                                                         dict(old_route, id='second')])}))
    timestamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
    state = dict(
        token=SID, pid=None, status='blocked', blocked_reason=repair.BLOCK,
        launches=3479, resumes=14, spawn=15, route_count=21, retry_total=3291,
        api_retries=9, last_process_group=2147483646,
        next=(timestamp + timedelta(seconds=30 * (GAP+1))).timestamp() + .25,
        gemini_rotation=dict(launch=3466, session=SID, model=MODEL,
                             key=failover.key_id(old_route), next_key=failover.key_id(old_route),
                             enabled=[failover.key_id(compatible_route), failover.key_id(old_route)],
                             successful_tool=False, substantive_reply=False),
        providers=dict(revision=1, session_id=SID, pool_sha256=pool_hash),
        worker_control=dict(revision=18, session_id=SID, provider_route=None, settings={'model': MODEL},
                            pool_sha256=pool_hash,
                            base_sha256=worker_control.fingerprint(worker_control.base_settings(configuration, NAME))),
    )
    save(folder / 'state.json', state)
    journal = folder / 'launch_003466' / 'transcript.jsonl'
    journal.parent.mkdir()
    events = [{'event': 'init', 'conversation_id': SID, 'init': {}}]
    for index, kind in enumerate(['user_input', 'system_message'] + ['error_message'] * 9):
        events.append({'event': 'step_update', 'step_update': dict(
            step_type=kind, state='DONE', conversation_id=SID, step_index=index)})
    events.append({'event': 'result', 'result': dict(
        conversation_id=SID, status='ERROR', error='Error 503, Message: temporarily unavailable',
        response='', finished_reason='error')})
    journal.write_text(''.join(json.dumps(event) + '\n' for event in events))
    lines = [f'{timestamp:%Y-%m-%d %H:%M:%S} UTC Resuming {MODEL}; provider 2/2; launch_003466']
    for i in range(1, GAP+1):
        at = timestamp + timedelta(seconds=30 * i)
        lines.append(f'{at:%Y-%m-%d %H:%M:%S} UTC Launch failed (ValueError); retrying in 30s.')
    console = folder / 'console.log'
    console.write_text('\n'.join(lines) + '\n')
    store = work / '.home/.gemini/antigravity-cli/conversations' / f'{SID}.db'
    store.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(store) as database:
        database.execute('CREATE TABLE fixture (item TEXT)')
    manager = recovery.ResearchManager(run, configuration, env)
    record, raw, state = repair.capture(run, NAME, REQUEST_ID, environment=env)
    monkeypatch.setattr(permits, 'load', lambda request_id: record if request_id == REQUEST_ID else None)
    yield SimpleNamespace(run=run, env=env, manager=manager, folder=folder, raw=raw, state=state,
                          policy=installation / 'gemini-routing.json', store=store, journal=journal,
                          console=console, record=record)
    manager.close()


def queue(incident):
    assert repair.queue(incident.run, NAME, REQUEST_ID, incident.env) == 'queued'


def audit(incident):
    return incident.folder / f'gemini-failed-claim-{REQUEST_ID}-before.json'


def receipt(incident):
    return read(incident.folder / f'gemini-failed-claim-{REQUEST_ID}-receipt.json')


def test_repair_and_next_scheduler_claim(incident, monkeypatch, detached_job):
    manager = incident.manager
    original_start = manager._start_cli_job_process
    committed = []
    prepared_args = []

    def open_process(session_id, spec, prepared):
        committed.append(read(incident.folder / 'state.json'))
        prepared_args.extend(prepared.command)
        return original_start(session_id, spec, prepared)

    monkeypatch.setattr(manager, '_start_cli_job_process', open_process)
    process, registration = detached_job(incident.folder)
    original_registration = registration.read_bytes()
    queue(incident)
    assert manager.launch_cli_job(NAME)
    assert process.poll() is None
    assert registration.read_bytes() == original_registration
    assert audit(incident).read_bytes() == incident.raw
    assert receipt(incident) == {'id': REQUEST_ID, 'status': 'applied'}
    assert repair.queue(incident.run, NAME, REQUEST_ID, incident.env) == 'applied'
    assert (incident.folder / 'launch_003480').is_dir()
    assert prepared_args[prepared_args.index('--conversation') + 1] == SID
    assert committed[0]['launches'] == 3480 and committed[0]['resumes'] == 2
    assert committed[0]['token'] == SID and committed[0]['spawn'] == 15


@pytest.mark.parametrize('where', ['archive', 'state', 'receipt'])
def test_repair_is_idempotent_across_interruption(incident, monkeypatch, where):
    queue(incident)
    manager = incident.manager
    archive_before = repair.archive
    write_before = repair.write
    finish_before = repair.finish

    def break_after(func):
        def wrapper(*args):
            func(*args)
            raise OSError('simulated interruption')
        return wrapper

    with monkeypatch.context() as fault:
        if where == 'archive':
            fault.setattr(repair, 'archive', break_after(archive_before))
        elif where == 'state':
            fault.setattr(repair, 'write', break_after(write_before))
        else:
            fault.setattr(repair, 'finish', lambda *args: (_ for _ in ()).throw(OSError('receipt')))
        assert not repair.apply_pending(manager, NAME)
    assert repair.apply_pending(manager, NAME)
    assert repair.apply_pending(manager, NAME)
    assert audit(incident).read_bytes() == incident.raw
    assert receipt(incident) == {'id': REQUEST_ID, 'status': 'applied'}
    actual = read(incident.folder / 'state.json')
    assert actual.pop(repair.APPLIED)['id'] == REQUEST_ID
    expected = dict(incident.state, resumes=1)
    expected.pop('blocked_reason')
    assert actual == expected
    assert repair.queue(incident.run, NAME, REQUEST_ID, incident.env) == 'applied'


def test_receipt_crash_replays_after_controller_restart_and_storage_check(incident, monkeypatch):
    queue(incident)
    with monkeypatch.context() as fault:
        def fail_receipt(*args):
            raise OSError('simulated receipt interruption')

        fault.setattr(repair, 'finish', fail_receipt)
        assert not repair.apply_pending(incident.manager, NAME)

    controller = recovery.ResearchManager(incident.run, incident.manager.config, incident.env)
    try:
        controller.check_storage()
        assert (incident.folder.parent / 'STORAGE_USAGE.txt').is_file()
        assert repair.apply_pending(controller, NAME)
        assert receipt(incident)['status'] == 'applied'
        controller.last_storage = 0
        controller.check_storage()
        assert controller.launch_cli_job(NAME)
        assert read(incident.folder / 'state.json')['resumes'] == 2
    finally:
        controller.close()


@pytest.mark.parametrize('forgery', [
    'missing_permit', 'wrong_permit', 'different_permit_evidence', 'marker', 'durable_state', 'audit',
])
def test_applied_replay_does_not_adopt_unauthenticated_state(incident, monkeypatch, forgery):
    folder, manager = incident.folder, incident.manager
    edited = repair.corrected_state(incident.state, incident.record)
    archived = incident.raw
    if forgery == 'missing_permit':
        def missing(request_id):
            raise FileNotFoundError(request_id)

        monkeypatch.setattr(permits, 'load', missing)
    elif forgery == 'wrong_permit':
        monkeypatch.setattr(permits, 'load', lambda _: {**incident.record, 'state_sha256': '0'*64})
    elif forgery == 'different_permit_evidence':
        monkeypatch.setattr(permits, 'load', lambda _: {**incident.record, 'console_sha256': '0'*64})
    elif forgery == 'marker':
        edited[repair.APPLIED]['claim'] -= 1
    elif forgery == 'durable_state':
        edited['resumes'] = 0
        manager.states[NAME] = edited  # A restarted controller may have read the forged state.
    elif forgery == 'audit':
        archived = (json.dumps({**incident.state, 'resumes': 13}) + '\n').encode()
        edited[repair.APPLIED]['state_sha256'] = repair.sha(archived)
    audit(incident).write_bytes(archived)
    save(folder / repair.REQUEST, {'id': REQUEST_ID})
    save(folder / 'state.json', edited)
    current = manager.states[NAME]

    assert not manager.launch_cli_job(NAME)
    assert manager.states[NAME] is current
    assert read(folder / 'state.json') == edited
    assert read(folder / repair.REQUEST) == {'id': REQUEST_ID}
    assert receipt(incident) is None
    with pytest.raises((ValueError, OSError)):
        repair.queue(incident.run, NAME, REQUEST_ID, incident.env)


@pytest.mark.parametrize('change', ['missing_permit', 'different_permit', 'claim'])
def test_first_resume_reauthenticates_the_applied_repair(incident, monkeypatch, change):
    queue(incident)
    assert repair.apply_pending(incident.manager, NAME)
    state = read(incident.folder / 'state.json')
    if change == 'missing_permit':
        def missing(request_id):
            raise FileNotFoundError(request_id)

        monkeypatch.setattr(permits, 'load', missing)
    elif change == 'different_permit':
        monkeypatch.setattr(permits, 'load', lambda _: {**incident.record, 'journal_sha256': '0'*64})
    elif change == 'claim':
        state[repair.APPLIED]['claim'] -= 1
        incident.manager.states[NAME] = state
        save(incident.folder / 'state.json', state)

    assert not incident.manager.launch_cli_job(NAME)
    assert read(incident.folder / 'state.json') == state
    assert not (incident.folder / 'launch_003480').exists()


@pytest.mark.parametrize('conflict', [
    'state', 'permit', 'store', 'policy', 'future_launch', 'refusal', 'account_policy',
    'hold', 'process', 'request', 'compaction', 'tools', 'console', 'journal',
])
def test_apply_fails_closed_for_changed_or_protected_evidence(incident, monkeypatch, conflict):
    queue(incident)
    folder, manager = incident.folder, incident.manager
    state = dict(incident.state)
    if conflict == 'state':
        state['api_retries'] += 1
    elif conflict == 'permit':
        monkeypatch.setattr(permits, 'load', lambda _: {**incident.record, 'control_revision': 17})
    elif conflict == 'store':
        replacement = incident.store.with_suffix('.replacement')
        replacement.write_bytes(incident.store.read_bytes())
        replacement.replace(incident.store)
    elif conflict == 'policy':
        save(incident.policy, {**read(incident.policy), 'include_installation_profile': False})
    elif conflict == 'future_launch':
        (folder / 'launch_003467').mkdir()
    elif conflict == 'refusal':
        state['last_error'] = 'model refusal'
    elif conflict == 'account_policy':
        lines = incident.journal.read_text().splitlines()
        terminal = json.loads(lines[-1])
        terminal['result']['response'] = 'Request is blocked due to the account restrictions for prohibited use policy'
        incident.journal.write_text('\n'.join(lines[:-1] + [json.dumps(terminal)]) + '\n')
    elif conflict == 'hold':
        state['worker_control_hold'] = {'session_id': SID, 'failure_category': 'model_refusal'}
    elif conflict == 'process':
        save(folder / 'live_input.json', {'pid': os.getpid(), 'token': pid_token(os.getpid())})
    elif conflict == 'request':
        save(folder / 'worker-control-request.json', {})
    elif conflict == 'compaction':
        state['gemini_rotation'] = {**state['gemini_rotation'], 'compact_pending': True}
    elif conflict == 'tools':
        manager.pending_tools[NAME] = {'fixture'}
    elif conflict == 'console':
        incident.console.write_bytes(incident.console.read_bytes() + b'stale\n')
    elif conflict == 'journal':
        incident.journal.write_bytes(incident.journal.read_bytes() + b'{}\n')
    save(folder / 'state.json', state)
    manager.states[NAME] = state
    assert not manager.launch_cli_job(NAME)
    assert receipt(incident)['status'] == 'rejected'
    assert read(folder / 'state.json') == state
    assert not audit(incident).exists()


def test_first_resume_requires_original_compatibility_policy(incident):
    queue(incident)
    assert repair.apply_pending(incident.manager, NAME)
    policy = read(incident.policy)
    save(incident.policy, {**policy, 'include_installation_profile': False})
    assert not incident.manager.launch_cli_job(NAME)
    assert read(incident.folder / 'state.json')['resumes'] == 1


def test_cli_proposal_is_read_only_and_valid(incident, monkeypatch, capsys):
    monkeypatch.setenv('RSTATION_AGENT_DATA', str(incident.run.parent))
    monkeypatch.setenv('RSTATION_GEMINI_TOOL_RESULT_HOSTS', 'provider.example')
    before = sorted(incident.folder.iterdir())
    repair.cli(['propose', incident.run.name, NAME, '--request-id', REQUEST_ID])
    assert json.loads(capsys.readouterr().out) == incident.record
    assert sorted(incident.folder.iterdir()) == before
    assert (incident.folder / 'state.json').read_bytes() == incident.raw


def test_manual_queue_reads_permit_store_from_dotenv(incident, tmp_path, monkeypatch, capsys):
    import common

    store = tmp_path / 'reviewed-permits'
    monkeypatch.setattr(common, 'ROOT', tmp_path)
    monkeypatch.setenv('RSTATION_AGENT_DATA', str(incident.run.parent))
    for key in ('RSTATION_MANAGED_ENVIRONMENT', 'RSTATION_GEMINI_FAILED_CLAIM_DIR',
                'RSTATION_GEMINI_TOOL_RESULT_HOSTS'):
        monkeypatch.delenv(key, raising=False)
    (tmp_path / '.env').write_text(f'RSTATION_GEMINI_FAILED_CLAIM_DIR={store}\n'
                                  'RSTATION_GEMINI_TOOL_RESULT_HOSTS=provider.example\n')

    def load(request_id, *, directory):
        assert request_id == REQUEST_ID and directory == str(store)
        return incident.record

    monkeypatch.setattr(permits, 'load', load)
    repair.cli(['queue', incident.run.name, NAME, '--request-id', REQUEST_ID])
    assert capsys.readouterr().out == 'queued\n'


def test_unprivileged_standalone_issuer_is_rejected(incident):
    script = Path(permits.__file__).resolve()
    proc = subprocess.run([sys.executable, '-IS', str(script), 'issue', '--attest-prestart'],
                          input=json.dumps(incident.record), text=True, capture_output=True)
    assert proc.returncode != 0 and 'Permit issuance rejected' in proc.stderr
    assert not proc.stdout
