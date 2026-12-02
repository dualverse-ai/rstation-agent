"""Durable same-conversation failover across the installation's enabled Gemini routes."""
import json
import re
import time
from pathlib import Path
from types import SimpleNamespace

from antigravity import (NEON_XHIGH, UNSUPPORTED_FUNCTION_RESPONSE_PARTS,
                         STREAM_CANCELLED, bare_retry_error, cancelled_after_success,
                         completed_turn, provider_account_error)
from common import ROOT, alive, read
import gemini_outage

HTTP_STATUS = re.compile(r'(?:\bhttp(?:/\d(?:\.\d)?)?\s+|\berror\s*:?\s*|\bstatus(?:_code)?["\s:=]+)([45]\d\d)\b', re.I)
REFUSAL = re.compile(r'\b(refusal|(?<!connection )refused|safety|safeguard|prohibited|permission.denied|policy violation|blocklist)\b', re.I)
CONTEXT = re.compile(r'prompt (?:is )?too long|exceeds (?:the )?model.{0,90}context window|input token count.{0,60}exceeds', re.I)
TRANSPORT = re.compile(r'\b(?:timed? ?out|deadline exceeded|connection (?:refused|reset)|unexpected eof|bad gateway|upstream unavailable|provider unavailable|service unavailable|resource.exhausted)\b', re.I)
STREAM_RESET_PAYLOAD = (
    'Error 400, Message: Generation ended without output. '
    'Gateway recovery is exhausted; this turn has failed (NATIVE_STREAM_RESET: phase=read, rst=2, frames=0, received=0B)., '
    'Status: INVALID_ARGUMENT, Details: [map[@type:type.googleapis.com/google.rpc.ErrorInfo '
    'domain:gemini-app2api reason:GENERATION_FAILED]]'
)
EXHAUSTED_STREAM_RESET = 'agent executor error: generating and executing: ' + STREAM_RESET_PAYLOAD
SUMMARIZATION_STREAM_RESET = 'agent executor error: pre-invocation hook: context summarization: ' + STREAM_RESET_PAYLOAD

EXHAUSTED_EMPTY_RESPONSE = re.compile(
    r'agent executor error: generating and executing: Error 400, Message: Generation ended without output\. '
    r'Gateway recovery is exhausted; this turn has failed \(EMPTY_NATIVE_RESPONSE: phase=validate, '
    r'upstream_http=200, grpc=0, frames=[0-9]+, received=[0-9]+B, empty=no_text\)\., '
    r'Status: INVALID_ARGUMENT, Details: \[map\[@type:type\.googleapis\.com/google\.rpc\.ErrorInfo '
    r'domain:gemini-app2api reason:GENERATION_FAILED\]\]'
)
DENIED_TOOL = re.compile(r'\b(?:denied[ _-]actions?|(?:tool|access|action)[ _-]denied|not permitted)\b', re.I)
SUMMARIZATION_UNSUPPORTED_FUNCTION_RESPONSE_PARTS = UNSUPPORTED_FUNCTION_RESPONSE_PARTS.replace(
    'agent executor error: generating and executing: ',
    'agent executor error: pre-invocation hook: context summarization: ', 1,
)
NATIVE_TAIL_BYTES = 256 * 1024
NATIVE_TURN_BYTES = 4 * 1024 * 1024


def exhausted_stream_reset(result, sid):
    return (bool(sid) and result.get('conversation_id') == sid
            and result.get('status') == 'ERROR'
            and result.get('error') in (EXHAUSTED_STREAM_RESET, SUMMARIZATION_STREAM_RESET))


def empty_native_error(result, sid):
    response = result.get('response')
    return (bool(sid) and result.get('conversation_id') == sid
            and result.get('status') == 'ERROR' and result.get('finished_reason') == 'error'
            and isinstance(response, str) and not response.strip())


def exhausted_empty_response(result, sid):
    error = result.get('error')
    return (empty_native_error(result, sid) and isinstance(error, str)
            and EXHAUSTED_EMPTY_RESPONSE.fullmatch(error) is not None)


def unsupported_function_response_parts(result, sid, session):
    if result.get('error') == SUMMARIZATION_UNSUPPORTED_FUNCTION_RESPONSE_PARTS:
        return empty_native_error(result, sid) and not native_denial(result)
    if (not sid or result.get('conversation_id') != sid or result.get('status') != 'ERROR'
            or result.get('finished_reason') != 'error'
            or result.get('error') != UNSUPPORTED_FUNCTION_RESPONSE_PARTS or native_denial(result)):
        return False
    response = result.get('response')
    return isinstance(response, str) and (
        not response.strip() or matches_completed_native_replies(session, sid, result))


def exact_native_outage(result, sid):
    return (not CONTEXT.search(str(result.get('error', '')))
            and (gemini_outage.matches(result, sid)
                 or (gemini_outage.safe_result(result, sid) and exhausted_stream_reset(result, sid))))


