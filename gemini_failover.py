"""Durable same-conversation failover across the installation's enabled Gemini routes."""
import hashlib
import json
import re
import time
from pathlib import Path
from types import SimpleNamespace

from antigravity import NEON_XHIGH, STREAM_CANCELLED, cancelled_after_success, completed_turn, provider_account_error
from common import ROOT, alive, read
import gemini_outage

HTTP_STATUS = re.compile(r'(?:\bhttp(?:/\d(?:\.\d)?)?\s+|\berror\s*:?\s*|\bstatus(?:_code)?["\s:=]+)([45]\d\d)\b', re.I)
REFUSAL = re.compile(r'\b(refus(?:al|ed)|safety|safeguard|prohibited|permission.denied|policy violation|blocklist)\b', re.I)
CONTEXT = re.compile(r'prompt (?:is )?too long|exceeds (?:the )?model.{0,90}context window|input token count.{0,60}exceeds', re.I)
TRANSPORT = re.compile(r'\b(?:timed? ?out|deadline exceeded|connection (?:refused|reset)|unexpected eof|bad gateway|upstream unavailable|provider unavailable|service unavailable|resource.exhausted)\b', re.I)
EXHAUSTED_STREAM_RESET = (
    'agent executor error: generating and executing: Error 400, Message: Generation ended without output. '
    'Gateway recovery is exhausted; this turn has failed (NATIVE_STREAM_RESET: phase=read, rst=2, frames=0, received=0B)., '
    'Status: INVALID_ARGUMENT, Details: [map[@type:type.googleapis.com/google.rpc.ErrorInfo '
    'domain:gemini-app2api reason:GENERATION_FAILED]]'
)
SUMMARIZATION_STREAM_RESET = EXHAUSTED_STREAM_RESET.replace(
    'generating and executing:', 'pre-invocation hook: context summarization:', 1)


def exhausted_stream_reset(result, sid):
    return (bool(sid) and result.get('conversation_id') == sid
            and result.get('status') == 'ERROR'
            and result.get('error') in (EXHAUSTED_STREAM_RESET, SUMMARIZATION_STREAM_RESET))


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


def key_id(route):
    identity = route['base_url'].rstrip('/') + '\0' + route['api_key']
    return hashlib.sha256(identity.encode()).hexdigest()


def eligible(manager, name):
    return filter_routes(manager.provider_pool(name), expand=not manager.probe)


def filter_routes(routes, *, expand=False):
    routes = list(routes)
    policy = read(ROOT / 'gemini-routing.json')
    if policy is not None:
        allowed = policy['enabled']
        by_id = {key_id(route): route for route in routes}
        if policy.get('include_installation_profile') and expand and not set(allowed) <= by_id.keys():
            from dotenv import dotenv_values
            from recovery import routes as configured
            for route in configured('gemini', dotenv_values(ROOT / '.env', interpolate=False)):
                by_id.setdefault(key_id(route), route)
        routes = [by_id[key] for key in allowed if key in by_id]
        if expand and len(routes) != len(allowed):
            raise ValueError('Enabled Gemini route missing from the operator profile.')
    if not routes:
        raise ValueError('No enabled Gemini provider in this profile.')
    return routes


def choose(state, routes):
    ids = [key_id(route) for route in routes]
    current = state.get('gemini_rotation', {}).get('next_key')
    return ids.index(current) if current in ids else 0


def begin(state, routes, index, model):
    rotation = state.setdefault('gemini_rotation', {})
    key = key_id(routes[index])
    ids = [key_id(route) for route in routes]
    if rotation.get('model') != model or rotation.get('enabled') != ids:
        rotation.update(failures=0, tried=[], exhausted=False, exhausted_since=None)
    rotation.update(version=1, enabled=ids, key=key, next_key=key, model=model,
                    started=time.time(), launch=state.get('launches'), session=state.get('token'),
                    successful_tool=False, substantive_reply=False)
    rotation.pop('scheduled_launch', None)


def observe(rotation, status, now, http_status=None):
    key, model = rotation['key'], rotation['model']
    record = dict(at=now, attempted_at=rotation['started'], status=status,
                  model=model, http_status=http_status)
    rotation.setdefault('observations', {})[key] = record
    rotation.setdefault('model_observations', {}).setdefault(model, {})[key] = record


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
    output = info.get('output')
    if isinstance(output, str) and output.lstrip().startswith('{'):
        try:
            parsed = json.loads(output)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            output = parsed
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


