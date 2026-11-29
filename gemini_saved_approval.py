"""Apply a root-reviewed recovery to one saved Gemini launch."""
import hashlib
import json
import os
import re
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path
import uuid

APPROVAL_DIRECTORY = os.environ.get('RSTATION_GEMINI_SAVED_APPROVAL_DIR')
LIMIT = 32 * 1024 * 1024
RECORD_LIMIT = 16384
OPEN = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


@contextmanager
def approval_directory(directory):
    # Follow the Claude fresh approval store's root ownership checks. Older
    # Gemini hosts can load this module without installing Claude controls.
    directory = Path(directory or '')
    if not directory.is_absolute() or '..' in directory.parts or directory == Path('/'):
        raise ValueError('Configure an absolute RSTATION_GEMINI_SAVED_APPROVAL_DIR.')
    with ExitStack() as stack:
        fd = None
        for part in directory.parts:
            fd = os.open(part, OPEN | os.O_DIRECTORY, dir_fd=fd)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            if info.st_uid != 0 or info.st_mode & 0o022:
                raise ValueError('Untrusted Gemini approval directory.')
        yield fd


def read_approval(filename, directory):
    with os.fdopen(os.open(filename, OPEN, dir_fd=directory), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o444:
            raise ValueError('Untrusted Gemini approval file.')
        data = stream.read(RECORD_LIMIT + 1)
    if len(data) > RECORD_LIMIT:
        raise ValueError('Oversized Gemini approval file.')
    return decode_record(data)


def integer(value, minimum=0, maximum=2**64-1):
    return type(value) is int and minimum <= value <= maximum


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate Gemini approval field.')
        result[key] = value
    return result


def decode_record(data):
    if len(data) > RECORD_LIMIT:
        raise ValueError('Oversized Gemini approval file.')
    return json.loads(data, object_pairs_hook=unique_fields)


def valid_record(record):
    if not isinstance(record, dict) or record.keys() != {
            'operation', 'workspace', 'sid', 'launch', 'journal_sha256', 'event_count',
            'input_step', 'prior_reply_step', 'prior_tool_steps'}:
        return False
    workspace = record['workspace']
    if not isinstance(workspace, dict) or workspace.keys() != {'path', 'device', 'inode'}:
        return False
    path, sid, tools = workspace['path'], record['sid'], record['prior_tool_steps']
    return (record['operation'] == 'recover_saved_gemini_turn'
            and isinstance(path, str) and 1 < len(path) <= 4096 and path.startswith('/')
            and path == str(Path(path)) and '..' not in Path(path).parts
            and not any(ord(char) < 32 for char in path)
            and integer(workspace['device']) and integer(workspace['inode'], 1)
            and isinstance(sid, str) and bool(re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', sid))
            and integer(record['launch'], 1) and integer(record['event_count'], 3)
            and isinstance(record['journal_sha256'], str)
            and bool(re.fullmatch('[0-9a-f]{64}', record['journal_sha256']))
            and integer(record['input_step'], 1)
            and integer(record['prior_reply_step'], maximum=record['input_step'] - 1)
            and isinstance(tools, list) and bool(tools)
            and all(integer(index, record['prior_reply_step'] + 1, record['input_step'] - 1)
                    for index in tools) and tools == sorted(set(tools)))


def approval_filename(work):
    return hashlib.sha256(os.fsencode(work)).hexdigest() + '.json'


def issue(record):
    if os.geteuid() != 0 or not valid_record(record):
        raise ValueError('Issuance requires root and reviewed Gemini approval metadata.')
    filename = approval_filename(record['workspace']['path'])
    with approval_directory(APPROVAL_DIRECTORY) as directory:
        try:
            existing = read_approval(filename, directory)
        except FileNotFoundError:
            existing = None
        if existing is not None:
            if existing != record:
                raise ValueError('Workspace already has a different Gemini approval.')
            return filename
        temp = '.approval-' + uuid.uuid4().hex
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
                     dir_fd=directory)
        try:
            with os.fdopen(fd, 'w') as stream:
                json.dump(record, stream)
                stream.flush()
                os.fchmod(stream.fileno(), 0o444)
                os.fsync(stream.fileno())
            try:
                os.link(temp, filename, src_dir_fd=directory, dst_dir_fd=directory,
                        follow_symlinks=False)
            except FileExistsError:
                if read_approval(filename, directory) != record:
                    raise ValueError('Workspace already has a different Gemini approval.') from None
            os.fsync(directory)
        finally:
            os.unlink(temp, dir_fd=directory)
    return filename


def approval_for(work, sid, launch):
    try:
        with approval_directory(APPROVAL_DIRECTORY) as fd:
            record = read_approval(approval_filename(work), fd)
        stat = work.stat()
        if (valid_record(record)
                and record['workspace'] == dict(path=str(work), device=stat.st_dev, inode=stat.st_ino)
                and record['sid'] == sid and record['launch'] == launch):
            return record
    except (OSError, ValueError, TypeError, RecursionError):
        pass
    return None


def reviewed_journal(path, approval):
    from antigravity import bare_retry_error, provider_account_error
    from gemini_failover import REFUSAL

    with path.open('rb') as stream:
        raw = stream.read(LIMIT + 1)
    if (len(raw) > LIMIT or not raw.endswith(b'\n')
            or hashlib.sha256(raw).hexdigest() != approval['journal_sha256']):
        return False
    events = [json.loads(line) for line in raw.split(b'\n')[:-1]]
    sid = approval['sid']
    if (len(events) != approval['event_count'] or events[0].get('event') != 'init'
            or events[0].get('conversation_id') != sid or events[-1].get('event') != 'result'):
        return False
    result = events[-1]['result']
    if (result.get('conversation_id') != sid or result.get('status') != 'SUCCESS'
            or result.get('error') or provider_account_error(result.get('response'))):
        return False
    input_step = approval['input_step']
    prior_reply = approval['prior_reply_step']
    tools, finished = {}, set()
    deltas = []
    reply = None
    reply_start = 0
    empty_error = None
    saw_input = False
    bare_error = None
    for event in events[1:-1]:
        if event.get('event') != 'step_update' or event.get('conversation_id', sid) != sid:
            return False
        step = event['step_update']
        kind, index, state = (step.get(key) for key in ('step_type', 'step_index', 'state'))
        if (step.get('conversation_id') != sid or not integer(index)
                or step.get('stop_reason') == 'refusal' or step.get('is_error') or step.get('denied_actions')
                or empty_error is not None and bare_error is None and kind != 'error_message'):
            return False
        if kind == 'user_input':
            if saw_input or state != 'DONE' or index != input_step or prior_reply not in finished:
                return False
            saw_input = True
        elif kind == 'agent_response':
            delta = step.get('text_delta', '')
            if (not isinstance(delta, str) or index in finished or reply not in (None, index)
                    or state not in ('ACTIVE', 'DONE', 'ERROR')
                    or (index <= input_step if saw_input else index != prior_reply)):
                return False
            if reply is None:
                reply_start = len(deltas)
            deltas.append(delta)
            reply = index
            if state == 'DONE':
                finished.add(index)
                reply = None
            elif state == 'ERROR':
                if (empty_error is not None or any(deltas[reply_start:])
                        or set(step) - {'conversation_id', 'step_index', 'state', 'step_type',
                                        'text_delta', 'duration_seconds'}):
                    return False
                empty_error = index
                reply = None
        elif kind == 'tool':
            if state not in ('ACTIVE', 'DONE') or tools.get(index) == 'DONE':
                return False
            info = step.get('tool_info', {})
            if (step.get('error') or info.get('error') or info.get('denied_actions')
                    or info.get('is_error') or info.get('isError')
                    or any(str(part.get('status', '')).upper() in ('DENIED', 'REFUSED', 'CANCELLED')
                           for part in (step, info))):
                return False
            tools[index] = state
        elif kind == 'error_message':
            if (not saw_input or bare_error is not None or empty_error != index - 1
                    or not bare_retry_error(step)):
                return False
            bare_error = index
        elif kind not in ('system_message', 'checkpoint') or state != 'DONE':
            return False
    response = ''.join(deltas)
    return (saw_input and bare_error is not None and reply is None and max(finished) > bare_error
            and all(state == 'DONE' for state in tools.values())
            and sorted(index for index in tools if index < input_step) == approval['prior_tool_steps']
            and bool(response.strip()) and response == result.get('response')
            and result.get('stop_reason') != 'refusal' and not result.get('is_error')
            and not result.get('denied_actions')
            and not REFUSAL.match(response.lstrip()))


def recover(manager, name, path):
    from common import pid_token, read
    from live_watchdog import group_has_work
    from worker_control import has_jobs

    state = manager.states[name]
    sid, launch = state.get('token'), state.get('launches')
    rotation = state['gemini_rotation']
    folder = manager.run / name / '.runtime'
    if (not isinstance(sid, str) or len(sid) != 36 or not integer(launch, 1)
            or rotation.get('saved_recovery_launch') == launch
            or state.get('status') != 'blocked' or state.get('blocked_reason') != 'gemini_unclassified_failure'
            or state.get('session_unavailable') or state.get('fresh_session') or state.get('worker_control_hold')
            or rotation.get('compact_launch') or rotation.get('compact_pending')
            or state.get('last_failure_category') in ('model_refusal', 'session_unavailable')
            or any(state.get(key, {}).get('failure_category') in ('model_refusal', 'session_unavailable')
                   for key in ('worker_control', 'session_adoption'))
            or state.get('session_adoption', {}).get('status') in ('pending', 'running', 'interrupted')
            or (manager.run / 'STOP').exists() or any(os.path.lexists(folder / entry) for entry in
                ('PAUSE', 'worker-control-request.json', 'session-adoption.json'))):
        return False
    try:
        if str(uuid.UUID(sid)) != sid:
            return False
        work = folder.parent.resolve(strict=True)
        approval = approval_for(work, sid, launch)
        if approval is None:
            return False
        native = read(folder / 'live_input.json', {})
        group = state.get('last_process_group')
        if ((native.get('pid') and pid_token(native['pid']))
                or (group and group_has_work(group, set()))
                or has_jobs(work)):
            return False
        store = work / '.home/.gemini/antigravity-cli/conversations' / (sid + '.db')
        if (not store.is_file() or store.is_symlink() or not store.resolve().is_relative_to(work)
                or path.is_symlink() or path.parent.is_symlink() or path.resolve() != path.absolute()
                or not reviewed_journal(path, approval)):
            return False
        with store.open('rb') as stream:
            if stream.read(16) != b'SQLite format 3\x00':
                return False
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return False
    rotation['saved_recovery_launch'] = launch
    state.pop('blocked_reason', None)
    state.update(status='continuing', next=0)
    return True


if __name__ == '__main__':
    import sys

    try:
        if os.geteuid() != 0:
            raise ValueError()
        print(issue(decode_record(sys.stdin.buffer.read(RECORD_LIMIT + 1))))
    except (OSError, ValueError, TypeError, RecursionError):
        raise SystemExit('Gemini approval issuance failed. Check root privileges and reviewed metadata.') from None