def outage_candidate(result):
    return (gemini_outage.candidate(result)
            or result.get('error') in (EXHAUSTED_STREAM_RESET, SUMMARIZATION_STREAM_RESET))


def invalid_tool_result(result):
    """Match the provider's terminal protocol diagnostic, never a tool's output."""
    return (result.get('status') == 'ERROR' and isinstance(result.get('error'), str)
            and re.match(r'(?:agent executor error: generating and executing: )?'
                         r'Error 400, Message: INVALID_TOOL_RESULT, Status: INVALID_ARGUMENT(?:,|$)',
                         result['error']) is not None)


def model_unavailable(result, model):
    if result.get('status') != 'ERROR' or not isinstance(result.get('error'), str):
        return False
    native = re.match(r'(?:agent executor error: generating and executing: )?'
                      r'Error (400|404), Message: (.*?), Status: ', result['error'])
    if not native:
        return False
    status, message = native.groups()
    if message.startswith('{'):
        try:
            payload = json.loads(message)
        except ValueError:
            return False
        message = payload.get('error')
        if isinstance(message, dict):
            message = message.get('message')
        if not isinstance(message, str):
            return False
    if status == '400':
        return message == '模型已停用，请选择其他模型'
    requested = re.escape('gemini-4-neon' if model == NEON_XHIGH else model.removeprefix('gemini-api://'))
    return bool(re.fullmatch(r'(?:model not found|(?:models/|model (?:models/)?)' + requested +
                             r' (?:is |was )?not found(?: for API version [a-z0-9]+'
                             r'(?:, or is not supported for generateContent)?(?:\. Call ListModels'
                             r' to see the list of available models and their supported methods)?)?)\.?',
                             message, re.I))


def choose(state, routes):
    ids = [route.name for route in routes]
    current = state.get('gemini_rotation', {}).get('next_key')
    return ids.index(current) if current in ids else 0


def begin(state, routes, index, model):
    rotation = state.setdefault('gemini_rotation', {})
    key = routes[index].name
    ids = [route.name for route in routes]
    if rotation.get('model') != model or rotation.get('enabled') != ids:
        rotation.update(failures=0, tried=[], exhausted=False, exhausted_since=None)
    rotation.update(version=2, enabled=ids, key=key, next_key=key, model=model,
                    started=time.time(), launch=state.get('launches'), session=state.get('token'),
                    successful_tool=False, substantive_reply=False)
    rotation.pop('scheduled_launch', None)


def observe(rotation, status, now, http_status=None):
    key, model = rotation['key'], rotation['model']
    record = dict(at=now, attempted_at=rotation['started'], status=status,
                  model=model, http_status=http_status)
    rotation.setdefault('observations', {})[key] = record
    rotation.setdefault('model_observations', {}).setdefault(model, {})[key] = record


def native_tool_output(info):
    output = info.get('output')
    if isinstance(output, str) and output.lstrip().startswith('{'):
        try:
            parsed = json.loads(output)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            output = parsed
    return output


def successful_tool(step):
    if step.get('step_type') != 'tool' or step.get('state') != 'DONE':
        return False
    info = step.get('tool_info')
    if not isinstance(info, dict) or not (step.get('tool_name') or info.get('name')):
        return False
    failed = {'ERROR', 'FAILED', 'CANCELLED', 'FAILURE'}
    for data in (step, info):
        if (data.get('error') or data.get('is_error') or data.get('isError')
                or data.get('success') is False or str(data.get('status', '')).upper() in failed):
            return False
    output = native_tool_output(info)
    if isinstance(output, dict):
        if output.get('error') or output.get('isError') or output.get('success') is False:
            return False
        if str(output.get('status', '')).upper() in failed:
            return False
    for data in (info, output if isinstance(output, dict) else {}):
        for key in ('exit_code', 'exitCode', 'returncode'):
            if data.get(key) not in (None, 0, '0'):
                return False
    if isinstance(output, str) and re.search(
            r'^\s*(?:error(?::| executing)|tool (?:call )?failed|traceback \(most recent call|'
            r'file not found|permission denied)|\b(?:exit(?:ed with)? code|return code)[:= ]+(-?[1-9]\d*)\b',
            output, re.I | re.M):
        return False
    return output is not None or 'parameters' in info


