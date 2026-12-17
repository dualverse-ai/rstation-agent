"""Antigravity CLI quota monitoring and subscription slot rotation."""
import argparse
from contextlib import suppress
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
from zoneinfo import ZoneInfo

HEADINGS = re.compile(r'\b(Gemini\s+Models|Claude\s*(?:/|and)\s*GPT|Weekly\s+Limit|Five\s+Hour\s+Limit)\b', re.I)
ISO_RESET = re.compile(r'\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})\b', re.I)
RESET_DRIFT = timedelta(minutes=2)
XDG_DIRS = {'CONFIG': '.config', 'DATA': '.local/share', 'CACHE': '.cache', 'STATE': '.local/state'}
READING_FIELDS = ('weekly_remaining_pct', 'weekly_reset_at', 'weekly_reset_estimated',
                  'five_hour_remaining_pct', 'five_hour_reset_at', 'five_hour_reset_estimated',
                  'claude_gpt_weekly_remaining_pct', 'projected_buffer_pct', 'hours_to_empty')


def _rank_key(row):
    primary = row['weekly_remaining_pct'] if row['projected_buffer_pct'] is None else row['projected_buffer_pct']
    return (primary, row['weekly_remaining_pct'])


def _swap_link(link_path, target_home):
    link_path = Path(link_path).expanduser()
    target = Path(target_home).expanduser().resolve()
    if not target.is_dir():
        raise OSError('Target subscription home does not exist')
    if link_path.exists() and not link_path.is_symlink():
        raise OSError('active_link must be a symlink path, not an existing file or directory')
    link_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = link_path.parent / f'.{link_path.name}.{os.getpid()}.{threading.get_ident()}.tmp'
    with suppress(OSError):
        tmp.unlink()
    try:
        os.symlink(str(target), tmp)
        os.replace(tmp, link_path)
    finally:
        with suppress(OSError):
            tmp.unlink()


def _resolve_link_account(link_path, homes):
    if link_path is None:
        return None
    link = Path(link_path).expanduser()
    if not link.is_symlink():
        return None
    with suppress(OSError):
        resolved = link.resolve()
        for name, home in homes.items():
            if home.resolve() == resolved:
                return name
    return None

def timestamp(value):
    return datetime.fromisoformat(value.upper().replace('Z', '+00:00'))

def parse_usage(output, now=None):
    parts = HEADINGS.split(re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]', '', output))
    readings, group = {}, None
    now = now or datetime.now(timezone.utc)
    for heading, body in zip(parts[1::2], parts[2::2]):
        kind = re.split(r'[\s/]', heading.lower(), maxsplit=1)[0]
        if kind in ('gemini', 'claude'):
            group = kind
            continue
        if group is None or (group == 'claude' and kind != 'weekly'):
            continue
        prefix = {'weekly': 'weekly', 'five': 'five_hour'}[kind] if group == 'gemini' else 'claude_gpt_weekly'
        remaining = re.search(r'\bRemaining\s*:?\s*(-?\d+(?:\.\d+)?)\s*%|'
                              r'(-?\d+(?:\.\d+)?)\s*%\s*Remaining\b', body, re.I)
        if remaining and 0 <= (pct := float(remaining[1] or remaining[2])) <= 100:
            readings[prefix + '_remaining_pct'] = pct
        if group == 'claude':
            continue
        if exact := ISO_RESET.search(body):
            with suppress(ValueError):
                reset = timestamp(exact[0]).astimezone(timezone.utc)
                readings[prefix + '_reset_at'] = reset.isoformat().replace('+00:00', 'Z')
                continue
        if countdown := re.search(r'\bRefreshes\s+in\s+((?:\d+\s*[dhm]\b\s*)+)', body, re.I):
            units = {'d': 1440, 'h': 60, 'm': 1}
            minutes = sum(int(n) * units[unit] for n, unit in re.findall(r'(\d+)\s*([dhm])', countdown[1].lower()))
            reset = now.astimezone(timezone.utc) + timedelta(minutes=minutes)
            readings[prefix + '_reset_at'] = reset.isoformat(timespec='seconds').replace('+00:00', 'Z')
            readings[prefix + '_reset_estimated'] = True
    return readings

