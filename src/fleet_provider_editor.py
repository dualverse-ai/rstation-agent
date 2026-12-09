"""Project one provider save onto trusted SSH targets."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import PurePosixPath
import re
import shlex
import subprocess
import threading
from urllib.parse import urlsplit


FAMILIES = ('gemini', 'claude', 'codex')
NAME = re.compile(r'[A-Za-z0-9_]{1,40}')
ACCOUNT = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}\$?')
HOST = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,252}')
PREVIEW = re.compile(r'[^\x00-\x1f\x7f]{0,6}\*\*')
OUTPUT_LIMIT = 1024 * 1024


def _url(value, *, writing=False):
    if not isinstance(value, str) or any(c.isspace() or ord(c) < 32 or c == '\x7f' for c in value):
        return ''
    try:
        parts = urlsplit(value)
        if parts.scheme not in ('https', 'http') or not parts.hostname or '\\' in value:
            return ''
        if writing and (parts.username is not None or '?' in value or '#' in value):
            return ''
        host = parts.netloc.rsplit('@', 1)[-1]
        port = parts.port
        if host.endswith(':') and port is None:
            return ''
        return parts._replace(netloc=host, query='', fragment='').geturl()
    except ValueError:
        return ''


def _name(value):
    if not isinstance(value, str) or not NAME.fullmatch(value):
        raise ValueError('Invalid provider name.')
    return value


def _names(values):
    if not isinstance(values, list):
        raise ValueError('Expected a list of provider names.')
    names = [_name(value) for value in values]
    if len({name.lower() for name in names}) != len(names):
        raise ValueError('Provider names must be unique.')
    return names


def _validate(payload):
    if (not isinstance(payload, dict) or payload.keys() - {'family', 'set', 'remove', 'order'}
            or payload.get('family') not in FAMILIES):
        raise ValueError('Invalid provider edit.')
    removes = _names(payload.get('remove', []))
    order = _names(payload['order']) if 'order' in payload else None
    seen = {name.lower() for name in removes}
    updates = payload.get('set', [])
    if not isinstance(updates, list):
        raise ValueError('Expected a list of provider edits.')
    edits = []
    for row in updates:
        if not isinstance(row, dict) or row.keys() - {
                'name', 'new_name', 'base_url', 'api_key', 'enabled', 'add'}:
            raise ValueError('Invalid provider edit fields.')
        name = _name(row.get('name'))
        new_name = _name(row.get('new_name', name))
        affected = {name.lower(), new_name.lower()}
        if affected & seen:
            raise ValueError('Each provider can be changed once per save.')
        seen.update(affected)
        for field in ('enabled', 'add'):
            if field in row and type(row[field]) is not bool:
                raise ValueError('Invalid provider edit flag.')
        if 'api_key' in row:
            key = row['api_key']
            if (not isinstance(key, str) or not key.strip() or len(key) > 8192
                    or key.splitlines() != [key] or '\x00' in key):
                raise ValueError('Invalid replacement key.')
        edit = {**row}
        if 'base_url' in row:
            endpoint = _url(row['base_url'], writing=True)
            if not endpoint:
                raise ValueError('Invalid provider endpoint.')
            edit['base_url'] = endpoint
        if row.get('add') and (new_name != name or not {'api_key', 'base_url'} <= row.keys()):
            raise ValueError('Adding a provider requires an endpoint and key.')
        edits.append(edit)
    return payload['family'], edits, removes, order


def _snapshot(raw, account):
    if (not isinstance(raw, dict) or 'account' not in raw or raw['account'] != account
            or not isinstance(raw.get('families'), list)):
        raise ValueError('Invalid provider inventory or account.')
    families = {}
    legacy = False
    for entry in raw['families']:
        family = entry['family']
        if family not in FAMILIES or family in families or not isinstance(entry['providers'], list):
            raise ValueError('Invalid provider inventory.')
        rows = entry['providers']
        names = _names([row['name'] for row in rows])
        providers = {}
        for name, row in zip(names, rows):
            enabled = row.get('enabled', True)
            if type(enabled) is not bool or not isinstance(row.get('base_url'), str):
                raise ValueError('Invalid provider record.')
            preview = row.get('key_preview')
            if 'enabled' not in row:
                legacy = True
                preview = '**'
            elif not isinstance(preview, str) or not PREVIEW.fullmatch(preview):
                preview = '**'
            providers[name] = {'name': name, 'base_url': _url(row['base_url']),
                               'key_preview': preview, 'enabled': enabled}
        families[family] = providers
    if families.keys() != set(FAMILIES):
        raise ValueError('Incomplete provider inventory.')
    return families, legacy


def _target(raw):
    target = dict(raw)
    if (not isinstance(target.get('label'), str) or not target['label']
            or not HOST.fullmatch(target.get('host', ''))
            or not ACCOUNT.fullmatch(target.get('run_as', ''))):
        raise ValueError('Invalid provider target.')
    for field in ('python', 'main', 'data_dir'):
        value = target.get(field)
        if (not isinstance(value, str) or '\x00' in value or '\n' in value
                or not PurePosixPath(value).is_absolute()):
            raise ValueError('Provider target paths must be absolute.')
    account = target.get('account')
    if account is not None and not ACCOUNT.fullmatch(account):
        raise ValueError('Invalid provider account.')
    for field in ('families', 'add_families'):
        if field in target:
            values = target[field]
            if not isinstance(values, (list, tuple)) or any(value not in FAMILIES for value in values):
                raise ValueError('Invalid provider target families.')
            target[field] = frozenset(values)
    return target


def _can_add(target, family, current):
    families = target.get('families')
    scoped = target.get('add_families')
    if scoped is not None:
        return family in scoped and (families is None or family in families)
    enabled = (family in families if families is not None
               else any(row['enabled'] for row in current.values()))
    return enabled and target.get('account') is None


def _project(family, edits, removes, order, current, *, can_add, legacy):
    # Keep the original slot for renames and retain host-local definitions.
    names = {name: row['enabled'] for name, row in current.items()}
    remove = [name for name in removes if name in current]
    for name in remove:
        del names[name]
    updates = []
    added = set()
    for row in edits:
        name = row['name']
        final = row.get('new_name', name)
        exists = name in current
        explicit_add = row.get('add', False)
        if explicit_add and not can_add:
            continue
        if explicit_add and exists:
            existing = current[name]
            if (existing['base_url'] != row['base_url']
                    or existing['enabled'] != row.get('enabled', True)):
                return None, 'conflict', set()
            # The add may already have committed. Never rotate its key on retry.
            added.add(name)
            continue
        if not exists and not explicit_add:
            continue
        if final != name and final.lower() in {existing.lower() for existing in names if existing != name}:
            return None, 'conflict', set()
        if not exists and name.lower() in {existing.lower() for existing in names}:
            return None, 'conflict', set()
        before = names.get(name, True)
        enabled = row.get('enabled', before)
        if legacy and not enabled:
            return None, 'unsupported', set()
        update = {k: row[k] for k in ('name', 'api_key') if k in row}
        if 'base_url' in row:
            update['base_url'] = row['base_url']
        if final != name:
            update['new_name'] = final
        if enabled != before:
            update['enabled'] = enabled
        if final != name:
            names = {final if old == name else old: state for old, state in names.items()}
        names[final] = enabled
        if explicit_add:
            added.add(name)
        if len(update) > 1:
            updates.append(update)
    payload = {'family': family}
    if updates:
        payload['set'] = updates
    if remove:
        payload['remove'] = remove
    if order is not None:
        active = [name for name, enabled in names.items() if enabled]
        requested = [name for name in order if names.get(name)]
        included = set(requested)
        moved = iter(requested)
        projected = [next(moved) if name in included else name for name in active]
        payload['order'] = projected
    status = 'unchanged' if len(payload) == 1 else 'ok'
    return payload, status, added


class FleetEditor:
    """Fleet edits use the CLI payload plus an explicit `add: true` on new rows.

    targets are private operator settings. `families` declares enabled families
    when they cannot be inferred from the active inventory. `add_families` opts
    into additions for a private account, or restricts additions on a shared one.
    """

    def __init__(self, targets, *, run=None, timeout=30):
        self.targets = tuple(_target(target) for target in targets)
        labels = {target['label'] for target in self.targets}
        files = {(target['host'], PurePosixPath(target['data_dir']), target.get('account'))
                 for target in self.targets}
        if len(labels) != len(self.targets) or len(files) != len(self.targets):
            raise ValueError('Provider targets must be unique.')
        self._run = run or subprocess.run
        self._timeout = timeout
        self._lock = threading.Lock()

    def _ssh(self, target, args, stdin=''):
        remote = ['/usr/sbin/runuser', '-u', target['run_as'], '--', *args]
        command = ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10',
                   '--', target['host'], shlex.join(remote)]
        try:
            reply = self._run(command, input=stdin, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=self._timeout,
                              encoding='utf-8')
        except subprocess.TimeoutExpired:
            return None, 'timeout'
        except OSError:
            return None, 'unreachable'
        except UnicodeError:
            return None, 'invalid_response'
        if reply.returncode == 255:
            return None, 'unreachable'
        return reply, 'ok'

    def _request(self, target, action, payload=None):
        args = [target['python'], target['main']]
        if PurePosixPath(target['main']).name != 'provider_editor.py':
            args.append('providers')
        args.extend([action, '--data-dir', target['data_dir']])
        account = target.get('account')
        if account is not None:
            args.extend(['--account', account])
        reply, status = self._ssh(target, args, '' if payload is None else json.dumps(payload))
        if reply is None:
            return None, status
        if reply.returncode:
            return None, 'failed'
        try:
            if len(reply.stdout) > OUTPUT_LIMIT:
                return None, 'invalid_response'
            snapshot = _snapshot(json.loads(reply.stdout), account)
        except (ValueError, TypeError, KeyError, RecursionError):
            return None, 'invalid_response'

        # The CLI returns identical inventories for missing and empty files.
        if action == 'list' and not any(snapshot[0].values()):
            filename = f'providers.{account}.env' if account is not None else 'providers.env'
            path = PurePosixPath(target['data_dir']) / filename
            probe, status = self._ssh(target, ['/usr/bin/test', '-f', str(path)])
            if probe is None:
                return None, status
            if probe.returncode:
                return None, 'missing_file' if probe.returncode == 1 else 'failed'
        return snapshot, 'ok'

    @staticmethod
    def _response(outcomes, *, complete=True):
        merged = {family: {} for family in FAMILIES}
        results = []
        for label, status, inventory in outcomes:
            results.append({'target': label, 'status': status})
            if status not in ('ok', 'unchanged'):
                complete = False
            if inventory is None:
                continue
            for family, rows in inventory.items():
                for name, row in rows.items():
                    existing = merged[family].setdefault(name, dict(row))
                    existing['enabled'] |= row['enabled']
                    for field in ('base_url', 'key_preview'):
                        if existing[field] != row[field]:
                            existing[field] = '' if field == 'base_url' else '**'
        return {'families': [{'family': family, 'providers': list(rows.values())}
                             for family, rows in merged.items()],
                'results': results, 'complete': complete and bool(results)}

    def _fanout(self, work):
        with ThreadPoolExecutor(max_workers=8) as workers:
            return list(workers.map(work, self.targets))

    def list(self):
        def read(target):
            snapshot, status = self._request(target, 'list')
            return target['label'], status, snapshot[0] if snapshot is not None else None

        with self._lock:
            return self._response(self._fanout(read))

    def edit(self, payload):
        family, edits, removes, order = _validate(payload)
        requested = {row['name'] for row in edits if row.get('add')}

        def save(target):
            label = target['label']
            snapshot, status = self._request(target, 'list')
            if snapshot is None:
                return (label, status, None), set()
            inventory, legacy = snapshot
            current = inventory[family]
            projected, status, added = _project(
                family, edits, removes, order, current,
                can_add=_can_add(target, family, current), legacy=legacy)
            if status != 'ok':
                return (label, status, inventory), added
            saved, status = self._request(target, 'edit', projected)
            if saved is not None:
                return (label, status, saved[0]), added
            # A timeout may have occurred after the atomic replacement.
            observed, _ = self._request(target, 'list')
            return (label, status, observed[0] if observed is not None else None), set()

        with self._lock:
            outcomes = self._fanout(save)
            achieved = set().union(*(added for _, added in outcomes))
            return self._response((outcome for outcome, _ in outcomes),
                                  complete=requested <= achieved)