def event_evidence(state, event, now):
    rotation = state.get('gemini_rotation')
    if not rotation or rotation.get('launch') != state.get('launches'):
        return
    step = event.get('step_update', {})
    result = event.get('result', {})
    sid = event.get('conversation_id') or step.get('conversation_id') or result.get('conversation_id')
    if not rotation.get('session'):
        rotation['session'] = sid
    if not rotation['session'] or (sid and sid != rotation['session']):
        return
    if state.get('token') and state['token'] != rotation['session']:
        return
    if successful_tool(step):
        rotation['successful_tool'] = True
    if step.get('step_type') == 'agent_response' and step.get('state') == 'DONE':
        if state.get('response_step') == step.get('step_index') and state.get('response_text', '').strip():
            rotation['substantive_reply'] = True
    if result.get('status') == 'SUCCESS' and isinstance(result.get('response'), str) and result['response'].strip():
        rotation['substantive_reply'] = True
        if event.get('event') == 'result' and sid and result.get('conversation_id') == sid and not gemini_outage.denied(result):
            gemini_outage.close(state, sid)
    if rotation['substantive_reply'] and rotation['successful_tool']:
        if sid and not gemini_outage.denied(step) and not gemini_outage.denied(result):
            gemini_outage.close(state, sid)
        observe(rotation, 'working', now)
        rotation.update(failures=0, tried=[], exhausted=False, exhausted_since=None)
        # A separate later context incident may be compacted after actual recovery.
        rotation.pop('compact_sid', None)
        rotation['successful_tool'] = rotation['substantive_reply'] = False


def native_events_newest_first(session, limit=NATIVE_TAIL_BYTES, *, terminal=False):
    path = getattr(session, 'transcript_path', None)
    if not path:
        return
    try:
        with Path(path).open('rb') as stream:
            position = stream.seek(0, 2)
            if terminal:
                stream.seek(max(0, position - 2))
                ending = stream.read(2)
                if not ending.endswith(b'\n') or ending.endswith(b'\n\n'):
                    return
            start = max(0, position - limit)
            prefix = b''
            while position > start:
                offset = max(start, position - 64 * 1024)
                stream.seek(offset)
                prefix, *lines = (stream.read(position - offset) + prefix).split(b'\n')
                position = offset
                if position == 0:
                    lines.insert(0, prefix)
                elif position == start:
                    stream.seek(start - 1)
                    if stream.read(1) == b'\n':
                        lines.insert(0, prefix)
                for line in reversed(lines):
                    if line:
                        try:
                            event = json.loads(line.decode('utf-8'))
                        except (ValueError, UnicodeError, RecursionError):
                            event = None
                        yield event if isinstance(event, dict) else None
    except OSError:
        return


def native_result(session, *, terminal=False):
    events = native_events_newest_first(session, terminal=terminal)
    if terminal:
        event = next(events, None)
        if event and event.get('event') == 'result':
            result = event.get('result')
            if isinstance(result, dict):
                sid = result.get('conversation_id')
                if (event.get('conversation_id', sid) == sid and 'step_update' not in event
                        and not native_denial(event) and not gemini_outage.denied(event)):
                    return result
        return {}
    cancellation = None
    for event in events:
        if event is None:
            continue
        if cancellation is None and event.get('type') == 'watchdog' and event.get('action') == 'resume_native':
            return {'watchdog_interruption': True}
        step = event.get('step_update')
        if cancellation is not None:
            previous = event.get('result', {})
            sid = cancellation.get('conversation_id')
            if any(part.get('conversation_id') not in (None, sid)
                   for part in (event, step, previous) if isinstance(part, dict)):
                return {**cancellation, 'identity_conflict': True}
            if isinstance(step, dict) and step.get('step_type') == 'user_input':
                break
            if event.get('event') == 'result' and isinstance(previous, dict) and (
                    native_denial(event) or native_denial(previous)
                    or gemini_outage.denied(event) or gemini_outage.denied(previous)):
                return {**cancellation, 'denied': True}
            continue
        if isinstance(step, dict) and step.get('step_type') == 'user_input':
            return {}
        if event.get('event') == 'result' and isinstance(event.get('result'), dict):
            result = event['result']
            if event.get('conversation_id', result.get('conversation_id')) != result.get('conversation_id'):
                return {**result, 'identity_conflict': True}
            if native_denial(event) or gemini_outage.denied(event):
                return {**result, 'denied': True}
            if result.get('error') == STREAM_CANCELLED:
                cancellation = result
                continue
            return result
    return cancellation or {}


def native_denial(data):
    return (any(data.get(field) for field in ('denied_actions', 'permission_denied', 'denied', 'refusal'))
            or any(data.get(field) == 'DENIED' for field in ('state', 'status'))
            or any(REFUSAL.search(str(data.get(field, ''))) or DENIED_TOOL.search(str(data.get(field, '')))
                   for field in ('event', 'type', 'subtype', 'step_type', 'state', 'status',
                                 'stop_reason', 'finished_reason', 'error', 'message')))