def native_result(session, *, terminal=False):
    path = getattr(session, 'transcript_path', None)
    if not path:
        return {}
    try:
        with Path(path).open('rb') as stream:
            size = stream.seek(0, 2)
            start = max(0, size - 256 * 1024)
            stream.seek(start)
            raw = stream.read(size - start)
            lines = raw.splitlines()
            if terminal and (not raw.endswith(b'\n') or start and len(lines) < 2):
                return {}
            for line in reversed(lines[-1:] if terminal else lines):
                try:
                    event = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get('type') == 'watchdog' and event.get('action') == 'resume_native':
                    return {'watchdog_interruption': True}
                step = event.get('step_update', {})
                if not isinstance(step, dict):
                    return {}
                if step.get('step_type') == 'user_input':
                    return {}
                if event.get('event') == 'result' and isinstance(event.get('result'), dict):
                    if terminal and (event.get('conversation_id', event['result'].get('conversation_id'))
                                     != event['result'].get('conversation_id') or 'step_update' in event
                                     or gemini_outage.denied(event)):
                        return {}
                    return event['result']
    except OSError:
        pass
    return {}


def block(manager, name, reason):
    state = manager.states[name]
    state.update(status='blocked', blocked_reason=reason, pid=None)
    adoption = state.get('session_adoption', {})
    if adoption.get('status') == 'running':
        adoption.update(status='failed', failure_category=reason)
    manager.persist(name)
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
    from worker_control import has_jobs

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
                and not has_jobs(work) and recovered_wrapper_turn(session, state['token']))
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
    if (state.get('blocked_reason') == 'gemini_unclassified_failure' and not hold
            and not state.get('session_unavailable') and not state.get('pid')
            and name not in manager.active_sessions and sid and rotation.get('session') == sid
            and type(state.get('launches')) is int and state['launches'] > 0
            and rotation.get('launch') == state['launches'] and rotation.get('key')
            and rotation.get('scheduled_launch') != state.get('launches')):
        if time.monotonic() < getattr(manager, '_gemini_outage_checks', {}).get(name, 0):
            return False
        session = latest_launch(manager, name)
        result = native_result(session)
        if outage_candidate(result):
            if not hasattr(manager, '_gemini_outage_checks'):
                manager._gemini_outage_checks = {}
            manager._gemini_outage_checks[name] = time.monotonic() + 5
            schedule(manager, name, session, SimpleNamespace(category='infra_transient', resume_token=sid),
                     rearm_outage=True)
        elif (result.get('error') == STREAM_CANCELLED
                and not (manager.run / name / '.runtime/worker-control-request.json').exists()
                and checkpoint_cancellation(manager, name)):
            return retry_checkpoint_cancellation(manager, name)
        elif result.get('conversation_id') == sid and (
                invalid_tool_result(result) or model_unavailable(result, rotation['model'])):
            state.pop('blocked_reason')
            if adoption.get('failure_category') == 'gemini_unclassified_failure':
                adoption.update(status='pending')
                adoption.pop('failure_category')
            schedule(manager, name, session, SimpleNamespace(category='infra_transient', resume_token=sid))
        elif (rotation.get('reclassified_launch') != state['launches']
                and can_reclassify_turn(manager, name, state, session)):
            state.pop('blocked_reason')
            rotation['reclassified_launch'] = state['launches']
            state.update(status='continuing', next=0)
            changed = True
        else:
            from gemini_saved_approval import recover
            changed = recover(manager, name, session.transcript_path)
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
    if state.get('blocked_reason') or state.get('session_unavailable'):
        return False
    rotation = state.get('gemini_rotation', {})
    if (state.get('gemini_outage') and rotation.get('scheduled_launch') == state.get('launches')
            and name not in manager.active_sessions and not outage_idle(manager, name, state)):
        return False
    compact_launch = rotation.get('compact_launch')
    if compact_launch and name not in manager.active_sessions:
        receipt = read(manager.run/name/'.runtime/gemini-compaction.json', {})
        if (receipt.get('status') != 'checkpoint' or receipt.get('session') != sid
                or str(receipt.get('launch')) != str(compact_launch)):
            block(manager, name, 'gemini_compaction_failed')
            return False
        rotation.pop('compact_launch')
        manager.persist(name)
    if rotation.get('await_idle') and name not in manager.active_sessions:
        from live_watchdog import group_has_work
        from worker_control import has_jobs
        group = state.get('last_process_group')
        if has_jobs(manager.run/name) or (group and group_has_work(group, set())):
            return False
        rotation.pop('await_idle')
        manager.persist(name)
    return True