def probe(account, home, agy_bin):
    env = {'PATH': os.environ.get('PATH', os.defpath)}
    remote = account.get('remote')
    home = Path(remote['home']) if remote is not None else home
    probe_env = {'HOME': str(home), 'AGY_CLI_FORCE_FILE_TOKEN_STORAGE': '1',
                 **{f'XDG_{key}_HOME': str(home / directory) for key, directory in XDG_DIRS.items()}}
    if remote is None:
        executable = agy_bin or shutil.which('agy') or Path.home() / '.local/bin/agy'
        command = [os.path.expanduser(executable), 'usage']
        env.update(probe_env)
    else:
        command = [remote.get('agy_bin') or 'agy']
        if (settings := remote.get('settings_json')) is not None:
            command.extend(['--settings', settings])
        command.append('usage')
        if (cache_dir := remote.get('cache_dir')) is not None:
            probe_env['XDG_CACHE_HOME'] = cache_dir
        if proxy := remote.get('proxy'):
            probe_env.update(HTTP_PROXY=proxy, HTTPS_PROXY=proxy,
                             NO_PROXY=remote.get('no_proxy', 'localhost,127.0.0.1,::1'))
        assignments = [f'{key}={value}' for key, value in probe_env.items()]
        login = 'env -i PATH="$PATH" ' + shlex.join([*assignments, *command])
        if user := remote.get('user'):
            login = shlex.join(['su', '-s', '/bin/bash', '-c', login, '--', user])
        command = ['ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', '--', remote['host'], login]
        with suppress(KeyError):
            env['SSH_AUTH_SOCK'] = os.environ['SSH_AUTH_SOCK']
    result = subprocess.run(command, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, encoding='utf-8', errors='replace', timeout=25)
    return parse_usage(result.stdout) if result.returncode == 0 else {}

def project_weekly(row, now):
    pct, reset = row['weekly_remaining_pct'], row['weekly_reset_at']
    elapsed = 168 - max(0, (timestamp(reset) - now).total_seconds() / 3600) if reset else 0
    if pct is None or elapsed < 2:
        return None, None
    used = 100 - pct
    buffer = round(100 - used * (168 / elapsed), 1)
    return buffer, round(pct * elapsed / used, 1) if buffer < 0 else None

def quota_text(row, zone=None):
    pct, reset, buffer = (row[key] for key in ('weekly_remaining_pct', 'weekly_reset_at', 'projected_buffer_pct'))
    amount = str(pct).removesuffix('.0') + '%' if pct is not None else 'unknown %'
    fmt = '%Y-%m-%d %H:%M:%S %z' if zone else '%Y-%m-%d %H:%M:%S %Z'
    reset = timestamp(reset).astimezone(zone).strftime(fmt) if reset else 'unknown'
    approximation = 'approx. ' if row['weekly_reset_estimated'] else ''
    projection = f'{buffer:+g}% projected buffer' if buffer is not None else 'projection unavailable'
    return f'{amount} (reset {approximation}{reset}, {projection})'