def current_native_steps(session, sid, result):
    events = native_events_newest_first(session, NATIVE_TURN_BYTES)
    terminal = next(events, None)
    if (not terminal or terminal.get('event') != 'result' or terminal.get('result') != result
            or terminal.get('conversation_id', sid) != sid or 'step_update' in terminal
            or native_denial(terminal)):
        return ()
    steps = []
    for event in events:
        if (event is None or event.get('conversation_id', sid) != sid
                or event.get('event') == 'result' or 'result' in event
                or event.get('type') in ('error', 'watchdog') or native_denial(event)):
            return ()
        step = event.get('step_update')
        if (not isinstance(step, dict) or step.get('conversation_id', event.get('conversation_id')) != sid
                or native_denial(step)):
            return ()
        if step.get('step_type') == 'user_input':
            index = step.get('step_index')
            return reversed(steps) if step.get('state') == 'DONE' and type(index) is int and index >= 0 else ()
        steps.append(step)
    return ()


def matches_completed_native_replies(session, sid, result):
    """Prove the terminal body is completed output from this failed turn."""
    replies = []
    seen_replies = set()
    reply_index = None
    deltas = []
    tools = {}
    active_states = ('ACTIVE', 'RUNNING', 'IN_PROGRESS')
    for step in current_native_steps(session, sid, result):
        kind, state, index = step.get('step_type'), step.get('state'), step.get('step_index')
        if kind in ('agent_response', 'tool'):
            if type(index) is not int or index < 0 or state not in (*active_states, 'DONE'):
                return False
        if kind == 'agent_response':
            delta = step.get('text_delta', '')
            if (not isinstance(delta, str) or index in seen_replies
                    or reply_index not in (None, index)):
                return False
            reply_index = index
            deltas.append(delta)
            if state == 'DONE':
                reply = ''.join(deltas)
                if REFUSAL.search(reply) or DENIED_TOOL.search(reply) or provider_account_error(reply):
                    return False
                replies.append(reply)
                seen_replies.add(index)
                reply_index = None
                deltas.clear()
        elif kind == 'tool':
            info = step.get('tool_info', {})
            if not isinstance(info, dict) or native_denial(info) or tools.get(index) == 'DONE':
                return False
            output = native_tool_output(info)
            if isinstance(output, dict) and native_denial(output):
                return False
            if isinstance(output, str) and re.match(
                    r'^\s*(?:error:\s*)?(?:permission|access|tool|action) denied\b', output, re.I):
                return False
            tools[index] = state
        elif kind == 'error_message':
            diagnostic = {key: value for key, value in step.items()
                          if key not in ('error', 'text_delta') or value != UNSUPPORTED_FUNCTION_RESPONSE_PARTS}
            if not bare_retry_error(diagnostic):
                return False
        elif ('text_delta' in step or not isinstance(kind, str)
              or kind == 'finish' and state != 'DONE'):
            return False
    response = result['response']
    return (reply_index is None and all(state == 'DONE' for state in tools.values())
            and ''.join(replies) == response and not REFUSAL.search(response)
            and not DENIED_TOOL.search(response) and not provider_account_error(response))


def block(manager, name, reason):
    state = manager.states[name]
    if state.get('status') == 'blocked' and state.get('blocked_reason') == reason and not state.get('pid'):
        return True
    state.update(status='blocked', blocked_reason=reason, pid=None)
    adoption = state.get('session_adoption', {})
    if adoption.get('status') == 'running':
        adoption.update(status='failed', failure_category=reason)
    manager.persist(name)
    if hasattr(manager, '_publish_recovery_alert'):
        manager._publish_recovery_alert(name)
    return True


def recovered_wrapper_turn(session, sid):
    """Verify the specific false-negative against the unprojected terminal turn."""
    path = Path(session.transcript_path)
    try:
        with path.with_name('stderr.txt').open('rb') as stderr:
            if stderr.read(1024).strip() != b'Live CLI stopped: RuntimeError: Gemini turn failed':
                return False
        with path.open('rb') as transcript:
            limit = 32 * 1024 * 1024
            raw = transcript.read(limit + 1)
        if len(raw) > limit or not raw.endswith(b'\n'):
            return False
        events = []
        pending_tools = set()
        last = None
        completion_seen = False
        for line in raw.split(b'\n')[:-1]:
            event = json.loads(line)
            if not isinstance(event, dict) or event.get('type') == 'watchdog':
                return False
            step, result = event.get('step_update', {}), event.get('result', {})
            if any(not isinstance(part, dict) or part.get('conversation_id', sid) != sid
                   for part in (event, step, result)):
                return False
            if event == {'type': 'turn.completed'}:
                # A wrapper completion can sit between a prior result and the next input.
                if (completion_seen or not last or last.get('conversation_id') != sid
                        or last.get('status') != 'SUCCESS' or last.get('error')
                        or last.get('is_error') or last.get('stop_reason') == 'refusal'
                        or not completed_turn(events)):
                    return False
                completion_seen = True
                continue
            if event.get('event') == 'result':
                if last is not None:
                    return False
                last = result
            elif last is not None and step.get('step_type') != 'user_input':
                return False
            kind = step.get('step_type')
            if kind == 'user_input':
                if step.get('state') != 'DONE' or step.get('conversation_id') != sid:
                    return False
                events.clear()
                last = None
                completion_seen = False
            elif kind == 'tool':
                index = step.get('step_index')
                if type(index) is not int or index < 0:
                    return False
                if step.get('state') in {'DONE', 'ERROR', 'FAILED', 'CANCELLED'}:
                    pending_tools.discard(index)
                else:
                    pending_tools.add(index)
            events.append(event)
        return bool(last and event.get('event') == 'result'
                    and last.get('conversation_id') == sid and last.get('status') == 'SUCCESS'
                    and isinstance(last.get('response'), str) and last['response'].strip()
                    and not last.get('error') and not last.get('is_error')
                    and last.get('stop_reason') != 'refusal' and not pending_tools
                    and completed_turn(events, require_whitespace_recovery=True))
    except (OSError, ValueError, TypeError, RecursionError):
        return False