def outage_identity_allowed(state):
    rotation = state.get('gemini_rotation', {})
    sid = state.get('token')
    protected = {'model_refusal', 'session_unavailable', 'gemini_context_limit'}
    return (not rotation.get('compact_pending') and not rotation.get('compact_launch')
            and state.get('last_failure_category') not in protected
            and all(record.get('failure_category') not in protected and record.get('session_id') == sid
                    for key in ('worker_control', 'worker_control_hold', 'session_adoption')
                    if (record := state.get(key)))
            and (not (providers := state.get('providers', {})).get('revision')
                 or providers.get('session_id') == sid))


def outage_idle(manager, name, state):
    from controller_guard import pending_tools
    from worker_control import fresh_process_absent, has_jobs

    work = manager.run / name
    folder = work / '.runtime'
    if (not outage_identity_allowed(state)
            or state.get('worker_control_hold') or state.get('fresh_session')
            or state.get('session_adoption', {}).get('status') in ('pending', 'running', 'failed', 'interrupted')
            or (manager.run / 'STOP').exists()
            or any((folder / marker).exists() or (folder / marker).is_symlink() for marker in
                   ('PAUSE', 'worker-control-request.json', 'session-adoption.json',
                    'gemini-failed-claim-request.json'))
            or getattr(manager, 'pending_tools', {}).get(name)):
        return False
    try:
        return (fresh_process_absent(folder, state) and not has_jobs(work)
                and not pending_tools(manager.run, dict(name=name, kind='gemini'), state))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def defer_outage(manager, name, state, *, rearm, new_incident):
    if not rearm:
        state.update(status='blocked', blocked_reason='gemini_unclassified_failure', pid=None)
    if new_incident or not rearm:
        manager.persist(name)
    return True


def latest_launch(manager, name):
    launch = manager.states[name].get('launches', 0)
    path = manager.run/name/'.runtime'/f'launch_{launch:06d}'/'transcript.jsonl'
    return SimpleNamespace(transcript_path=path)


def checkpoint_cancellation(manager, name, session=None, *, require_idle=True):
    """Verify a saved interruption and that its original worker is idle."""
    from controller_guard import pending_tools
    from worker_control import fresh_process_absent, has_jobs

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
                and (not require_idle or fresh_process_absent(folder, state) and not has_jobs(folder.parent)))
    except (OSError, ValueError, TypeError, AttributeError, RecursionError):
        return False


