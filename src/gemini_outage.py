"""Exact native outage evidence and a durable local notification outbox."""
import argparse
import json
import math
import os
from pathlib import Path
import re
import tempfile
import time
import uuid

from antigravity import provider_account_error
from common import NAME

_PREFIX = r'agent executor error: (?:generating and executing|pre-invocation hook: context summarization): '
_EMPTY = re.compile(
    _PREFIX + r'Error 400, Message: Generation ended without output\. '
    r'Gateway recovery is exhausted; this turn has failed \(EMPTY_NATIVE_RESPONSE: phase=validate, '
    r'upstream_http=200, grpc=0, frames=[0-9]{1,12}, received=[0-9]{1,12}B, empty=no_text\)\., '
    r'Status: INVALID_ARGUMENT, Details: \[map\[@type:type\.googleapis\.com/google\.rpc\.ErrorInfo '
    r'domain:gemini-app2api reason:GENERATION_FAILED\]\]')
_HTTP_503 = re.compile(_PREFIX + r'Error 503, ')
_UNAVAILABLE = re.compile(_HTTP_503.pattern + r'Message: (?:(?!, (?:Status|Details):)[^\r\n]){1,2048}, '
                          r'Status: UNAVAILABLE(?:, Details: \[\])?')
_REFUSAL = re.compile(r'\b(?:model refus(?:al|ed)|safety (?:policy|refus(?:al|ed))|safeguard|prohibited|'
                      r'policy.violation|blocklist|account.restriction(?:s)?)\b', re.I)
_NON_OUTAGE = re.compile(r'\b(?:unauthenticated|invalid.api.key|api.key (?:not valid|invalid|expired)|'
                         r'unauthorized|permission.denied|access.denied|context.limit|'
                         r'failed.precondition|resource.exhausted)\b', re.I)
ALERT_AGE = 21600
IDENTITY = re.compile(r'[a-f0-9]{32}')


def denied(result):
    return (any(result.get(field) for field in ('denied_actions', 'permission_denied', 'denied', 'refusal'))
            or any(str(result.get(field, '')).lower() in ('refusal', 'refused', 'denied', 'safety')
                   for field in ('status', 'stop_reason', 'finished_reason'))
            or any(_REFUSAL.search(str(result.get(field, ''))) for field in ('message', 'error'))
            or provider_account_error(result.get('response')))


def safe_result(result, sid):
    return (isinstance(sid, str) and bool(sid) and result.get('conversation_id') == sid
            and result.get('status') == 'ERROR' and result.get('finished_reason') == 'error'
            and isinstance(result.get('response'), str) and not denied(result)
            and not _NON_OUTAGE.search(str(result.get('error', ''))))


def candidate(result):
    error = result.get('error')
    return isinstance(error, str) and (bool(_HTTP_503.match(error)) or 'EMPTY_NATIVE_RESPONSE:' in error)


def matches(result, sid):
    error = result.get('error')
    return (safe_result(result, sid) and not result['response'].strip() and isinstance(error, str)
            and (_EMPTY.fullmatch(error) is not None or _UNAVAILABLE.fullmatch(error) is not None))


def start(state, sid, now):
    incident = state.get('gemini_outage')
    if incident and incident['session'] == sid:
        return False
    state['gemini_outage'] = dict(id=uuid.uuid4().hex, session=sid, started_at=now,
                                launch=state['launches'])
    return True


def close(state, sid):
    incident = state.get('gemini_outage')
    if incident and incident['session'] == sid and state.get('launches', 0) > incident['launch']:
        state.pop('gemini_outage')


def publish(manager, name, *, now=None):
    """Keep one immutable event per incident, including after receiver retries."""
    state = manager.states[name]
    incident = state.get('gemini_outage')
    if manager.probe:
        return
    now = time.time() if now is None else now
    reason = state.get('blocked_reason')
    if reason in ('model_refusal', 'session_identity_conflict'):
        identity = uuid.uuid5(uuid.NAMESPACE_URL, repr((str(manager.run), name, reason,
                              state.get('launches'), state.get('token')))).hex
        path = manager.run/name/'.runtime/admin-outbox'/(identity+'.json')
        if not path.exists():
            write_once(path, dict(version=1, kind=reason, id=identity, worker=name,
                                  started_at=now, queued_at=now))
        return
    if not incident or incident['session'] != state.get('token'):
        return
    identity, started = incident['id'], incident['started_at']
    if (not IDENTITY.fullmatch(identity) or not math.isfinite(started)
            or now - started <= ALERT_AGE):
        return
    folder = manager.run / name / '.runtime' / 'admin-outbox'
    path = folder / (identity + '.json')
    if path.exists():
        return
    kind = 'gemini_provider_outage' if manager.worker(name)['kind'] == 'gemini' else 'provider_outage'
    write_once(path, dict(version=1, kind=kind, id=identity,
                          worker=name, started_at=started, queued_at=now))


def write_once(path, value):
    folder = path.parent
    folder.mkdir(mode=0o700, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.event-', dir=folder)
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(value, stream)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            return
        directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        os.unlink(temporary)


def pending(folder, worker):
    for path in sorted(folder.glob('*.json')):
        if not IDENTITY.fullmatch(path.stem) or path.is_symlink() or not path.is_file():
            continue
        if path.with_suffix('.ack').exists():
            continue
        with path.open() as stream:
            event = json.loads(stream.read(4096))
        if (isinstance(event, dict)
                and event.keys() == {'version', 'kind', 'id', 'worker', 'started_at', 'queued_at'}
                and event['kind'] in ('gemini_provider_outage', 'provider_outage', 'model_refusal',
                                      'session_identity_conflict', 'test_alert')
                and (event['version'], event['id'], event['worker']) == (1, path.stem, worker)
                and all(type(event[key]) in (float, int) and math.isfinite(event[key])
                        for key in ('started_at', 'queued_at'))):
            yield event


def receiver_cli(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('run', type=Path)
    parser.add_argument('worker')
    actions = parser.add_subparsers(dest='action', required=True)
    actions.add_parser('list')
    actions.add_parser('test', help='Queue a labeled rollout test alert')
    ack = actions.add_parser('ack')
    ack.add_argument('id')
    args = parser.parse_args(argv)
    if not NAME.fullmatch(args.worker):
        parser.error('Invalid worker name.')
    folder = args.run / args.worker / '.runtime' / 'admin-outbox'
    try:
        if args.action == 'list':
            print(json.dumps(list(pending(folder, args.worker))))
        elif args.action == 'test':
            if not folder.parent.is_dir():
                parser.error('Worker runtime directory does not exist.')
            identity = uuid.uuid4().hex
            now = time.time()
            write_once(folder / (identity + '.json'), dict(version=1, kind='test_alert',
                       id=identity, worker=args.worker, started_at=now, queued_at=now))
            print(identity)
        else:
            if not IDENTITY.fullmatch(args.id):
                parser.error('Invalid incident ID.')
            event = folder / (args.id + '.json')
            if not event.is_file() or event.is_symlink():
                parser.error('Unknown incident.')
            write_once(event.with_suffix('.ack'), {'version': 1, 'id': args.id})
    except (OSError, ValueError, RecursionError):
        parser.exit(1, 'Outbox unavailable. Retry from the approved runtime account.\n')


if __name__ == '__main__':
    receiver_cli()