def can_reclassify_turn(manager, name, state, session):
    from live_watchdog import group_has_work

    work = manager.run / name
    runtime = work / '.runtime'
    group = state.get('last_process_group')
    rotation = state['gemini_rotation']
    if (type(group) is not int or group <= 0 or state.get('fresh_session')
            or state.get('status') not in {'blocked', 'continuing'}
            or rotation.get('compact_launch') or rotation.get('compact_pending')
            or (manager.run / 'STOP').exists() or (runtime / 'PAUSE').exists()
            or (runtime / 'worker-control-request.json').exists()
            or state.get('last_failure_category') in {'model_refusal', 'session_unavailable'}
            or any(state.get(key, {}).get('failure_category') in {'model_refusal', 'session_unavailable'}
                   for key in ('worker_control', 'session_adoption'))
            or state.get('session_adoption', {}).get('status') in {'running', 'interrupted'}):
        return False
    try:
        request = read(runtime / 'session-adoption.json')
        if request is not None and (
                request.get('backend') != 'gemini' or request.get('session_id') != state['token']
                or request.get('expected_token') != state['token']
                or request.get('expected_launches') != state['launches']):
            return False
        native = read(runtime / 'live_input.json', {})
        return (not alive(native.get('pid'), native.get('token')) and not group_has_work(group, set())
                and recovered_wrapper_turn(session, state['token']))
    except (OSError, ValueError, TypeError, AttributeError):
        return False


