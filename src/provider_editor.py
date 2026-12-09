"""Local JSON CLI for the account's existing provider env file."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import pwd
import re
import stat
import sys
import tempfile
from urllib.parse import urlsplit

from common import ROOT, url
import providers


ACCOUNT = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}\$?')
FIELDS = {'api_key': 'API_KEY', 'base_url': 'BASE_URL'}


def _target(folder, account):
    if account is None:
        return providers.account_file(folder)
    if not ACCOUNT.fullmatch(account):
        raise ValueError('Invalid account name.')
    return folder / f'providers.{account}.env'


def _public_url(base_url):
    # Older files may contain URLs with credentials or query parameters.
    try:
        parts = urlsplit(base_url)
        host = parts.netloc.rsplit('@', 1)[-1]
        return parts._replace(netloc=host, query='', fragment='').geturl()
    except ValueError:
        return ''


def _public_row(route, *, enabled):
    visible = min(6, len(route.api_key) - 1)
    return {'name': route.name, 'base_url': _public_url(route.base_url),
            'key_preview': route.api_key[:visible] + '**', 'enabled': enabled}


def _public(path, values):
    families = []
    for family in providers.FAMILIES:
        names = _order(values, family, path)
        entries = []
        for name in names:
            route = providers._provider(values, family, name)
            entries.append(_public_row(route, enabled=True))
        for name in sorted(providers._defined_names(values, family) - set(names)):
            try:
                route = providers._provider(values, family, name)
            except ValueError:
                continue
            entries.append(_public_row(route, enabled=False))
        families.append({'family': family, 'providers': entries})
    account = None if path.name == providers.FILE else path.name[len('providers.'):-len('.env')]
    return {'account': account, 'file': str(path), 'families': families}


def _order(values, family, path):
    return providers._names(values.get(f'{family.upper()}_PROVIDERS', ''), family, path)


def _valid_name(name):
    if not isinstance(name, str) or not providers.NAME.fullmatch(name):
        raise ValueError('Provider names must use 1-40 letters, digits or underscores.')
    return name


def _name_list(items):
    if not isinstance(items, list):
        raise ValueError('remove and order must be arrays of provider names.')
    names = [_valid_name(item) for item in items]
    if len(set(names)) != len(names):
        raise ValueError('Each provider name must appear only once per list.')
    return names


def _field(edit, field):
    value = edit[field]
    if not isinstance(value, str) or not value.strip() or value.splitlines() != [value] or '\x00' in value:
        raise ValueError(f'{field} must be a nonempty single-line string.')
    value = value.strip()
    if field == 'base_url':
        url(value, 'base_url')
    return value


def _changes(path, values, payload):
    if not isinstance(payload, dict) or payload.keys() - {'family', 'set', 'remove', 'order'}:
        raise ValueError('Expected a provider edit object with family, set, remove and order fields.')
    family = payload.get('family')
    if family not in providers.FAMILIES:
        raise ValueError('family must be gemini, claude or codex.')

    order_key = f'{family.upper()}_PROVIDERS'
    original_order = _order(values, family, path)
    changes = {}
    removed = set(_name_list(payload.get('remove', [])))
    # The legacy field blocks override references to removed, renamed or explicitly disabled names.
    blocked_key = providers.retired_names_key(family)
    original_blocked = set(providers._names(values.get(blocked_key, ''), family, path))
    blocked = original_blocked | removed
    for name in removed:
        prefix = providers._prefix(family, name)
        changes.update(dict.fromkeys(prefix + field for field in providers.PROVIDER_FIELDS))
    names = [name for name in original_order if name not in removed]

    edited = set()
    validate = []
    updates = payload.get('set', [])
    if not isinstance(updates, list):
        raise ValueError('set must be an array of provider edits.')
    for edit in updates:
        if not isinstance(edit, dict) or edit.keys() - {'name', 'new_name', 'enabled', *FIELDS}:
            raise ValueError('Invalid provider edit fields.')
        name = _valid_name(edit.get('name'))
        new_name = _valid_name(edit.get('new_name', name))
        if {name, new_name} & (removed | edited):
            raise ValueError('Each provider can be edited or removed once per save.')
        edited.update((name, new_name))
        source = providers._prefix(family, name)
        target = providers._prefix(family, new_name)
        exists = name in names or providers._defined(values, family, name)
        enabled = edit.get('enabled', name in names or not exists)
        if not isinstance(enabled, bool):
            raise ValueError('enabled must be a boolean.')
        if name != new_name:
            if not exists:
                raise ValueError('Rename source does not exist.')
            if new_name in names or providers._defined(values, family, new_name):
                raise ValueError('Rename destination already exists.')
            blocked.add(name)
            for field in providers.PROVIDER_FIELDS:
                changes[source + field] = None
                if source + field in values:
                    changes[target + field] = values[source + field]
        if enabled:
            if name in names:
                names[names.index(name)] = new_name
            else:
                names.append(new_name)
            blocked.discard(new_name)
        else:
            if name in names:
                names.remove(name)
            if 'enabled' in edit or name != new_name or name in blocked:
                blocked.add(new_name)
        for field, suffix in FIELDS.items():
            if field in edit:
                changes[target + suffix] = _field(edit, field)
        validate.append(new_name)

    if 'order' in payload:
        order = _name_list(payload['order'])
        if set(order) != set(names):
            raise ValueError('order must include each enabled provider in the final family list once.')
        names = order
        changes[providers.order_scope_key(family)] = 'global'
    if names != original_order:
        changes[order_key] = ','.join(names)
    if blocked != original_blocked:
        changes[blocked_key] = ','.join(sorted(blocked)) if blocked else None
    prospective = {**values, **changes}
    for name in validate:
        providers._provider(prospective, family, name)
    return {key: value for key, value in changes.items() if values.get(key) != value}


def _rewrite(original, changes):
    lines = original.splitlines(keepends=True)
    # Preserve the last-assignment convention and leave unrelated bytes intact.
    last = {}
    for index, line in enumerate(lines):
        pair = providers._assignment(line)
        if pair is not None and pair[0] in changes:
            last[pair[0]] = index
            lines[index] = ''
    newline = '\r\n' if '\r\n' in original else '\n'
    additions = []
    for key, value in changes.items():
        if value is None:
            continue
        line = f'{key}="{value}"{newline}'
        if key in last:
            lines[last[key]] = line
        else:
            additions.append(line)
    result = ''.join(lines)
    if additions and result and not result.endswith(('\r', '\n')):
        result += newline
    return result + ''.join(additions)


def _read(path):
    def open_regular(name, flags):
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    try:
        with open(path, encoding='utf-8', newline='', opener=open_regular) as source:
            details = os.fstat(source.fileno())
            if not stat.S_ISREG(details.st_mode):
                raise ValueError('Expected a regular provider file.')
            return source.read(), details
    except FileNotFoundError:
        return '', None


def _write(path, text, previous, account):
    uid, gid = os.geteuid(), os.getegid()
    if previous is not None:
        uid, gid = previous.st_uid, previous.st_gid
    elif account is not None and uid == 0:
        try:
            owner = pwd.getpwnam(account)
        except KeyError:
            pass
        else:
            uid, gid = owner.pw_uid, owner.pw_gid

    fd, temporary = tempfile.mkstemp(prefix='.providers-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='') as output:
            current = os.fstat(output.fileno())
            if (uid, gid) != (current.st_uid, current.st_gid):
                os.fchown(output.fileno(), uid, gid)
            output.write(text)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def edit(folder, account, payload):
    _target(folder, account)
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Lock a stable inode shared across accounts and across atomic replacements.
    directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        path = _target(folder, account)
        original, previous = _read(path)
        updated = _rewrite(original, _changes(path, providers._settings(original), payload))
        result = _public(path, providers._settings(updated))
        if updated != original:
            _write(path, updated, previous, account)
        return result
    finally:
        os.close(directory)


def cli(argv=None, default_folder=None):
    parser = argparse.ArgumentParser(prog='main.py providers' if argv is not None else None)
    if default_folder is None:
        default_folder = Path(os.environ.get('RSTATION_AGENT_DATA', ROOT / 'agent_data'))
    parser.add_argument('action', choices=('list', 'edit', 'refresh'))
    parser.add_argument('--data-dir', type=Path, default=default_folder)
    parser.add_argument('--account')
    args = parser.parse_args(argv)
    try:
        folder = args.data_dir.expanduser().resolve()
        if args.action == 'edit':
            try:
                payload = json.load(sys.stdin)
            except (json.JSONDecodeError, RecursionError):
                raise ValueError('Expected one JSON object on stdin.') from None
            result = edit(folder, args.account, payload)
        else:
            path = _target(folder, args.account)
            if args.action == 'refresh':
                print(providers.refresh(path))
                return
            original, _ = _read(path)
            result = _public(path, providers._settings(original))
        print(json.dumps(result))
    except UnicodeError:
        raise SystemExit('providers.env: Expected UTF-8 text.') from None
    except ValueError as exc:
        raise SystemExit(f'providers.env: {exc}') from None
    except OSError as exc:
        raise SystemExit(f'providers.env: {exc.strerror or type(exc).__name__}.') from None


if __name__ == '__main__':
    os.umask(0o077)
    cli()
