"""Durable operator messages for the private CLI workers."""
from datetime import datetime, timezone
from functools import cached_property
import json
import os
from pathlib import Path
import re
from common import lock, read, save


def now():
    return datetime.now(timezone.utc).isoformat()


def timestamp(value):
    if type(value) in (int, float):
        return value if 0 < value < float('inf') else None
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
            return parsed.timestamp() if parsed.tzinfo is not None else None
        except (ValueError, OverflowError, OSError):
            pass
    return None


def received_in(message, sid):
    return bool(sid) and (message.get('received_sid') == sid or
                          any(receipt['sid'] == sid for receipt in message.get('receipts', ())))


def latest_receiving_sid(message):
    receipts = message.get('receipts')
    return receipts[-1]['sid'] if receipts else message.get('received_sid')


def record_receipt(message, sid, stamp, *, inferred=False):
    previous_receive = 'received_at' in message or 'first_received_at' in message
    message.setdefault('first_received_at', message.get('received_at', stamp))
    message.setdefault('received_at', message['first_received_at'])
    if sid and not received_in(message, sid):
        if previous_receive and not inferred:
            message.setdefault('receipts', []).append(dict(sid=sid, at=stamp))
        else:
            message['received_sid'] = sid


class LegacyReceipts:
    def __init__(self, runtime, sid):
        self.runtime = runtime
        self.sid = sid

    @cached_property
    def evidence(self):
        try:
            return self.read_evidence()
        except (OSError, ValueError, AttributeError, TypeError):
            return None

    def read_evidence(self):
        state = read(self.runtime / 'state.json', {})
        if state.get('token') != self.sid:
            return None
        changes = []
        if 'session_recovery' in state:
            changes.append(timestamp(state['session_recovery'].get('at')))
        for archive in (self.runtime / 'session-recovery').glob('*-launch-*'):
            changes.append(timestamp(read(archive / 'recovery.json', {}).get('at')))
        for archive in self.runtime.glob('worker-fresh-*.json'):
            if not archive.name.endswith('-receipt.json'):
                changes.append(timestamp(read(archive, {}).get('archived_at')))
        for archive in (self.runtime / 'session-adoption-history').glob('*.json'):
            adoption = read(archive, {})
            if not adoption.get('request') or 'previous_state' not in adoption:
                return None
            changes.append(timestamp(adoption.get('adopted_at', archive.stat().st_mtime)))
        if 'session_adoption' in state:
            adoption = state['session_adoption']
            path = self.runtime / 'session-adoption-history' / (adoption.get('id', '') + '.json')
            if not path.is_file():
                changes.append(timestamp(adoption.get('adopted_at')))
        fresh = state.get('fresh_session')
        if fresh is not None:
            bound = timestamp(fresh.get('bound_at'))
            if fresh.get('phase') != 'bound' or fresh.get('native_id') != self.sid:
                return None
            if bound is None:
                # The binding event is in this transcript. Its last write is
                # an upper bound for the event time on older launchers.
                launch = fresh.get('launch', '')
                if not re.fullmatch(r'launch_[0-9]+', launch):
                    return None
                bound = (self.runtime / launch / 'transcript.jsonl').stat().st_mtime
            changes.append(bound)
        if None in changes:
            return None

        launches = []
        for folder in self.runtime.glob('launch_*'):
            if re.fullmatch(r'launch_[0-9]+', folder.name) and (folder / 'prompt.txt').is_file():
                launches.append(((folder / 'prompt.txt').stat().st_mtime, folder))
        return max(changes, default=0), sorted(launches, reverse=True), timestamp(state.get('started'))

    def matches(self, message):
        received = timestamp(message.get('received_at'))
        if received is None or self.evidence is None:
            return False
        changed, launches, started = self.evidence
        if received <= changed:
            return False
        try:
            for launch_start, folder in launches:
                if launch_start <= received:
                    return self.launch_sid(folder / 'transcript.jsonl') == self.sid
        except (OSError, ValueError, AttributeError, TypeError):
            return False
        return started is not None and changed <= started <= received

    @staticmethod
    def launch_sid(path):
        from gemini_failover import conversation_ids

        sid = None
        with path.open() as transcript:
            for line in transcript:
                if not line.endswith('\n'):
                    break
                event = json.loads(line)
                if not isinstance(event, dict):
                    continue
                identities = conversation_ids(event)
                for field in ('session_id', 'thread_id'):
                    if isinstance(event.get(field), str) and event[field]:
                        identities.add(event[field])
                if sid:
                    identities.add(sid)
                if len(identities) > 1:
                    return None
                if identities:
                    sid = next(iter(identities))
        return sid