def guard(manager, name):
    """Refuse launches on a protected identity, unfinished checkpoint or live job."""
    state = manager.states[name]
    hold = state.get('worker_control_hold', {})
    control = state.get('worker_control', {})
    adoption = state.get('session_adoption', {})
    sid = state.get('token')
    changed = False
    identities = [record.get('session_id') for record in (control, hold) if record]
    if adoption.get('status') in ('pending', 'running', 'failed', 'interrupted'):
        identities.append(adoption.get('session_id'))
    if any(value != sid for value in identities):
        block(manager, name, 'worker_control_conflict')
        return False
    rotation = state.get('gemini_rotation', {})
    if (state.get('blocked_reason') in ('gemini_unclassified_failure', 'session_unavailable',
                                        'gemini_context_limit', 'gemini_compaction_failed') and not hold
            and name not in manager.active_sessions and sid and rotation.get('session') == sid
            and type(state.get('launches')) is int and state['launches'] > 0
            and rotation.get('launch') == state['launches'] and rotation.get('key')
            and rotation.get('scheduled_launch') != state.get('launches')):
        if time.monotonic() < getattr(manager, '_gemini_outage_checks', {}).get(name, 0):
            return False
        session = latest_launch(manager, name)
        result = native_result(session)
        if not hasattr(manager, '_gemini_outage_checks'):
            manager._gemini_outage_checks = {}
        manager._gemini_outage_checks[name] = time.monotonic() + 5
        if (state.get('session_unavailable') or state.get('blocked_reason') != 'gemini_unclassified_failure'
                or failure_hold(result, sid) or outage_candidate(result)):
            schedule(manager, name, session, SimpleNamespace(category='infra_transient', resume_token=sid),
                     rearm_outage=True)
        elif result.get('error') == STREAM_CANCELLED and checkpoint_cancellation(manager, name):
            return retry_checkpoint_cancellation(manager, name)
        elif (rotation.get('reclassified_launch') != state['launches']
                and can_reclassify_turn(manager, name, state, session)):
            state.pop('blocked_reason')
            rotation['reclassified_launch'] = state['launches']
            state.update(status='continuing', next=0)
            changed = True
        else:
            from gemini_saved_approval import recover
            changed = recover(manager, name, session.transcript_path)
            if not changed and result.get('status') != 'SUCCESS':
                schedule(manager, name, session, SimpleNamespace(category='infra_transient', resume_token=sid),
                         rearm_outage=True)
    if (state.get('blocked_reason') == 'worker_control_failed' and sid and not state.get('session_unavailable')
            and hold.get('failure_category') in ('provider_unavailable', 'infra_transient', 'resume_limit_exceeded')):
        # Migrate only diagnosed interruptions; inconclusive legacy failures need review.
        last = native_result(latest_launch(manager, name))
        diagnostic = str(last.get('error') or '')
        if (not REFUSAL.search(diagnostic) and not provider_account_error(last.get('response'))
                and (hold['failure_category'] == 'provider_unavailable' or last.get('watchdog_interruption')
                     or diagnostic.strip().lower() == 'interrupted' or TRANSPORT.search(diagnostic)
                     or CONTEXT.search(diagnostic) or HTTP_STATUS.search(diagnostic))):
            for field in ('blocked_reason', 'worker_control_hold'):
                state.pop(field, None)
            control.pop('failure_category', None)
            state.update(status='retrying', resumes=0, next=0)
            changed = True
    for record in (control, adoption):
        if record.get('provider_route') is not None:
            record.pop('provider_route')
            changed = True
    if changed:
        manager.persist(name)
    rotation = state.get('gemini_rotation', {})
    compact_launch = rotation.get('compact_launch')
    if compact_launch and name not in manager.active_sessions:
        if not outage_idle(manager, name, state, same_session_retry=bool(sid and not rotation.get('key'))):
            return False
        receipt = read(manager.run/name/'.runtime/gemini-compaction.json', {})
        rotation.pop('compact_launch')
        if (receipt.get('status') != 'checkpoint' or receipt.get('session') != sid
                or str(receipt.get('launch')) != str(compact_launch)):
            if (state.get('blocked_reason') in (None, 'gemini_compaction_failed')
                    and rotation.get('launch') == state.get('launches') and rotation.get('key')):
                state['blocked_reason'] = 'gemini_compaction_failed'
                schedule(manager, name, latest_launch(manager, name),
                         SimpleNamespace(category='infra_transient', resume_token=sid), rearm_outage=True)
            if state.get('blocked_reason'):
                manager.persist(name)
        else:
            manager.persist(name)
    if state.get('blocked_reason') or state.get('session_unavailable'):
        return False
    if rotation.get('await_idle') and name not in manager.active_sessions:
        if not outage_idle(manager, name, state, same_session_retry=bool(sid and not rotation.get('key'))):
            return False
        rotation.pop('await_idle')
        manager.persist(name)
    return True


def outage_identity_allowed(state):
    sid = state.get('token')
    return (state.get('last_failure_category') != 'model_refusal'
            and all(record.get('failure_category') != 'model_refusal' and record.get('session_id') == sid
                    for key in ('worker_control', 'worker_control_hold', 'session_adoption')
                    if (record := state.get(key))))


def conversation_ids(event):
    return {part['conversation_id'] for part in (event, event.get('step_update'), event.get('result'))
            if isinstance(part, dict) and isinstance(part.get('conversation_id'), str)
            and part['conversation_id']}


def journal_identity_conflict(journal, sid):
    try:
        with journal.open('rb') as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(event, dict) and (event.get('type') == 'rstation.native_identity_conflict'
                                                or conversation_ids(event) - {sid}):
                    return True
    except OSError:
        return False
    return False


def outage_idle(manager, name, state, *, same_session_retry=False):
    from controller_guard import pending_tools
    from worker_control import has_jobs, launch_process_absent

    work = manager.run / name
    folder = work / '.runtime'
    journal = latest_launch(manager, name).transcript_path
    if (not outage_identity_allowed(state)
            or state.get('worker_control_hold') or state.get('fresh_session')
            or (manager.run / 'STOP').exists()
            or any((folder / marker).exists() or (folder / marker).is_symlink() for marker in
                   ('PAUSE', 'worker-control-request.json', 'session-adoption.json',
                    'gemini-failed-claim-request.json'))
            or (getattr(manager, 'pending_tools', {}).get(name)
                and not (same_session_retry and state.get('launches', 0) and journal.is_file()))):
        return False
    try:
        if (same_session_retry and has_jobs(work)) or not launch_process_absent(manager, name, state):
            return False
        if sid := state.get('token'):
            if journal_identity_conflict(journal, sid):
                block(manager, name, 'session_identity_conflict')
                return False
        return (same_session_retry or not journal.exists()
                or not pending_tools(manager.run, dict(name=name, kind='gemini'), state))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def failure_hold(result, sid):
    if result.get('identity_conflict') or (sid and result.get('conversation_id') not in (None, sid)):
        return 'session_identity_conflict'
    if gemini_outage.denied(result) and not provider_account_error(result.get('response')) and not relay_account_failure(result):
        return 'model_refusal'
    return None


