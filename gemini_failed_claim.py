"""Reconcile a root-attested range of Gemini claims that never started."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import stat
import tempfile
import uuid

from common import pid_token
import gemini_failed_claim_permit as permits
from worker_control import base_settings, control_lock, effective_worker, fingerprint, has_jobs, write

REQUEST = 'gemini-failed-claim-request.json'
APPLIED = 'gemini_failed_claim_repair'
BLOCK = 'gemini_unclassified_failure'
RESUME_LIMIT = 14
LOG_LIMIT = 128 * 1024 * 1024
EVIDENCE_LIMIT = 2 * 1024 * 1024
RETRY = re.compile(r'(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) UTC Launch failed \(ValueError\); retrying in 30s\.')
PENDING_FILES = ('PAUSE', 'worker-control-request.json', 'worker-control-ready.json',
                 'session-adoption.json')
ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


@contextmanager
def regular(path):
    require(path.resolve(strict=True) == path, 'Evidence path changed or contains a symlink.')
    with os.fdopen(os.open(path, permits.READ), 'rb') as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode), 'Evidence must be a regular file.')
        yield stream, info


def evidence(path):
    with regular(path) as (stream, info):
        require(info.st_size <= EVIDENCE_LIMIT, 'Evidence file exceeds its size limit.')
        raw = stream.read(EVIDENCE_LIMIT + 1)
    require(len(raw) <= EVIDENCE_LIMIT, 'Evidence file exceeds its size limit.')
    return raw


def sync_dir(path):
    # Available on older controllers as well as the current launcher.
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def state_shape(state):
    from antigravity import provider_account_error
    from gemini_failover import REFUSAL

    rotation = state.get('gemini_rotation', {})
    claim, real = state.get('launches'), rotation.get('launch')
    sid = state.get('token')
    control, provider = state.get('worker_control', {}), state.get('providers', {})
    require(
        state.get('status') == 'blocked' and state.get('blocked_reason') == BLOCK
        and state.get('pid') is None and permits.canonical_uuid(sid)
        and type(state.get('resumes')) is int and state['resumes'] == RESUME_LIMIT
        and permits.integer(claim, 2) and permits.integer(real, 1)
        and 1 <= claim - real < RESUME_LIMIT
        and all(permits.integer(state.get(field)) for field in (
            'spawn', 'route_count', 'retry_total', 'api_retries'))
        and permits.integer(state.get('last_process_group'), 1)
        and rotation.get('session') == sid and permits.digest(rotation.get('key'))
        and rotation.get('next_key') == rotation['key']
        and rotation.get('successful_tool') is False and rotation.get('substantive_reply') is False
        and rotation.get('scheduled_launch') is None
        and control.get('session_id') == provider.get('session_id') == sid
        and permits.integer(control.get('revision'), 1) and permits.integer(provider.get('revision'), 1)
        and control.get('provider_route') is None,
        'State is not a supported pre-start Gemini claim gap.')
    require(not any(state.get(field) for field in (
        APPLIED, 'worker_control_hold', 'session_unavailable', 'fresh_session', 'session_adoption'))
        and not any(rotation.get(field) for field in ('compact_pending', 'compact_launch', 'await_idle'))
        and all(record.get('failure_category') is None for record in (control, provider))
        and state.get('last_failure_category') is None
        and not REFUSAL.search(str(state.get('last_error') or ''))
        and not provider_account_error(state.get('last_error')),
        'A hold, session conflict or pending recovery protects this worker.')
    return sid, claim, real


def check_idle(run, folder, state):
    from live_watchdog import group_has_work
    from supervision import sleeping

    require(not os.path.lexists(run / 'STOP')
            and not any(os.path.lexists(folder / name) for name in PENDING_FILES)
            and not sleeping(folder.parent), 'Worker is paused or has pending controls.')
    native_path = folder / 'live_input.json'
    native = permits.decode(evidence(native_path)) if os.path.lexists(native_path) else {}
    native_pid = native.get('pid')
    require(native_pid is None or permits.integer(native_pid, 1), 'Invalid native process record.')
    groups = {state['last_process_group'], native_pid} - {None}
    require(not (native_pid and pid_token(native_pid))
            and not any(group_has_work(group, set()) for group in groups)
            and not has_jobs(folder.parent), 'Worker still has a process, tool or job.')


def check_inventory(folder, real):
    for path in folder.glob('launch_*'):
        suffix = path.name.removeprefix('launch_')
        require(re.fullmatch(r'[0-9]+', suffix) is not None and int(suffix) <= real,
                'A launch artifact exists in or beyond the failed-claim range.')


def check_journal(raw, sid):
    from antigravity import provider_account_error
    from gemini_failover import HTTP_STATUS, REFUSAL

    require(raw.endswith(b'\n'), 'The prior native journal is incomplete.')
    events = [permits.decode(line) for line in raw.splitlines()]
    require(len(events) >= 4 and events[0].get('event') == 'init'
            and events[0].get('conversation_id') == sid and events[-1].get('event') == 'result',
            'The prior native journal lacks a complete same-session failure.')
    result = events[-1]['result']
    error = result.get('error', '')
    response = result.get('response')
    codes = HTTP_STATUS.findall(error)
    require(result.get('status') == 'ERROR' and result.get('conversation_id') == sid
            and bool(codes) and codes[0] == '503'
            and not REFUSAL.search(error) and not REFUSAL.search(str(response or ''))
            and not provider_account_error(response)
            and result.get('stop_reason') != 'refusal'
            and result.get('finished_reason') in (None, 'error')
            and not result.get('denied_actions'), 'The prior terminal event is not a reviewed provider failure.')
    kinds = []
    for event in events[1:-1]:
        step = event.get('step_update', {})
        kind = step.get('step_type')
        # This legacy repair supports the observed no-output, no-tool journal.
        require(event.keys() == {'event', 'step_update'} and event['event'] == 'step_update'
                and step.get('conversation_id') == sid and step.get('state') == 'DONE'
                and kind in ('user_input', 'system_message', 'error_message')
                and step.keys() <= {'conversation_id', 'state', 'step_type', 'step_index', 'duration_seconds'},
                'The prior journal includes unreviewed output or tool activity.')
        kinds.append(kind)
    require(kinds.count('user_input') == 1 and 'error_message' in kinds,
            'The prior journal lacks the expected native input and provider error.')


def console_hash(path, model, real, gap, backoff):
    digest = hashlib.sha256()
    tail = b''
    total = 0
    with regular(path) as (stream, info):
        require(info.st_size <= LOG_LIMIT, 'Console exceeds its size limit.')
        for chunk in iter(lambda: stream.read(128 * 1024), b''):
            total += len(chunk)
            require(total <= LOG_LIMIT, 'Console exceeds its size limit.')
            digest.update(chunk)
            tail = (tail + chunk)[-32768:]
        after = os.fstat(stream.fileno())
    require((info.st_size, info.st_mtime_ns) == (after.st_size, after.st_mtime_ns)
            and total == info.st_size and tail.endswith(b'\n'), 'Console changed while reading.')
    lines = tail.splitlines()[-(gap+1):]
    require(len(lines) == gap+1, 'Console lacks the complete failed-claim range.')
    anchor = rb'[0-9-]{10} [0-9:]{8} UTC Resuming ' + re.escape(model.encode()) + (
        rb'; provider [0-9]+/[0-9]+; launch_' + f'{real:06d}'.encode())
    require(re.fullmatch(anchor, lines[0]), 'Console is missing its prior real launch anchor.')
    failures = [RETRY.fullmatch(line.decode('ascii')) for line in lines[1:]]
    require(all(failures), 'Console lacks the consecutive legacy launch errors.')
    stamps = [datetime.strptime(match[1], '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc).timestamp()
              for match in failures]
    require(all(30 <= following - current <= 32 for current, following in zip(stamps, stamps[1:]))
            and type(backoff) in (float, int) and 29 <= backoff - stamps[-1] <= 32,
            'Console retry timing does not match the saved claim backoff.')
    return digest.hexdigest()


def store_identity(work, sid):
    store = work / '.home/.gemini/antigravity-cli/conversations' / (sid + '.db')
    with regular(store) as (stream, info):
        require(stream.read(16) == b'SQLite format 3\x00', 'The original Gemini store is not a SQLite file.')
    return {'device': info.st_dev, 'inode': info.st_ino, 'size': info.st_size}


def policy_identity(pool, environment):
    from gemini_failover import ROOT, filter_routes, key_id
    from gemini_stream import needs_tool_result_repair

    path = ROOT / 'gemini-routing.json'
    raw = evidence(path)
    policy = permits.decode(raw)
    routes = filter_routes(pool, expand=True)
    require(raw == evidence(path) and len(routes) == 1
            and policy.get('include_installation_profile') is True
            and policy.get('enabled') == [key_id(routes[0])]
            and needs_tool_result_repair(routes[0]['base_url'], environment),
            'The current policy must select one configured compatibility endpoint.')
    return sha(raw), key_id(routes[0])


def capture(run, name, request_id, *, environment=None, manager=None):
    """Read and verify evidence without changing any file."""
    from provider_control import operator_pool, registry

    require(permits.NAME.fullmatch(name) and permits.canonical_uuid(request_id),
            'Invalid worker name or request ID.')
    run = Path(run).resolve(strict=True)
    work, folder = run / name, run / name / '.runtime'
    require(folder.resolve(strict=True) == folder, 'Worker workspace identity changed.')
    workspace = work.stat()
    require(workspace.st_uid == os.geteuid() != 0, 'Use the unprivileged controller account.')
    raw = evidence(folder / 'state.json')
    state = permits.decode(raw)
    sid, claim, real = state_shape(state)
    if manager is not None:
        require(manager.states[name] == state and name not in manager.active_sessions
                and not manager.pending_tools.get(name), 'Controller state or active work changed.')
    check_idle(run, folder, state)
    check_inventory(folder, real)
    config = permits.decode(evidence(run / 'run.json'))
    base = base_settings(config, name)
    worker = effective_worker(base['worker'], state)
    control, providers = state['worker_control'], state['providers']
    require(worker['kind'] == 'gemini' and worker['model'] == state['gemini_rotation']['model']
            and fingerprint(base) == control['base_sha256']
            and control['pool_sha256'] == providers['pool_sha256'],
            'Worker, effective model or control identity changed.')
    registry_record = registry(run)['workers'].get(name)
    require(registry_record and registry_record['revision'] == providers['revision'],
            'Provider registry revision changed or is pending.')
    pool = operator_pool(run, name, state, manager.env if manager is not None else environment)
    require(fingerprint(pool) == providers['pool_sha256'], 'Provider pool identity changed.')
    if manager is not None:
        require(fingerprint(base_settings(manager.config, name)) == control['base_sha256']
                and fingerprint(manager.provider_pool(name)) == providers['pool_sha256'],
                'Controller configuration differs from the saved identity.')
    policy, route = policy_identity(pool, manager.env if manager is not None else
                                    os.environ if environment is None else environment)
    store = store_identity(work, sid)
    journal = evidence(folder / f'launch_{real:06d}' / 'transcript.jsonl')
    check_journal(journal, sid)
    console = console_hash(folder / 'console.log', worker['model'], real, claim - real, state.get('next'))
    record = dict(operation=permits.OPERATION, id=request_id, worker=name, uid=workspace.st_uid,
                  gid=pwd.getpwuid(workspace.st_uid).pw_gid, sid=sid, model=worker['model'],
                  workspace=dict(path=str(work), device=workspace.st_dev, inode=workspace.st_ino),
                  claim=claim, real_launch=real, store=store, state_sha256=sha(raw),
                  console_sha256=console, journal_sha256=sha(journal), base_sha256=control['base_sha256'],
                  pool_sha256=providers['pool_sha256'], provider_revision=providers['revision'],
                  control_revision=control['revision'], policy_sha256=policy, route_id=route)
    require(permits.valid_record(record), 'Evidence cannot be represented as a failed-claim permit.')
    return record, raw, state


def request_at(folder):
    path = folder / REQUEST
    if not os.path.lexists(path):
        return None
    request = permits.decode(evidence(path))
    require(isinstance(request, dict) and request.keys() == {'id'}
            and permits.canonical_uuid(request['id']), 'Invalid queued repair request.')
    return request['id']


def workspace_permit(folder, request_id, *, directory=None):
    permit = permits.load(request_id, directory=directory) if directory is not None else permits.load(request_id)
    work = folder.parent
    info = work.stat()
    identity = dict(path=str(work), device=info.st_dev, inode=info.st_ino)
    require(permit['id'] == request_id and permit['worker'] == work.name
            and permit['workspace'] == identity and work.resolve(strict=True) == work
            and permit['uid'] == info.st_uid == os.geteuid() != 0,
            'Permit belongs to a different worker.')
    return permit


def queue(run, name, request_id, environment):
    require(permits.NAME.fullmatch(name) and permits.canonical_uuid(request_id),
            'Invalid worker name or request ID.')
    run = Path(run).resolve(strict=True)
    folder = run / name / '.runtime'
    require(folder.resolve(strict=True) == folder and folder.stat().st_uid == os.geteuid() != 0,
            'Use the unprivileged controller account in the original workspace.')
    with control_lock(folder):
        permit = workspace_permit(folder, request_id, directory=environment.get('RSTATION_GEMINI_FAILED_CLAIM_DIR'))
        state = permits.decode(evidence(folder / 'state.json'))
        if APPLIED in state:
            _, expected = authenticated_correction(folder, state, permit)
            require(state == expected or state['launches'] > permit['claim'],
                    'The saved state differs from the committed repair.')
            return 'applied'
        existing = request_at(folder)
        require(existing in (None, request_id), 'A different repair request is pending.')
        record, _, _ = capture(run, name, request_id, environment=environment)
        require(record == permit, 'The current evidence differs from the reviewed permit.')
        if existing is None:
            write(folder, REQUEST, {'id': request_id})
            sync_dir(folder)
        return 'queued'


def archive(folder, request_id, raw):
    """An exclusive, durable copy of the exact state before the repair commit."""
    target = folder / f'gemini-failed-claim-{request_id}-before.json'
    fd, temporary = tempfile.mkstemp(dir=folder, prefix='.claim-audit-')
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, target)
        except FileExistsError:
            require(evidence(target) == raw and stat.S_IMODE(target.stat().st_mode) == 0o600,
                    'A different audit already exists for this request.')
        sync_dir(folder)
    finally:
        os.unlink(temporary)


def corrected_state(state, record):
    updated = dict(state)
    updated.pop('blocked_reason')
    updated['resumes'] -= record['claim'] - record['real_launch']
    updated[APPLIED] = {key: record[key] for key in (
        'id', 'sid', 'claim', 'real_launch', 'state_sha256', 'route_id', 'policy_sha256', 'store')}
    updated[APPLIED]['permit_sha256'] = fingerprint(record)
    return updated


def authenticated_correction(folder, state, permit):
    raw = evidence(folder / f"gemini-failed-claim-{permit['id']}-before.json")
    require(sha(raw) == permit['state_sha256'], 'The committed repair audit does not match the permit.')
    original = permits.decode(raw)
    sid, claim, real = state_shape(original)
    control, providers = original['worker_control'], original['providers']
    require((sid, claim, real) == (permit['sid'], permit['claim'], permit['real_launch'])
            and control['revision'] == permit['control_revision']
            and providers['revision'] == permit['provider_revision']
            and control['base_sha256'] == permit['base_sha256']
            and control['pool_sha256'] == providers['pool_sha256'] == permit['pool_sha256']
            and original['gemini_rotation']['model'] == permit['model'],
            'The archived state differs from the permitted incident.')
    expected = corrected_state(original, permit)
    require(state.get(APPLIED) == expected[APPLIED], 'The applied marker does not match the permit.')
    return original, expected


def finish(folder, request_id, status):
    write(folder, f'gemini-failed-claim-{request_id}-receipt.json', {'id': request_id, 'status': status})
    sync_dir(folder)
    (folder / REQUEST).unlink(missing_ok=True)
    sync_dir(folder)


def apply_pending(manager, name):
    """Consume a queued incident under the same lock as the normal launch."""
    folder = manager.run / name / '.runtime'
    if not os.path.lexists(folder / REQUEST):
        return True
    try:
        request_id = request_at(folder)
        if request_id is None:
            return True
        state = permits.decode(evidence(folder / 'state.json'))
        if APPLIED in state:
            permit = workspace_permit(folder, request_id)
            original, expected = authenticated_correction(folder, state, permit)
            require(state == expected and manager.states[name] in (original, expected),
                'Controller state differs from the committed repair.')
            sync_dir(folder)
            manager.states[name] = state
            finish(folder, request_id, 'applied')
            return True
    except ERRORS:
        return False

    try:
        permit = permits.load(request_id)
        record, raw, state = capture(manager.run, name, request_id, manager=manager)
        require(permit == record, 'The current evidence differs from the reviewed permit.')
    except ERRORS:
        try:
            finish(folder, request_id, 'rejected')
        except OSError:
            pass
        return False

    try:
        archive(folder, request_id, raw)
        require(evidence(folder / 'state.json') == raw, 'State changed during evidence verification.')
        updated = corrected_state(state, record)
        write(folder, 'state.json', updated)
        # Reflect the rename in memory before fsync or receipt I/O can fail.
        manager.states[name] = updated
        sync_dir(folder)
        finish(folder, request_id, 'applied')
        return True
    except ERRORS:
        # The pending request lets the next pass reconcile a completed rename.
        return False


def first_resume_allowed(manager, name, state, pool, decision):
    applied = state.get(APPLIED)
    if APPLIED not in state:
        return True
    from gemini_failover import ROOT, key_id

    folder = manager.run / name / '.runtime'
    try:
        # Once the native launch has advanced rotation, the repair is historical.
        if (state['launches'] > applied['claim']
                and state.get('gemini_rotation', {}).get('launch') == state['launches']):
            return True
        permit = workspace_permit(folder, applied['id'])
        _, expected = authenticated_correction(folder, state, permit)
        if state['launches'] > permit['claim']:
            return True  # A later ordinary claim already persisted.
        require(state == expected and permits.decode(evidence(folder / 'state.json')) == expected,
                'The first resume state differs from the committed repair.')
        check_idle(manager.run, folder, state)
        check_inventory(folder, permit['real_launch'])
        return (not manager.pending_tools.get(name) and decision.is_resume
                and decision.resume_token == state.get('token') == permit['sid']
                and store_identity(folder.parent, permit['sid']) == permit['store']
                and len(pool) == 1 and key_id(pool[0]) == permit['route_id']
                and sha(evidence(ROOT / 'gemini-routing.json')) == permit['policy_sha256'])
    except ERRORS:
        return False


def preserve_state_snapshot(folder, state):
    applied = state.get(APPLIED)
    return (os.path.lexists(folder / REQUEST)
            or isinstance(applied, dict) and state.get('launches') == applied.get('claim'))


def cli(argv):
    from common import safe_environment
    from main import run_dir

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('propose', 'queue'))
    parser.add_argument('run')
    parser.add_argument('worker')
    parser.add_argument('--request-id')
    args = parser.parse_args(argv)
    if os.geteuid() == 0:
        raise SystemExit('Run this command as the unprivileged controller account.')
    try:
        run = run_dir(args.run)
        if args.action == 'propose':
            record, _, _ = capture(run, args.worker, args.request_id or str(uuid.uuid4()),
                                   environment=safe_environment())
            print(json.dumps(record, indent=2))
        else:
            require(args.request_id is not None, 'Queue requires the reviewed request ID.')
            print(queue(run, args.worker, args.request_id, safe_environment()))
    except ERRORS:
        raise SystemExit('Failed-claim evidence or permit does not match the current worker. Check the private inputs and status.') from None