class OAuthQuotaMonitor:
    def __init__(self, config, data_dir):
        options = config.get('oauth_quotas', {})
        options = options if isinstance(options, dict) else {}
        self.stop = threading.Event()
        self.path = Path(data_dir) / 'oauth_quotas.json'
        self.rows = {}
        with suppress(OSError, ValueError):
            state = json.loads(self.path.read_text())
            accounts = state.get('accounts') if isinstance(state, dict) else None
            if isinstance(accounts, list):
                for row in accounts:
                    name = row.get('name') if isinstance(row, dict) else None
                    if isinstance(name, str) and name:
                        self.rows[name] = row
        self.vault = Path(options.get('vault_dir') or Path.home() / '.local/share/agent-desk/google-oauth-accounts').expanduser()
        self.configured = options.get('accounts', {})
        self.agy_bin = options.get('agy_bin')
        self.interval = options.get('interval_seconds', 600)
        self.threshold = options.get('alert_threshold_pct', options.get('rotate_threshold_pct', 3))
        self.alert_note = options.get('alert_note') or ''
        self.alert_zone = ZoneInfo(zone) if (zone := options.get('timezone')) else None
        argv = options.get('alert_cmd')
        self.alert_cmd = argv if isinstance(argv, list) and argv and argv[0] and all(isinstance(arg, str) for arg in argv) else None
        link = options.get('active_link')
        self.active_link = Path(link).expanduser() if isinstance(link, str) and link.strip() else None
        rargv = options.get('rotate_cmd')
        self.rotate_cmd = rargv if isinstance(rargv, list) and rargv and rargv[0] and all(isinstance(arg, str) for arg in rargv) else None
        self.auto_rotate = options.get('auto_rotate', self.active_link is not None or self.rotate_cmd is not None)

    def accounts(self):
        slots = set(self.configured)
        with suppress(OSError):
            slots |= {path.name for path in self.vault.iterdir() if path.is_dir() and not path.is_symlink()}
        for name in sorted(slots):
            account = self.configured.get(name, {})
            home = Path(account.get('home', self.vault / name)).expanduser()
            if account.get('remote') is not None or any(
                marker.is_file() for marker in (home / '.gemini/antigravity-cli').glob('antigravity-oauth-token*')
            ):
                yield name, account, home

    def snapshot(self):
        return [row.copy() for row in self.rows.values()]

    def poll(self, *, no_alert=False, no_rotate=False):
        if self.stop.is_set():
            return
        with suppress(OSError):
            self.path.parent.mkdir(parents=True, exist_ok=True)
            directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._poll(no_alert, no_rotate)
            finally:
                os.close(directory)

    def _poll(self, no_alert, no_rotate=False):
        try:
            state = json.loads(self.path.read_text())
            saved = {row['name']: row for row in state['accounts']}
            alerted = state.get('alerted') or {}
            rotated = state.get('rotated') or {}
        except (OSError, ValueError, TypeError, KeyError):
            saved, alerted, rotated = self.rows, {}, {}
        rows, homes, remotes = {}, {}, {}
        for name, account, home in self.accounts():
            if self.stop.is_set():
                return
            try:
                reading = probe(account, home, self.agy_bin)
            except (OSError, ValueError, OverflowError, TypeError, KeyError, subprocess.SubprocessError):
                reading = {}
            prior = saved.get(name, {})
            success = 'weekly_remaining_pct' in reading
            values = reading if success else prior
            row = {key: values.get(key) for key in READING_FIELDS}
            now = datetime.now(timezone.utc)
            if success:
                for window in ('weekly', 'five_hour'):
                    reset, estimated = window + '_reset_at', window + '_reset_estimated'
                    if row[estimated] and prior.get(reset) and abs(timestamp(row[reset]) - timestamp(prior[reset])) <= RESET_DRIFT:
                        row[reset], row[estimated] = prior[reset], prior.get(estimated)
                row['projected_buffer_pct'], row['hours_to_empty'] = project_weekly(row, now)
            row.update(name=name, label=account.get('label', name), assigned=account.get('assigned', ''),
                       alert_threshold_pct=self.threshold,
                       auto_rotate=account.get('auto_rotate', True),
                       standby=account.get('standby', False), error=None if success else 'Quota check failed',
                       checked_at=now.isoformat(timespec='seconds'))
            rows[name] = row
            homes[name] = home
            remotes[name] = account.get('remote') is not None
        self.rows = rows
        rotated = {name: rotated[name] for name in rows if name in rotated}
        self._rotate(homes, remotes, rotated, no_rotate)
        alerted = {name: alerted[name] for name in rows if self.alert_cmd and name in alerted}
        if self.alert_cmd:
            self._alert(alerted, no_alert)
        handle = tempfile.NamedTemporaryFile(mode='w', dir=self.path.parent, delete=False)
        try:
            with handle:
                json.dump({'accounts': list(rows.values()), 'alerted': alerted, 'rotated': rotated}, handle)
            os.replace(handle.name, self.path)
        finally:
            Path(handle.name).unlink(missing_ok=True)

    def _run_rotate_cmd(self, source, target, target_home):
        env = dict(os.environ,
                   OAUTH_FROM_ACCOUNT=source['name'],
                   OAUTH_FROM_LABEL=source['label'],
                   OAUTH_TO_ACCOUNT=target['name'],
                   OAUTH_TO_LABEL=target['label'],
                   OAUTH_TO_HOME=str(target_home),
                   OAUTH_WEEKLY_REMAINING_PCT=str(source['weekly_remaining_pct']),
                   OAUTH_PROJECTED_BUFFER_PCT='' if target['projected_buffer_pct'] is None else str(target['projected_buffer_pct']),
                   OAUTH_ASSIGNED=source.get('assigned', ''))
        result = subprocess.run([*self.rotate_cmd, source['name'], target['name'], str(target_home)],
                                env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=30)
        return result.returncode == 0

    def _rotate(self, homes, remotes, rotated, no_rotate):
        now_iso = datetime.now(timezone.utc).isoformat(timespec='seconds')
        for name, row in self.rows.items():
            entry = rotated.get(name)
            if not entry or row['error']:
                continue
            pct, reset = row['weekly_remaining_pct'], row['weekly_reset_at']
            prev_reset = entry.get('reset')
            drift = RESET_DRIFT if row['weekly_reset_estimated'] else timedelta()
            if pct >= self.threshold or (reset and prev_reset and
                                         (prev_reset == 'unknown' or timestamp(reset) - timestamp(prev_reset) > drift)):
                rotated.pop(name, None)
            else:
                target_name = entry.get('to')
                row['rotated_to'] = self.rows.get(target_name, {}).get('label', target_name)

        active_name = _resolve_link_account(self.active_link, homes)
        eligible = sorted(
            (row for row in self.rows.values()
             if not row['error'] and not row['standby'] and row['auto_rotate']
             and row['weekly_remaining_pct'] > self.threshold),
            key=_rank_key, reverse=True,
        )
        eligible_local = [row for row in eligible if not remotes.get(row['name'])]

        if self.auto_rotate and not no_rotate and not self.stop.is_set():
            if self.active_link is not None:
                if active_name is None and eligible_local:
                    best = eligible_local[0]
                    try:
                        _swap_link(self.active_link, homes[best['name']])
                        active_name = best['name']
                    except OSError:
                        best['rotation_error'] = 'Could not update active link'
                elif active_name in self.rows:
                    cur = self.rows[active_name]
                    if (not cur['error'] and not cur['standby'] and cur['auto_rotate']
                            and cur['weekly_remaining_pct'] < self.threshold):
                        candidates = [row for row in eligible_local if row['name'] != active_name]
                        if not candidates:
                            cur['rotation_error'] = f'No spare subscription above {self.threshold:g}%'
                        else:
                            best = candidates[0]
                            prev_home = homes[active_name]
                            try:
                                _swap_link(self.active_link, homes[best['name']])
                                if self.rotate_cmd and not self._run_rotate_cmd(cur, best, homes[best['name']]):
                                    with suppress(OSError):
                                        _swap_link(self.active_link, prev_home)
                                    cur['rotation_error'] = 'Rotation command failed'
                                else:
                                    active_name = best['name']
                                    rotated[cur['name']] = {'to': best['name'], 'reset': cur['weekly_reset_at'] or 'unknown', 'at': now_iso}
                                    cur['rotated_to'] = best['label']
                                    cur.pop('rotation_error', None)
                            except (OSError, ValueError, subprocess.SubprocessError):
                                with suppress(OSError):
                                    _swap_link(self.active_link, prev_home)
                                cur['rotation_error'] = 'Rotation failed'
            elif self.rotate_cmd is not None:
                for row in list(self.rows.values()):
                    name = row['name']
                    if (row['error'] or row['standby'] or not row['auto_rotate']
                            or row['weekly_remaining_pct'] >= self.threshold or name in rotated):
                        continue
                    candidates = [peer for peer in eligible if peer['name'] != name]
                    if not candidates:
                        row['rotation_error'] = f'No spare subscription above {self.threshold:g}%'
                        continue
                    best = candidates[0]
                    try:
                        if self._run_rotate_cmd(row, best, homes[best['name']]):
                            rotated[name] = {'to': best['name'], 'reset': row['weekly_reset_at'] or 'unknown', 'at': now_iso}
                            row['rotated_to'] = best['label']
                        else:
                            row['rotation_error'] = 'Rotation command failed'
                    except (OSError, ValueError, subprocess.SubprocessError):
                        row['rotation_error'] = 'Rotation command failed'

        if active_name in self.rows:
            self.rows[active_name]['active'] = True

    def _alert(self, alerted, no_alert):
        fresh, unavailable = [], []
        for row in self.rows.values():
            if row['error']:
                detail = row['error'] if row['weekly_remaining_pct'] is None else f'stale: {quota_text(row, self.alert_zone)}'
                unavailable.append(f"{row['label']} ({detail})")
            else:
                fresh.append(row)
        fresh.sort(key=_rank_key, reverse=True)
        for row in fresh:
            name, pct, reset = row['name'], row['weekly_remaining_pct'], row['weekly_reset_at']
            previous = alerted.get(name)
            drift = RESET_DRIFT if row['weekly_reset_estimated'] else timedelta()
            if pct >= self.threshold or (reset and previous and
                                        (previous == 'unknown' or timestamp(reset) - timestamp(previous) > drift)):
                alerted.pop(name, None)
            if (no_alert or self.stop.is_set() or row['standby'] or not row['auto_rotate']
                    or pct >= self.threshold or name in alerted
                    or (row.get('rotated_to') and not row.get('rotation_error'))):
                continue
            peers = ', '.join(
                f"{peer['label']}{f' [{assigned}]' if (assigned := peer['assigned']) else ''}: "
                f"{quota_text(peer, self.alert_zone)}" for peer in fresh if peer is not row
            )
            reason = f" Rotation error: {row['rotation_error']}." if row.get('rotation_error') else ''
            message = (f"Low weekly quota for {row['label']}: {quota_text(row, self.alert_zone)}.{reason} "
                       f"Assigned: {row['assigned'] or 'unassigned'}. Candidates: {peers or 'none'}. "
                       f"Unavailable: {', '.join(unavailable) or 'none'}.")
            if self.alert_note:
                message += ' ' + self.alert_note
            with suppress(OSError, ValueError, subprocess.SubprocessError):
                result = subprocess.run([*self.alert_cmd, message], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, timeout=25)
                if result.returncode == 0:
                    alerted[name] = reset or 'unknown'

    def run(self):
        while not self.stop.is_set():
            self.poll()
            self.stop.wait(self.interval)

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path)
    parser.add_argument('--data', type=Path, required=True)
    parser.add_argument('--once', action='store_true', required=True)
    parser.add_argument('--no-alert', action='store_true')
    parser.add_argument('--no-rotate', action='store_true')
    args = parser.parse_args()
    try:
        config = json.loads(args.config.read_text()) if args.config else {}
    except (OSError, ValueError):
        parser.error('Could not read quota configuration.')
    monitor = OAuthQuotaMonitor(config, args.data)
    monitor.poll(no_alert=args.no_alert, no_rotate=args.no_rotate or args.no_alert)
    print(json.dumps(monitor.snapshot()))

if __name__ == '__main__':
    main()