def relay_account_failure(result):
    error = str(result.get('error', ''))
    status = HTTP_STATUS.search(error)
    return bool(status and status[1] in ('401', '403') and re.search(
        r'\binsufficient (?:account )?balance\b|\baccount disabled\b|\binvalid.api.key\b', error, re.I))


def latest_launch(manager, name):
    launch = manager.states[name].get('launches', 0)
    path = manager.run/name/'.runtime'/f'launch_{launch:06d}'/'transcript.jsonl'
    return SimpleNamespace(transcript_path=path)


def checkpoint_cancellation(manager, name, session=None, *, require_idle=True):
    """Verify a saved interruption and that its original worker is idle."""
    from controller_guard import pending_tools
    from worker_control import fresh_process_absent

    state = manager.states[name]
    rotation = state.get('gemini_rotation', {})
    sid, launch = state.get('token'), state.get('launches')
    folder = manager.run / name / '.runtime'
    active = manager.active_sessions.get(name)
    path = latest_launch(manager, name).transcript_path
    if (not sid or type(launch) is not int or launch < 1 or rotation.get('session') != sid
            or rotation.get('launch') != launch or not rotation.get('key')
            or rotation.get('cancelled_retry_sid') == sid
            or rotation.get('scheduled_launch') == launch
            or state.get('blocked_reason') not in (None, 'gemini_unclassified_failure')
            or (state.get('blocked_reason') and state.get('status') != 'blocked')
            or state.get('session_unavailable') or state.get('worker_control_hold')
            or state.get('fresh_session') or rotation.get('compact_pending') or rotation.get('compact_launch')
            or state.get('last_failure_category') in ('model_refusal', 'session_unavailable')
            or state.get('session_adoption', {}).get('status') in ('pending', 'running', 'interrupted')
            or any(record.get('session_id', sid) != sid
                   or record.get('failure_category') in ('model_refusal', 'session_unavailable')
                   for record in (state.get('worker_control', {}), state.get('session_adoption', {})))
            or (require_idle and ((manager.run / 'STOP').exists() or (folder / 'PAUSE').exists()))
            or (folder / 'session-adoption.json').exists()
            or (session is not None and Path(session.transcript_path) != path)
            or (active is not None and (active is not session or active.process.poll() is None))):
        return False
    try:
        if path.resolve(strict=True) != path.absolute():
            return False
        limit = 32 * 1024 * 1024
        with path.open('rb') as stream:
            raw = stream.read(limit + 1)
        if len(raw) > limit or not raw.endswith(b'\n'):
            return False
        events = [json.loads(line) for line in raw.split(b'\n')[:-1]]
        if len(events) < 3 or not cancelled_after_success(*events[-2:], sid):
            return False
        if (events[0].get('event') != 'init' or events[0].get('conversation_id') != sid
                or any(event.get('type') in ('watchdog', 'turn.failed') or
                       any(part.get('conversation_id', sid) != sid
                           or part.get('stop_reason') == 'refusal' or part.get('is_error')
                           or part.get('denied_actions')
                           for part in (event, event.get('step_update', {}), event.get('result', {})))
                       for event in events)
                or any(REFUSAL.search(str(event.get('result', {}).get('error') or ''))
                       or provider_account_error(event.get('result', {}).get('response'))
                       for event in events[:-2])
                or not any(event.get('step_update', {}).get('step_type') == 'user_input'
                           and event['step_update'].get('state') == 'DONE' for event in events[:-2])):
            return False
        return (not pending_tools(manager.run, dict(name=name, kind='gemini'), state)
                and (not require_idle or fresh_process_absent(folder, state)))
    except (OSError, ValueError, TypeError, AttributeError, RecursionError):
        return False


def retry_checkpoint_cancellation(manager, name):
    state = manager.states[name]
    rotation = state['gemini_rotation']
    now = time.time()
    if rotation.get('started') is not None:
        observe(rotation, 'interrupted', now)
    state['route_current'] = rotation['key']
    rotation.update(cancelled_retry_sid=state['token'], scheduled_launch=state['launches'],
                    next_key=rotation['key'], await_idle=True)
    state.pop('blocked_reason', None)
    state.update(status='retrying', pid=None, next=now + 10, last_error=STREAM_CANCELLED,
                 retry_total=state.get('retry_total', 0) + 1)
    manager.persist(name)
    return True