class Messages:
    def __init__(self, workspace):
        self.path = Path(workspace) / '.runtime/operator_messages.json'
        self.lock_path = self.path.with_suffix('.lock')

    def _update(self, action):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with lock(self.lock_path) as handle:
            owner = None
            if os.geteuid() == 0:
                # Root sends must leave both files accessible to the worker.
                parent = self.path.parent.stat()
                owner = (parent.st_uid, parent.st_gid)
                os.fchown(handle.fileno(), *owner)
            data = read(self.path, {'next': 1, 'messages': []})
            result = action(data)
            save(self.path, data, owner=owner)
            if any(m.get('owner_message') for m in data['messages']) or (self.path.parent / 'owner_history.json').exists():
                from owner_history import sync_safely
                sync_safely(self.path.parent.parent, data, owner)
            return result

    def add(self, text, *, source=None, delivery_key=None, priority=None, owner_reference=None,
            refusal_session=None, refused_messages=()):
        if not text.strip():
            raise ValueError('The message is empty.')
        owner_message = None
        if owner_reference is not None:
            from owner_history import provenance
            owner_message = provenance(owner_reference)
        def add(data):
            if delivery_key:
                existing = next((m for m in data['messages'] if m.get('delivery_key') == delivery_key), None)
                if existing:
                    if owner_message is not None and (existing.get('owner_message') != owner_message or existing['text'] != text):
                        raise ValueError('Duplicate owner delivery conflicts with the recorded message.')
                    return existing['id']
            for message in data['messages']:
                if message['id'] in refused_messages and message['status'] in {'sent', 'received'}:
                    message.update(status='cancelled', cancelled_at=now())
            number = data['next']
            data['next'] += 1
            data['messages'].append(dict(id=number, text=text if owner_message else text.strip(), status='queued', queued_at=now()))
            if owner_message is not None:
                data['messages'][-1]['owner_message'] = owner_message
            if source:
                data['messages'][-1]['source'] = source
            if delivery_key:
                data['messages'][-1]['delivery_key'] = delivery_key
            if refusal_session is not None:
                message = data['messages'].pop()
                message.update(native_session=refusal_session, api_refusal_category='reasoning_extraction')
                data['messages'].insert(0, message)
            if priority == 'owner':
                message = data['messages'].pop()
                message['priority'] = 'owner'
                # Physical order also supports live wrappers loaded before upgrade.
                index = next((i for i, m in enumerate(data['messages'])
                              if m['status'] == 'queued' and m.get('priority') != 'owner'), len(data['messages']))
                data['messages'].insert(index, message)
            return number
        return self._update(add)

    def list(self):
        return read(self.path, {'messages': []})['messages']

    def pending(self, *, conversation=None, native_session=None):
        queued = [m for m in self.list() if m['status'] == 'queued' and
                  not received_in(m, native_session) and
                  ('native_session' not in m or m['native_session'] == native_session) and
                  (conversation is None or m.get('conversation') == conversation or
                   not any(key in m for key in ('sent_at', 'received_at', 'first_received_at')))]
        # Supervisor mailbox notifications can accumulate while a researcher is
        # busy. Direct operator input must not wait behind that backlog. These
        # keys are set by the mailbox/scheduler, never inferred from message text
        # or its display label. Stable sorting preserves FIFO within each class
        # and leaves the durable history and delivery receipts unchanged.
        return sorted(queued, key=lambda m: m.get('delivery_key', '').startswith(
            ('supervision:', 'supervision-reflection:')))

    def mark(self, numbers, status, *, conversation=None, native_session=None):
        if not numbers:
            return
        def update(data):
            for message in data['messages']:
                if message['id'] in numbers and message['status'] != 'delivered':
                    if message['status'] == 'received' and status not in {'received', 'delivered'}:
                        continue
                    stamp = now()
                    if status == 'sent' and conversation is not None:
                        message['conversation'] = conversation
                    if status == 'received':
                        if message['status'] == 'received' and message.get('received_sid'):
                            continue
                        record_receipt(message, native_session, stamp)
                    else:
                        message[status + '_at'] = stamp
                        if status == 'delivered':
                            message.pop('delivered_on_resume', None)
                    message['status'] = status
        self._update(update)

    def recover(self, *, conversation=None, native_session=None, cancelled=False,
                previous_native_session=None, fresh=False):
        legacy = LegacyReceipts(self.path.parent, native_session) if native_session and not fresh else None
        def reset(data):
            for message in data['messages']:
                interrupted_receipt = message['status'] == 'delivered' and message.get('delivered_on_resume')
                if interrupted_receipt and not fresh:
                    continue
                if not interrupted_receipt and message['status'] not in {'sent', 'received'}:
                    continue
                received = message['status'] == 'received' or interrupted_receipt
                if previous_native_session:
                    # Carry unfinished receipts from the session being replaced
                    # into the mailbox for the approved fresh request.
                    if not received or latest_receiving_sid(message) != previous_native_session:
                        continue
                elif message.get('conversation') != conversation:
                    continue
                if received and message.get('api_refusal_category'):
                    message.update(status='delivered', delivered_at=now())
                elif cancelled:
                    message.update(status='cancelled', cancelled_at=now())
                elif received and (received_in(message, native_session) or
                                   (not latest_receiving_sid(message) and legacy and legacy.matches(message))):
                    record_receipt(message, native_session, message.get('received_at') or now(), inferred=True)
                    if not interrupted_receipt:
                        message.update(status='delivered', delivered_at=now(), delivered_on_resume=True)
                else:
                    message['status'] = 'queued'
                    message.pop('delivered_on_resume', None)
                    if previous_native_session:
                        message['conversation'] = conversation
        self._update(reset)

    def cancel_queued(self, prefix):
        def cancel(data):
            for message in data['messages']:
                if message['status'] == 'queued' and message.get('delivery_key', '').startswith(prefix):
                    message.update(status='cancelled', cancelled_at=now())
        self._update(cancel)


def prompt(message):
    if message.get('api_refusal_category') == 'reasoning_extraction':
        return message['text']
    if message.get('source'):
        return message['source'] + ':\n\n' + message['text']
    return 'Message from your operator:\n\n' + message['text']
