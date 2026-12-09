"""Keep the native CLI input open; operator messages never need API credentials."""
import argparse
from collections import deque
import json
import os
from pathlib import Path
import queue
from select import select
import signal
import subprocess
import sys
import threading
import time

from antigravity import completed_turn, refresh_context_budget, bare_retry_error, restriction_in_current_turn
from common import ROOT, pid_token, save, read
from messages import Messages, prompt

REASONING_NOTICE = (
    "Operator notice. Your previous turn was rejected by the model provider because it does not allow "
    "you to state your reasoning steps explicitly. Do not repeat that turn or try to produce the same output again.\n\n"
    "If this happened while writing an rStation reflection, plan or diary entry, write it as your conclusions "
    "and decisions instead: what you chose, what the evidence was, what you will do next. A short placeholder "
    "is acceptable where a verbatim account of your thinking is not. Keep the research content; leave out the "
    "step-by-step narration of your own reasoning.\n\n"
    "Then continue your research from where you were."
)


def claude_result_failed(event):
    return event.get('is_error') or event.get('subtype') != 'success' or event.get('stop_reason') == 'refusal'
from live_watchdog import NativeWatchdog, descendants, group_has_work
from subagents import reasoning_effort


CLAUDE_WATCHDOG_EXIT = 75


def emit(event):
    print(json.dumps(event, ensure_ascii=False), flush=True)


def native_command(kind, command):
    """Preserve the launcher's provider, tools, model and isolation settings."""
    if kind == 'codex':
        result = [command[0]]
        index = 1
        while index < command.index('exec'):
            arg = command[index]
            if arg in {'-c', '--config'}:
                result.extend(command[index:index + 2]); index += 2
            elif arg == '--search':
                result.extend(['-c', 'web_search="live"']); index += 1
            elif arg in {'--cd', '--sandbox', '--add-dir'}:
                index += 2  # cwd/sandbox are supplied in thread/start or resume.
            else:
                raise ValueError('Unsupported Codex launch option: ' + arg)
        return result + ['app-server', '--listen', 'stdio://']
    result = list(command)
    if kind == 'gemini':
        result[result.index('-p') + 1] = ''
    else:
        index = result.index('--permission-mode') + 2
        while result[index] in {'--model', '--add-dir'}:
            index += 2
        del result[index]
        result.append('--replay-user-messages')
    return result + ['--input-format', 'stream-json']