def schedule(manager, name, session, failure, *, rearm_outage=False):
    if manager.probe or manager.worker(name)['kind'] != 'gemini':
        return False
    state = manager.states[name]
    result = native_result(session)
    error = str(result.get('error') or '')
    sid = state.get('token') or getattr(failure, 'resume_token', None)
    rotation = state.get('gemini_rotation', {})
    blocked = state.get('blocked_reason')
    if rearm_outage and name in manager.active_sessions:
        return True
    if state.get('blocked_reason') and not rearm_outage:
        return True
    unavailable = (state.get('session_unavailable') or blocked == 'session_unavailable'
                   or failure.category in ('session_unavailable', 'resume_unavailable'))
    reason = failure_hold(result, sid)
    if reason or failure.category == 'model_refusal':
        return block(manager, name, reason or 'model_refusal')
    if (failure.category == 'session_identity_conflict'
            or rotation.get('session') and sid != rotation['session']
            or sid and getattr(failure, 'resume_token', None) not in (None, sid)
            or sid and result.get('conversation_id') not in (None, sid)):
        return block(manager, name, 'session_identity_conflict')
    if error == STREAM_CANCELLED:
        if failure.category == 'infra_transient' and checkpoint_cancellation(manager, name, session):
            return retry_checkpoint_cancellation(manager, name)
        # This terminal can follow a committed turn. Keep checkpoint validation.
        return block(manager, name, 'gemini_unclassified_failure')
    if not rotation.get('key'):
        # There is no previous route to rotate, but a saved session can still resume.
        if sid:
            now = time.time()
            gemini_outage.start(state, sid, now)
            state.pop('session_unavailable', None)
            state.update(token=sid, pid=None, resumes=0, next=now+300, status='retrying')
            manager.persist(name)
            return True
        return block(manager, name, 'session_unavailable')
    if rotation.get('scheduled_launch') is not None and rotation['scheduled_launch'] == state.get('launches'):
        return True
    now = time.time()
    if rearm_outage and (rotation.get('compact_launch') or rotation.get('compact_pending')
                         or rotation.get('saved_recovery_launch') == state.get('launches')):
        return True
    if (not sid or not outage_identity_allowed(state)
            or getattr(session, 'same_session_resume_disabled', False)
            or getattr(session, 'same_session_resume_disabled_reason', None)):
        return True if rearm_outage else block(manager, name, 'session_identity_conflict' if sid else 'session_unavailable')
    adoption = state.get('session_adoption', {})
    if adoption.get('status') == 'running':
        if adoption.get('session_id') != sid:
            return block(manager, name, 'session_identity_conflict')
        adoption['status'] = 'pending'
    match = HTTP_STATUS.search(error)
    http = int(match[1]) if match else None
    context_failure = CONTEXT.search(error) or blocked in ('gemini_context_limit', 'gemini_compaction_failed')
    if error == 'native compaction failed':
        rotation.pop('compact_launch', None)
    if (context_failure and not unavailable and not blocked
            and rotation.get('compact_sid') != sid and manager.config.get('live_input')):
        rotation.update(compact_sid=sid, compact_pending=True)
        delay = 1
    else:
        incompatible = invalid_tool_result(result) or model_unavailable(result, rotation['model'])
        credential_failed = (provider_account_error(result.get('response')) or relay_account_failure(result)
                             or http in (400, 401, 403) and bool(re.search(
            r'api.key (?:not valid|invalid|expired)|invalid.api.key|unauthenticated|unauthorized', error, re.I)))
        from antigravity import GATEWAY_TIMEOUT
        outage = not (result.get('watchdog_interruption') or error in ('interrupted', STREAM_CANCELLED)
                      or GATEWAY_TIMEOUT.search(error))
        if outage:
            gemini_outage.start(state, sid, now)
        try:
            pool = manager.provider_pool(name)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pool = []
        ids = [route.name for route in pool]
        key = rotation['key']
        observe(rotation, 'errors' if outage else 'interrupted', now, http)
        failures = rotation.get('failures', 0) + 1
        tried = [k for k in rotation.get('tried', []) if k in ids]
        if failures == 1 and key in ids and not (incompatible or credential_failed):
            following, delay = key, 10
        else:
            if key not in tried:
                tried.append(key)
            remaining = [k for k in ids if k not in tried]
            if remaining:
                following, delay = remaining[0], 10
            else:
                following, delay, tried, failures = ids[0] if ids else key, 300, [], 0
                rotation['exhausted'] = True
                rotation['exhausted_since'] = rotation.get('exhausted_since') or now
        rotation.update(next_key=following, failures=failures, tried=tried)
        if following != key and following in ids:
            state.update(route_order=ids, route_current=following, route_failed_at=now)
        if unavailable or context_failure or error == 'native compaction failed':
            delay = max(delay, 300)
    rotation.update(scheduled_launch=state.get('launches'), await_idle=True)
    if rearm_outage:
        state.pop('blocked_reason', None)
    state.pop('session_unavailable', None)
    state.update(token=sid, pid=None, resumes=0, status='retrying', next=now+delay)
    state['retry_total'] = state.get('retry_total', 0)+1
    manager.persist(name)
    return True