def retry_checkpoint_cancellation(manager, name):
    state = manager.states[name]
    rotation = state['gemini_rotation']
    now = time.time()
    observe(rotation, 'interrupted', now)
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
    if rearm_outage and (state.get('blocked_reason') != 'gemini_unclassified_failure'
                         or name in manager.active_sessions or state.get('pid')):
        return True
    if state.get('blocked_reason') and not rearm_outage:
        return True
    if (state.get('session_unavailable') or failure.category in ('session_unavailable', 'resume_unavailable')):
        return block(manager, name, 'session_unavailable')
    if (failure.category == 'model_refusal' or REFUSAL.search(error)
            or provider_account_error(result.get('response'))):
        return block(manager, name, 'model_refusal')
    if error == 'native compaction failed':
        return block(manager, name, 'gemini_compaction_failed')
    if (rotation.get('session') and sid != rotation['session']
            or sid and getattr(failure, 'resume_token', None) not in (None, sid)
            or sid and result.get('conversation_id') not in (None, sid)):
        return block(manager, name, 'session_identity_conflict')
    if error == STREAM_CANCELLED:
        request = manager.run / name / '.runtime/worker-control-request.json'
        if (failure.category == 'infra_transient' and checkpoint_cancellation(manager, name, session)
                and not request.exists()):
            return retry_checkpoint_cancellation(manager, name)
        return block(manager, name, 'gemini_unclassified_failure')
    if not rotation.get('key'):
        # A legacy controller can reach its budget check before its first new launch.
        if session is None and failure.category == 'resume_limit_exceeded' and sid:
            state.update(resumes=0, next=time.time()+10, status='retrying')
            manager.persist(name)
            return True
        return False
    if rotation.get('scheduled_launch') is not None and rotation['scheduled_launch'] == state.get('launches'):
        return True
    exact_outage = outage_candidate(result)
    now = time.time()
    if exact_outage or rearm_outage:
        terminal = native_result(session, terminal=True)
        confirmed = (terminal == result and exact_native_outage(terminal, sid)
                     and rotation.get('session') == sid and rotation.get('launch') == state.get('launches')
                     and outage_identity_allowed(state)
                     and not getattr(session, 'same_session_resume_disabled', False)
                     and not getattr(session, 'same_session_resume_disabled_reason', None))
        if not confirmed:
            return True if rearm_outage else block(manager, name, 'gemini_unclassified_failure')
        new_incident = gemini_outage.start(state, sid, now)
        if not outage_idle(manager, name, state):
            return defer_outage(manager, name, state, rearm=rearm_outage, new_incident=new_incident)
    adoption = state.get('session_adoption', {})
    if adoption.get('status') == 'running':
        if adoption.get('session_id') != sid:
            return block(manager, name, 'session_identity_conflict')
        adoption['status'] = 'pending'
    match = HTTP_STATUS.search(error)
    http = int(match[1]) if match else None
    if CONTEXT.search(error):
        if not sid or rotation.get('compact_sid') == sid or not manager.config.get('live_input'):
            return block(manager, name, 'gemini_context_limit')
        rotation.update(compact_sid=sid, compact_pending=True)
        delay = 1
    else:
        credential_failed = bool(http in (400, 401) and re.search(
            r'api.key (?:not valid|invalid|expired)|invalid api.key|unauthenticated', error, re.I))
        incompatible = invalid_tool_result(result) or model_unavailable(result, rotation['model'])
        outage = (incompatible or credential_failed or failure.category == 'provider_unavailable' or http in (408, 429)
                  or http is not None and 500 <= http <= 599 or TRANSPORT.search(error)
                  or exact_outage)
        interrupted = (failure.category == 'infra_transient' and (
            error.strip().lower() == 'interrupted' or result.get('watchdog_interruption') or
            not error and not http and (getattr(session, 'transcript_idle_timeout_triggered', False)
                            or (getattr(failure, 'returncode', None) or 0) < 0
                            or getattr(failure, 'resume_token', None) and (not result or result.get('status') == 'ERROR'
                                and result.get('response') and not result.get('error')))))
        if not outage and not interrupted:
            return block(manager, name, 'gemini_unclassified_failure')
        try:
            ids = [key_id(route) for route in eligible(manager, name)]
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            if not exact_outage:
                raise
            return defer_outage(manager, name, state, rearm=rearm_outage, new_incident=new_incident)
        key = rotation['key']
        observe(rotation, 'errors' if outage else 'interrupted', now, http)
        failures = rotation.get('failures', 0) + 1
        tried = [k for k in rotation.get('tried', []) if k in ids]
        if failures == 1 and key in ids and not incompatible:
            following, delay = key, 10
        else:
            if key not in tried:
                tried.append(key)
            remaining = [k for k in ids if k not in tried]
            if remaining:
                following, delay = remaining[0], 10
            else:
                following, delay, tried, failures = ids[0], 300, [], 0
                rotation['exhausted'] = True
                rotation['exhausted_since'] = rotation.get('exhausted_since') or now
        rotation.update(next_key=following, failures=failures, tried=tried)
    rotation.update(scheduled_launch=state.get('launches'), await_idle=True)
    if rearm_outage:
        state.pop('blocked_reason', None)
    state.update(token=sid, pid=None, resumes=0, status='retrying', next=now+delay)
    state['retry_total'] = state.get('retry_total', 0)+1
    manager.persist(name)
    return True