class LiveCLI:
    def __init__(self, args):
        self.args = args
        self.messages = Messages(args.workspace)
        state = read(Path(args.workspace) / '.runtime/state.json', {})
        from worker_control import fresh_state_record
        fresh = fresh_state_record(Path(args.workspace) / '.runtime', state)
        self.mail_conversation = fresh['request']['id'] if fresh else None
        self.fresh_native_sid = fresh['native_id'] if fresh else None
        self.fresh_previous_sid = (state['fresh_session']['previous_session_id']
                                   if fresh and state['fresh_session'].get('backend') == 'gemini' else None)
        if not os.environ.get('RSTATION_FRESH_START'):
            conversation = getattr(args, 'conversation', None)
            cancelled = False
            if args.kind == 'gemini' and conversation and state.get('launches', 0) > 1:
                from antigravity import STREAM_CANCELLED
                from gemini_failover import native_result
                from types import SimpleNamespace
                path = Path(args.workspace) / '.runtime' / f"launch_{state['launches'] - 1:06d}" / 'transcript.jsonl'
                result = native_result(SimpleNamespace(transcript_path=path))
                cancelled = (result.get('error') == STREAM_CANCELLED
                             and result.get('conversation_id') == conversation)
            self.messages.recover(conversation=self.mail_conversation, native_session=conversation,
                                  cancelled=cancelled, fresh=not conversation)
        self.events = queue.Queue()
        self.output = bytearray()
        self.sent = {}  # message number -> text, only for this native process
        self.received = set()
        self.missing_replay_after_result = False
        self.inputs = deque()  # Gemini's user_input events follow stdin order.
        self.current = None
        self.busy = False
        self.next_continue = 0
        self.thread = None
        self.turn = None
        self.request_id = 0
        self.requests = {}
        self.child = None
        self.claude_sid = None
        self.gemini_sid = None
        self.claude_refusal = None
        self.refusal_number = 0
        self.refusal_events = set()
        self.gemini_events = []
        self.restriction_held = False
        from claude_preference import Preference
        self.claude_preference = Preference()
        self.is_supervisor = read(Path(args.workspace) / '.runtime/supervision.json', {}).get('supervisor', False)
        self.startup_prompt = None
        config, self.run_worker = self.run_config()
        self.watchdog = NativeWatchdog(config.get('idle_seconds', 1800))

    def run_config(self):
        work = Path(self.args.workspace)
        resolved = work.resolve()
        data_root = Path(os.environ.get('RSTATION_AGENT_DATA', str(ROOT / 'agent_data'))).expanduser()
        try:
            paths = [work.parent / 'run.json', *data_root.glob('*/run.json')]
        except (OSError, RuntimeError):
            paths = [work.parent / 'run.json']
        matches = []
        seen = set()
        for path in paths:
            try:
                identity = path.resolve()
            except (OSError, RuntimeError):
                continue
            if identity in seen:
                continue
            seen.add(identity)
            try:
                config = read(path)
            except (OSError, ValueError, UnicodeError):
                continue
            if not isinstance(config, dict):
                continue
            for worker in config.get('workers', []):
                if not isinstance(worker, dict) or not worker.get('name'):
                    continue
                try:
                    worker_path = (path.parent / worker['name']).resolve()
                except (OSError, RuntimeError, ValueError):
                    continue
                if worker_path == resolved:
                    matches.append((config, worker))
        if len(matches) == 1:
            return matches[0]
        try:
            direct = read(work.parent / 'run.json', {})
        except (OSError, ValueError, UnicodeError):
            direct = {}
        if direct.get('role') == 'supervisor':
            return direct, None
        return {}, None

    def continue_ready(self):
        if self.is_supervisor:
            from supervision import sleeping
            if sleeping(self.args.workspace):
                return False
        return time.monotonic() >= self.next_continue

    def write(self, event):
        self.output.extend((json.dumps(event, ensure_ascii=False) + '\n').encode())

    def request(self, method, params, message=None):
        self.request_id += 1
        self.requests[self.request_id] = (method, message)
        self.write(dict(id=self.request_id, method=method, params=params))

    def codex_model(self):
        from native_auth import MODE_ENV
        if os.environ.get(MODE_ENV) == '1':
            return self.args.model
        # Main researchers adopt operator model changes only at turn boundaries.
        # A controller loaded before the edit can still pass its old --model.
        work = Path(self.args.workspace)
        config, worker = self.run_config()
        if not self.is_supervisor and config.get('role') != 'supervisor' and worker and worker.get('kind') == 'codex':
            from worker_control import effective_worker
            state = read(work / '.runtime/state.json', {})
            return effective_worker(worker, state).get('model') or self.args.model
        return self.args.model

    def send(self, text, number=None):
        if not self.busy:
            self.watchdog.activity()
        if self.args.kind == 'codex':
            params = dict(threadId=self.thread, input=[dict(type='text', text=text)])
            if self.turn:
                params['expectedTurnId'] = self.turn
                self.request('turn/steer', params, number)
            else:
                model = self.codex_model()
                if model:
                    params['model'] = model
                from native_auth import MODE_ENV
                if os.environ.get(MODE_ENV) != '1':
                    params['effort'] = reasoning_effort('codex', model)
                self.busy = True
                self.request('turn/start', params, number)
        else:
            key = 'event' if self.args.kind == 'gemini' else 'type'
            self.write({key: 'user', 'message': {'role': 'user', 'content': text}})
            self.inputs.append(number)
            self.busy = True
        if number is not None:
            self.sent[number] = text
            self.messages.mark([number], 'sent', conversation=self.mail_conversation)

    def send_pending(self, messages, initial_prompt=None):
        # Claude and Antigravity read instructions at turn boundaries. Carry a
        # bounded backlog together so one long turn cannot starve later mail.
        batch = []
        size = len(initial_prompt) + 2 if initial_prompt else 0
        for message in messages:
            text = prompt(message)
            if message.get('api_refusal_category') == 'reasoning_extraction':
                if batch:
                    break
                self.send(text, message['id'])
                return
            if batch and (self.args.kind == 'codex' or size + 2 + len(text) > 65536):
                break
            batch.append((message['id'], text))
            size += len(text) + (2 if len(batch) > 1 else 0)
        text = '\n\n'.join(part for _, part in batch)
        if initial_prompt:
            text = initial_prompt + '\n\n' + text
        self.send(text, batch[0][0])
        if len(batch) > 1:
            numbers = tuple(number for number, _ in batch)
            self.inputs[-1] = numbers
            self.sent.update({number: text for number in numbers})
            self.messages.mark(list(numbers), 'sent', conversation=self.mail_conversation)

    @property
    def native_session(self):
        return self.claude_sid or self.thread or getattr(self.args, 'conversation', None) or self.gemini_sid or self.fresh_native_sid

    def accepted(self, number, native_session=None):
        if number is not None:
            numbers = list(number) if isinstance(number, tuple) else [number]
            self.received.update(numbers)
            self.messages.mark(numbers, 'received', native_session=native_session or self.native_session)
            if self.sent.keys() <= self.received:
                self.missing_replay_after_result = False

    def can_send_message(self, message):
        # Claude can drop streamed stdin received during an active turn, leaving
        # its missing replay receipt to block every later operator message.
        # Keep those instructions durable until the native result closes the turn.
        if self.args.kind == 'claude' and self.busy:
            return False
        # Other backends accept steering before the current turn completes.
        return self.sent.keys() <= self.received

    def finish(self):
        self.messages.mark(self.received, 'delivered')
        for number in self.received:
            self.sent.pop(number, None)
        self.received.clear()
        self.current = None
        self.busy = bool(self.sent)
        # A successful native result does not acknowledge an input. Claude can
        # finish background work without replaying a streamed operator message.
        # Recover the saved session only after it becomes safely quiescent.
        self.missing_replay_after_result = self.args.kind == 'claude' and bool(self.sent)
        self.next_continue = time.monotonic() + 5

    def codex_event(self, event):
        if event.get('type') == 'rstation.turn_succeeded':
            return
        if 'id' in event and event['id'] in self.requests:
            method, number = self.requests.pop(event['id'])
            if 'error' in event:
                if method == 'turn/steer':
                    # Completion can race with delivery; start a new turn in
                    # the same process instead of losing the instruction.
                    self.messages.mark([number], 'queued')
                    self.sent.pop(number, None)
                    self.turn = None
                    self.busy = False
                    return
                emit({'type': 'error', 'message': str(event['error'])})
                raise RuntimeError('Codex request failed: ' + method)
            result = event.get('result', {})
            if method == 'initialize':
                self.write({'method': 'initialized', 'params': {}})
                params = dict(cwd=self.args.workspace, approvalPolicy='never', sandbox='danger-full-access')
                if model := self.codex_model():
                    params['model'] = model
                if self.args.conversation:
                    params.update(threadId=self.args.conversation, excludeTurns=True)
                self.request('thread/resume' if self.args.conversation else 'thread/start', params)
            elif method in {'thread/start', 'thread/resume'}:
                self.thread = result['thread']['id']
                started = {'type': 'thread.started', 'thread_id': self.thread}
                from native_auth import MODE_ENV, reported_model
                if os.environ.get(MODE_ENV) == '1':
                    started['model'] = result.get('model')
                    if not self.args.model:
                        self.args.model = reported_model('codex', started) or ''
                emit(started)
                if self.is_supervisor and not self.continue_ready():
                    self.startup_prompt = self.args.prompt
                else:
                    self.send(self.args.prompt)
            elif method in {'turn/start', 'turn/steer'}:
                self.turn = result.get('turnId') or result.get('turn', {}).get('id') or self.turn
                self.accepted(number)
            return
        method, params = event.get('method'), event.get('params', {})
        if method == 'turn/started':
            self.turn = params['turn']['id']; self.busy = True
            emit({'type': 'turn.started'})
        elif method == 'turn/completed':
            self.turn = None
            if params['turn']['status'] != 'completed':
                emit({'type': 'turn.failed', 'error': params['turn'].get('error')})
                raise RuntimeError('Codex turn failed')
            emit({'type': 'turn.completed'})
            self.finish()
            emit({'type': 'rstation.turn_succeeded'})
        elif method in {'item/started', 'item/completed'}:
            item = dict(params['item'])
            kinds = {'agentMessage': 'agent_message', 'commandExecution': 'command_execution',
                     'fileChange': 'file_change', 'mcpToolCall': 'mcp_tool_call',
                     'webSearch': 'web_search', 'collabAgentToolCall': 'collab_tool_call'}
            item['type'] = kinds.get(item['type'], item['type'])
            emit({'type': method.replace('/', '.'), 'item': item})
        elif method == 'error':
            emit({'type': 'error', 'message': str(params.get('error'))})
        elif 'id' in event and method:
            # Unexpected interactive tools must receive an answer, not hang.
            self.write({'id': event['id'], 'error': {'code': -32601,
                        'message': 'This researcher runs unattended; continue without interactive input.'}})
        else:
            # Retain deltas and tool progress for monitoring and idle detection.
            emit(event)

    def stream_event(self, event):
        if self.args.kind == 'gemini' and self.fresh_previous_sid:
            from fresh_approval import canonical_uuid
            from gemini_failover import conversation_ids
            identities = conversation_ids(event)
            sid = self.native_session
            if (len(identities) > 1 or (sid and identities - {sid}) or self.fresh_previous_sid in identities
                    or (event.get('event') == 'init' and not canonical_uuid(event.get('conversation_id')))):
                emit({'type': 'rstation.native_identity_conflict'})
                raise RuntimeError('Native conversation identity changed.')
            if identities:
                self.gemini_sid = next(iter(identities))
        elif self.args.kind == 'gemini' and not self.args.conversation:
            self.gemini_sid = (event.get('conversation_id')
                               or event.get('step_update', {}).get('conversation_id')
                               or event.get('result', {}).get('conversation_id')
                               or self.gemini_sid)
        if self.args.kind == 'claude':
            # This event is reserved for the wrapper's own exit.
            if event.get('type') == 'watchdog' and event.get('action') == 'resume_native':
                return
            if event.get('type') == 'system' and event.get('subtype') == 'init':
                self.claude_sid = event.get('session_id')
            if event.get('type') == 'system' and event.get('subtype') == 'model_refusal_no_fallback':
                self.claude_refusal = event
                if (event.get('api_refusal_category') == 'reasoning_extraction'
                        and isinstance(event.get('uuid'), str) and event['uuid'] in self.refusal_events):
                    return
            if event.get('type') == 'result':
                refusal = event if 'api_refusal_category' in event else self.claude_refusal
                self.claude_refusal = None
                if (refusal and refusal.get('api_refusal_category') == 'reasoning_extraction'
                        and claude_result_failed(event)):
                    self.continue_after_refusal(event, refusal)
                    return
        emit(event)
        if self.args.kind == "claude":
            self.claude_preference.observe(event)
        # Retry notices and tool heartbeats are not model progress.
        step = event.get('step_update', {})
        if (event.get('type') in {'assistant', 'user', 'stream_event', 'result'}
                or step.get('step_type') in {'agent_response', 'tool', 'user_input'}
                and step.get('state') in {'DONE', 'ACTIVE'}):
            self.watchdog.activity()
        if self.args.kind == 'gemini':
            step = event.get('step_update', {})
            if step.get('step_type') == 'user_input' and step.get('state') == 'DONE':
                self.gemini_events = []
                self.current = self.inputs.popleft() if self.inputs else None
                self.accepted(self.current)
            if step:
                projected = {k: step[k] for k in ('step_type', 'step_index', 'state', 'text_delta') if k in step}
                if step.get('step_type') == 'error_message' and not bare_retry_error(step):
                    # Do not retain structured error bodies, but never let
                    # projection turn a refusal or explicit failure into a bare retry.
                    projected['explicit_error'] = True
                self.gemini_events.append({'step_update': projected})
            if event.get('event') == 'result':
                self.gemini_events.append(event)
            if ((step.get('step_type') == 'agent_response' and step.get('state') == 'DONE')
                    or event.get('event') == 'result'):
                if not self.restriction_held and restriction_in_current_turn(self.gemini_events):
                    self.restriction_held = True
            if self.restriction_held:
                return
            if event.get('event') == 'result':
                if not completed_turn(self.gemini_events):
                    raise RuntimeError('Gemini turn failed')
                self.finish()
                emit({'type': 'rstation.turn_succeeded'})
        else:
            if event.get('type') == 'user':
                content = event.get('message', {}).get('content')
                if isinstance(content, list):
                    content = ''.join(p.get('text', '') for p in content if p.get('type') == 'text')
                for number, text in self.sent.items():
                    if text == content:
                        self.accepted(number, event.get('session_id'))
            if event.get('type') == 'result':
                if claude_result_failed(event):
                    raise RuntimeError('Claude turn failed')
                self.finish()
                emit({'type': 'rstation.turn_succeeded'})
                selection = self.claude_preference.select(self.args.model, idle=not self.busy and not self.output)
                if selection:self.write(selection)

    def continue_after_refusal(self, event, refusal):
        sid = self.claude_sid
        if (not isinstance(sid, str) or not sid or event.get('session_id', sid) != sid
                or refusal.get('session_id', sid) != sid
                or self.args.conversation and self.args.conversation != sid):
            emit(event)
            raise RuntimeError('Claude turn failed')
        native_id = refusal.get('uuid') or event.get('uuid')
        if isinstance(native_id, str) and native_id in self.refusal_events:
            return
        if not self.busy:
            emit(event)
            return
        launch = Path(self.args.prompt_file).parent.name
        self.refusal_number += 1
        self.messages.add(REASONING_NOTICE, refusal_session=sid, refused_messages=self.sent,
                          delivery_key=f'claude-reasoning-refusal:{launch}:{self.refusal_number}')
        if isinstance(native_id, str):
            self.refusal_events.add(native_id)
        self.sent.clear()
        self.received.clear()
        self.finish()
        emit(event)

    def run(self):
        from gemini_stream import native_environment
        from native_auth import MODE_ENV
        if os.environ.get(MODE_ENV) == '1':
            return self.run_native()
        config, _ = self.run_config()
        if self.args.kind == 'gemini' and (Path(self.args.workspace) / '.runtime' / 'gemini-sse-compat').is_file():
            config = dict(config, gemini_sse_compat=True)
        compact_launch = os.environ.pop('RSTATION_GEMINI_COMPACT', None)
        if self.args.kind == 'gemini' and compact_launch:
            from gemini_compaction import compact_once
            if not compact_once(Path(self.args.workspace).resolve(), self.args.conversation,
                                self.args.command, os.environ, compact_launch):
                emit({'event': 'result', 'result': {'status': 'ERROR', 'error': 'native compaction failed',
                      'conversation_id': self.args.conversation}})
                return 1
        with native_environment(self.args.kind, config, os.environ, self.args.model) as environment:
            return self.run_native(environment)

    def _stop_idle_claude(self, recovery, child_token):
        from controller_guard import pending_tools, stopped

        work = Path(self.args.workspace)
        pid = self.child.pid
        try:
            os.kill(pid, signal.SIGSTOP)
        except ProcessLookupError:
            return None
        try:
            if (not stopped(pid, child_token) or descendants(pid)
                    or group_has_work(os.getpgrp(), {os.getpid(), pid})):
                return None
            if self.run_worker:
                folder = work / '.runtime'
                state = read(folder / 'state.json', {})
                if ((work.parent / 'STOP').exists() or (folder / 'PAUSE').exists()
                        or pending_tools(work.parent, self.run_worker, state)):
                    return None
            # Give the stream reader a chance to dispatch late output before retrying.
            if select([self.child.stdout], [], [], 0)[0] or not self.events.empty():
                return None
            self.child.terminate()
            event = {'type': 'watchdog', **recovery}
            if (self.claude_sid and (not self.args.conversation or self.args.conversation == self.claude_sid)
                    and getattr(self.args, 'prompt_file', None)):
                emit(dict(event, launch=Path(self.args.prompt_file).parent.name,
                          wrapper_pid=os.getpid(), sid=self.claude_sid))
                return CLAUDE_WATCHDOG_EXIT
            emit(event)
            raise RuntimeError('Native CLI stalled; resume saved conversation')
        except (PermissionError, FileNotFoundError, ProcessLookupError):
            return None
        finally:
            try:
                os.kill(pid, signal.SIGCONT)
            except ProcessLookupError:
                pass

    def run_native(self, environment=None):
        fresh_start = os.environ.pop('RSTATION_FRESH_START', None)
        if self.args.kind == 'claude' and '--session-id' in self.args.command and not fresh_start:
            raise RuntimeError('Fresh conversation launch is no longer authorized.')
        if fresh_start:
            from worker_control import validate_fresh_wrapper
            validate_fresh_wrapper(self.args.workspace, fresh_start, self.args.model,
                                   self.args.command, self.args.kind, self.args.conversation)
            state = read(Path(self.args.workspace) / '.runtime/state.json', {})
            fresh = state.get('fresh_session', {})
            if fresh.get('previous_session_id'):
                self.messages.recover(conversation=self.mail_conversation, native_session=fresh['native_id'],
                                      previous_native_session=fresh['previous_session_id'], fresh=True)
        from native_auth import MODE_ENV
        if self.args.kind == 'gemini' and os.environ.get(MODE_ENV) != '1':
            refresh_context_budget(self.args.workspace, self.args.model)
        native = native_command(self.args.kind, self.args.command)
        if fresh_start and environment is not None:
            environment = {key: value for key, value in environment.items() if key != 'RSTATION_FRESH_START'}
        self.child = subprocess.Popen(native, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      text=True, bufsize=1, env=environment)
        info = Path(self.args.workspace) / '.runtime/live_input.json'
        child_token = pid_token(self.child.pid)
        save(info, dict(pid=self.child.pid, token=child_token, backend=self.args.kind))
        os.set_blocking(self.child.stdin.fileno(), False)
        def read_output():
            try:
                for line in self.child.stdout:
                    self.events.put(line)
            finally:
                self.events.put(None)
        threading.Thread(target=read_output, daemon=True).start()
        if self.args.kind == 'codex':
            self.request('initialize', {'clientInfo': {'name': 'rstation_workers', 'version': '0.1.0'}})
        else:
            pending = self.messages.pending(conversation=self.mail_conversation, native_session=self.native_session)
            if pending:
                # Fresh sessions still need the complete task, together with
                # queued guidance, before their first potentially long turn.
                self.send_pending(pending, None if self.args.conversation else self.args.prompt)
            else:
                self.send(self.args.prompt)
        input_closed = False
        try:
            while True:
                if self.output and not self.restriction_held:
                    try:
                        count = os.write(self.child.stdin.fileno(), self.output[:65536])
                        del self.output[:count]
                    except BlockingIOError:
                        pass
                    except BrokenPipeError:
                        # A native CLI can close stdin while its final stdout
                        # events are still queued. Drain them before recovery;
                        # unacknowledged messages remain durable for the next CLI.
                        input_closed = True
                        self.output.clear()
                try:
                    line = self.events.get(timeout=.1)
                except queue.Empty:
                    line = ''
                if line is None:
                    code = self.child.wait() or 1  # An unrequested native exit needs recovery.
                    return 1 if self.args.kind == 'claude' and code == CLAUDE_WATCHDOG_EXIT else code
                if line:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(event, dict):
                        if self.args.kind == 'codex': self.codex_event(event)
                        else: self.stream_event(event)
                if self.restriction_held:
                    continue
                if self.args.kind in {'claude', 'gemini'}:
                    from worker_control import checkpoint_requested
                    waiting = not self.busy and (checkpoint_requested(self.args.workspace) or
                              self.is_supervisor and not self.continue_ready())
                    recovery = self.watchdog.check(self.child.pid, waiting=waiting,
                                                   missing_replay=self.missing_replay_after_result)
                    if recovery:
                        if self.args.kind == 'claude' and recovery['action'] == 'resume_native':
                            code = self._stop_idle_claude(recovery, child_token)
                            if code is not None:
                                return code
                        else:
                            emit({'type': 'watchdog', **recovery})
                        if self.args.kind == 'gemini' and recovery['action'] == 'resume_native':
                            # Close the race with a tool starting after inspection.
                            os.kill(self.child.pid, signal.SIGSTOP)
                            try:
                                if (not descendants(self.child.pid) and
                                        not group_has_work(os.getpgrp(), {os.getpid(), self.child.pid})):
                                    raise RuntimeError('Native CLI stalled; resume saved conversation')
                            finally:
                                os.kill(self.child.pid, signal.SIGCONT)
                from worker_control import offer_checkpoint
                if offer_checkpoint(self):
                    continue
                ready = self.args.kind != 'codex' or (self.thread is not None and (not self.busy or self.turn is not None))
                # Long messages cannot block output, tools or the controller.
                preference_wait = self.args.kind == 'claude' and self.claude_preference.waiting()
                if ready and not self.output and not input_closed and not preference_wait:
                    pending = self.messages.pending(conversation=self.mail_conversation,
                                                    native_session=self.native_session)
                    if pending and self.can_send_message(pending[0]):
                        if self.is_supervisor:
                            from supervision import wake
                            wake(self.args.workspace)
                        self.send_pending(pending)
                    elif not pending and not self.busy and self.continue_ready():
                        self.send(self.startup_prompt or 'Continue.')
                        self.startup_prompt = None
        finally:
            self.child.stdin.close()
            if self.child.poll() is None:
                self.child.terminate()
                try: self.child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.child.kill(); self.child.wait()
            self.child.stdout.close()
            info.unlink(missing_ok=True)


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--kind', choices=['codex', 'claude', 'gemini'], required=True)
    p.add_argument('--workspace', required=True)
    p.add_argument('--prompt-file', required=True)
    p.add_argument('--model', required=True)
    p.add_argument('--conversation', default='')
    p.add_argument('command', nargs=argparse.REMAINDER)
    args = p.parse_args()
    args.command = args.command[1:] if args.command[:1] == ['--'] else args.command
    args.prompt = Path(args.prompt_file).read_text()
    def stop(*_): raise SystemExit(0)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        raise SystemExit(LiveCLI(args).run())
    except (OSError, RuntimeError, ValueError) as exc:
        print('Live CLI stopped: ' + type(exc).__name__ + ': ' + str(exc), file=sys.stderr)
        raise SystemExit(1)


if __name__ == '__main__':
    main()
