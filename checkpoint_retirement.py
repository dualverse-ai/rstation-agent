"""Retire an adopted native launch at a held, child-free research checkpoint."""

from contextlib import ExitStack
import os
from pathlib import Path
import signal
import time

from common import alive, read
from live_adoption import adopt_session, uid
from live_watchdog import descendants, group_has_work, process


def completed_turn(path, kind):
    import json

    from antigravity import completed_turn as gemini_completed

    complete = False
    gemini_events = []
    with open(path) as stream:
        for line in stream:
            if not line.endswith('\n'):
                return False
            event = json.loads(line)
            if not isinstance(event, dict):
                continue
            event_type = event.get('type')
            if event_type in {'turn.started', 'turn.failed', 'error'}:
                complete = False
            if kind == 'codex' and event_type == 'turn.completed':
                complete = True
            if kind == 'claude':
                if event_type in {'user', 'assistant', 'stream_event'}:
                    complete = False
                if event_type == 'result':
                    complete = (not event.get('is_error') and event.get('subtype') == 'success'
                                and event.get('stop_reason') != 'refusal')
            if kind == 'gemini':
                step = event.get('step_update', {})
                if step.get('step_type') == 'user_input':
                    gemini_events = []
                    complete = False
                if step:
                    gemini_events.append(event)
                    if step.get('state') == 'ACTIVE':
                        complete = False
                if event.get('event') == 'result':
                    complete = gemini_completed([*gemini_events, event])
    return complete


def native_helpers(tree, native, kind):
    """Recognize the installed Codex helper with its native owner."""
    if kind != 'codex':
        return {}
    from controller_guard import native_child

    result = {}
    for pid, entry in tree.items():
        if (entry['parent'] != native or not native_child(entry)
                or Path(entry['args'][0]).name != 'codex-code-mode-host'
                or os.getsid(pid) != os.getsid(native)):
            continue
        binary = Path(os.readlink(f'/proc/{native}/exe')).with_name('codex-code-mode-host')
        if Path(f'/proc/{pid}/exe').samefile(binary):
            result[pid] = entry
    return result


def retirement_owners(wrapper, native, kind, owner):
    tree = descendants(wrapper[0])
    native_pid, native_token = native
    if (native_pid not in tree or tree[native_pid]['parent'] != wrapper[0]
            or tree[native_pid]['start'] != native_token):
        return None
    helpers = native_helpers(tree, native_pid, kind)
    allowed = {wrapper[0], native_pid, *helpers}
    groups = {wrapper[0], *(helper['group'] for helper in helpers.values())}
    if (set(tree) != {native_pid, *helpers}
            or any(uid(pid, helper['start']) != owner for pid, helper in helpers.items())
            or any(group_has_work(group, allowed) for group in groups)):
        return None
    return (wrapper, native, *((pid, helpers[pid]['start']) for pid in sorted(helpers)))


def retire(run, worker, state, request):
    from controller_guard import controller_signals, pending_tools, stopped

    work = run / worker['name']
    folder = work / '.runtime'
    ready_path = folder / 'worker-control-ready.json'
    request_path = folder / 'worker-control-request.json'
    session = adopt_session(run, worker)
    if session is None:
        return False
    wrapper = session.process.pid, session.process.token
    native = session.process.native
    ready = dict(request_id=request['id'], pid=wrapper[0], token=wrapper[1])
    owner = work.stat().st_uid
    owners = retirement_owners(wrapper, native, worker['kind'], owner)
    if owners is None:
        return False

    def verified():
        current = adopt_session(run, worker)
        return (current is not None and current.process.native == native
                and (current.process.pid, current.process.token) == wrapper
                and read(request_path) == request and read(ready_path) == ready
                and ready_path.stat().st_mtime_ns >= request_path.stat().st_mtime_ns
                and not (run / 'STOP').exists() and not (folder / 'PAUSE').exists()
                and not pending_tools(run, worker, state)
                and completed_turn(session.transcript_path, worker['kind'])
                and retirement_owners(wrapper, native, worker['kind'], owner) == owners)

    with ExitStack() as pins:
        try:
            signals = [pins.enter_context(controller_signals(*identity)) for identity in owners]
        except ProcessLookupError:
            return False
        if not verified() or any(process(pid)['state'] in {'T', 't'} for pid, _ in owners):
            return False
        frozen = []
        try:
            for identity, send in zip(owners, signals):
                send(signal.SIGSTOP)
                frozen.append((identity, send))
                if not stopped(*identity):
                    return False
            if not verified():
                return False
            # The wrapper must die first so it cannot remove or rewrite records
            # or send signals as part of its native shutdown.
            for send in signals:
                send(signal.SIGKILL)
        finally:
            for identity, send in frozen:
                if alive(*identity):
                    try:
                        send(signal.SIGCONT)
                    except ProcessLookupError:
                        pass
    return wait_retired(owners)


def wait_retired(owners):
    deadline = time.monotonic() + 5
    while any(alive(*identity) for identity in owners):
        if time.monotonic() >= deadline:
            return False
        time.sleep(.02)
    return True
