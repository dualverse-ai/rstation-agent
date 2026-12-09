"""API providers: one env file, read at launch. Providers are named; nothing is hashed.

providers.env sits in the agent data folder that holds the runs ($RSTATION_AGENT_DATA, by
default <launcher>/agent_data), so every launcher copy and handoff bundle serving those runs
reads the same file. Order is preference, cheapest first:

    GEMINI_PROVIDERS=ikun_uk,hapi,4router
    GEMINI_ikun_uk_API_KEY=...
    GEMINI_ikun_uk_BASE_URL=https://uk.example/v1
    GEMINI_hapi_API_KEY=...
    GEMINI_hapi_BASE_URL=https://hapi.example
    CLAUDE_PROVIDERS=...
    CODEX_PROVIDERS=...

Optional per provider: <FAMILY>_<name>_HTTP_PROXY, <FAMILY>_<name>_HTTPS_PROXY.

A roster or one worker can use a different order: put only a <FAMILY>_PROVIDERS line in
<run>/providers.env or <run>/<worker>/providers.env. Keys stay in the main file.

Where controllers run as separate accounts, an account may instead have its own
providers.<account>.env beside providers.env; that account then reads only its own file.

Use `main.py providers list` to view the configuration and `main.py providers edit`
to save changes from JSON stdin. `providers refresh` prints the launch order.
"""
from dataclasses import dataclass, field
from pathlib import Path
import re

FAMILIES = ('gemini', 'claude', 'codex')
NAME = re.compile(r'[A-Za-z0-9_]{1,40}')
RETRY_FIRST_SECONDS = 3600  # After an hour, try the cheapest provider again.
FILE = 'providers.env'
PROVIDER_FIELDS = ('API_KEY', 'BASE_URL', 'HTTP_PROXY', 'HTTPS_PROXY')


def account_file(folder):
    """<folder>/providers.<account>.env for the account running this process, if it
    exists, else <folder>/providers.env. Where controllers run as separate accounts,
    each account can keep its own file (mode 0600) holding only its own keys."""
    import os
    import pwd
    try:
        own = Path(folder) / f'providers.{pwd.getpwuid(os.geteuid()).pw_name}.env'
    except KeyError:
        own = None
    return own if own is not None and own.is_file() else Path(folder) / FILE


def path_for(run):
    """The provider file for a run, in its agent data folder (see account_file)."""
    return account_file(Path(run).parent)


@dataclass(frozen=True)
class Provider:
    # Only the name and address are shown when a provider is printed or logged;
    # the key and proxies (which can carry credentials) never are.
    name: str
    api_key: str = field(repr=False)
    base_url: str = ''
    http_proxy: str = field(default='', repr=False)
    https_proxy: str = field(default='', repr=False)

    def environment(self, family):
        """The worker's launch settings for this provider."""
        prefix = f'RSTATION_WORKER_{family.upper()}_'
        values = {prefix + 'API_KEY': self.api_key, prefix + 'BASE_URL': self.base_url}
        for field, value in (('HTTP_PROXY', self.http_proxy), ('HTTPS_PROXY', self.https_proxy)):
            if value:
                values[prefix + field] = value
        return values


def _assignment(line):
    key, separator, value = line.strip().partition('=')
    if separator and not key.startswith('#'):
        value = value.strip()
        if len(value) > 1 and value[0] == value[-1] and value[0] in '"\'':
            value = value[1:-1]
        return key.strip(), value


def _settings(text):
    """Read KEY=value lines. Quotes are stripped; # starts a comment on its own line."""
    return dict(pair for line in text.splitlines() if (pair := _assignment(line)) is not None)


def _read(path):
    try:
        return _settings(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        raise ValueError(f'No provider file at {path}. List providers in it, cheapest first.') from None


def _launch_settings(path, family, *, order_only=False):
    """Read the established env format and flag malformed empty-route intent."""
    try:
        lines = path.read_text(encoding='utf-8').splitlines()
    except FileNotFoundError:
        return {}
    values = _settings('\n'.join(lines))
    prefix = family.upper() + '_'
    order_key = prefix + 'PROVIDERS'
    # Existing enabled API configurations keep their original parsing semantics.
    # Only inspect malformed lines when they could otherwise select native auth.
    if not values.get(order_key, '').strip():
        for line in lines:
            stripped = line.strip()
            candidate = stripped.removeprefix('export ')
            if candidate.upper().startswith(prefix):
                assignment = _assignment(stripped)
                if order_only and not candidate.upper().startswith(order_key):
                    continue
                if (assignment is None or candidate != stripped or not candidate.startswith(prefix)
                        or assignment[1].strip() and not values.get(assignment[0], '').strip()):
                    raise ValueError(f'Malformed {family} setting in {FILE}.')
    return values


def _names(listed, family, where):
    names = []
    for name in (part.strip() for part in listed.split(',')):
        if not name:
            continue
        if not NAME.fullmatch(name):
            raise ValueError(f'Invalid {family} provider name in {where}: letters, digits and _ only.')
        if name in names:
            raise ValueError(f'{family} provider {name} is listed twice in {where}.')
        names.append(name)
    return names


def _prefix(family, name):
    return f'{family.upper()}_{name}_'


def _defined(values, family, name):
    prefix = _prefix(family, name)
    return any(prefix + setting in values for setting in PROVIDER_FIELDS)


def retired_names_key(family):
    return f'{family.upper()}_RETIRED_PROVIDERS'


def order_scope_key(family):
    return f'{family.upper()}_ORDER_SCOPE'


def _defined_names(values, family):
    prefix = f'{family.upper()}_'
    suffix = '_API_KEY'
    names = (key[len(prefix):-len(suffix)] for key in values
             if key.startswith(prefix) and key.endswith(suffix))
    return {name for name in names if NAME.fullmatch(name)}


def _provider(values, family, name):
    """One provider's settings from the main file. Errors name it, never a value."""
    prefix = _prefix(family, name)
    api_key = values.get(prefix + 'API_KEY', '').strip()
    base_url = values.get(prefix + 'BASE_URL', '').strip()
    for setting, value in (('API_KEY', api_key), ('BASE_URL', base_url)):
        if not value:
            raise ValueError(f'{family} provider {name} has no {prefix}{setting}.')
    if not base_url.startswith(('http://', 'https://')):
        raise ValueError(f'{family} provider {name} needs an http:// or https:// address.')
    return Provider(name, api_key, base_url,
                    values.get(prefix + 'HTTP_PROXY', '').strip(),
                    values.get(prefix + 'HTTPS_PROXY', '').strip())


def load(path, *, missing_ok=False):
    """Return enabled providers, retaining the inventory reader's semantics."""
    if missing_ok and not path.exists():
        return {}
    values = _read(path)
    result = {}
    for family in FAMILIES:
        names = _names(values.get(f'{family.upper()}_PROVIDERS', ''), family, path)
        if names:
            result[family] = [_provider(values, family, name) for name in names]
    return result


class DisabledPool(list):
    """Explicit configuration with no enabled providers (also an empty list)."""


def _pool(values, family, path):
    listed = values.get(f'{family.upper()}_PROVIDERS', '').strip()
    names = _names(listed, family, path)
    if names:
        return [_provider(values, family, name) for name in names]
    prefix = family.upper() + '_'
    if any(value.strip() for key, value in values.items() if key.startswith(prefix)):
        if values.get(retired_names_key(family), '').strip() or values.get(order_scope_key(family)) == 'global':
            return DisabledPool()
        raise ValueError(f'{family} has explicit settings but no enabled providers in {FILE}.')
    return []


def for_worker(run, worker, family):
    """A worker's providers, in order.

    Keys and addresses come only from <data folder>/providers.env. The order is its
    <FAMILY>_PROVIDERS line unless a nearer file overrides it: <run>/<worker>/providers.env
    for one worker, else <run>/providers.env for the whole roster. Those files hold only
    <FAMILY>_PROVIDERS lines naming providers defined in the main file; a provider used
    only by a legacy override still has its settings in the main file. Saving an
    explicit order makes the main order authoritative for this file and family.
    """
    main = path_for(run)
    values = _launch_settings(main, family)
    order_key = f'{family.upper()}_PROVIDERS'
    if values.get(order_scope_key(family)) != 'global':
        blocked = set(_names(values.get(retired_names_key(family), ''), family, main))
        for override in (Path(run) / worker / FILE, Path(run) / FILE):
            listed = _launch_settings(override, family, order_only=True).get(order_key, '').strip()
            names = _names(listed, family, override)
            if listed and not names:
                raise ValueError(f'Invalid {family} override order in {FILE}.')
            enabled = [name for name in names if name not in blocked]
            if enabled:
                return [_provider(values, family, name) for name in enabled]
    return _pool(values, family, main)


def auth_mode(pool, saved=None, *, previously_launched=False):
    """Keep a saved conversation on its original authentication path."""
    if isinstance(pool, DisabledPool):
        raise ValueError(f'No enabled providers in {FILE}; the family is explicitly disabled.')
    mode = 'api' if pool else 'native'
    expected = saved if saved is not None else 'api' if previously_launched else None
    if expected is not None and mode != expected:
        raise ValueError(f'Saved {expected} authentication requires its original setup. Check {FILE}.')
    return mode


def check_legacy_environment(family, pool, environment):
    prefix = f'RSTATION_WORKER_{family.upper()}_'
    if not pool and any(environment.get(prefix + backup + field, '').strip()
                        for backup in ('', 'BACKUP_') for field in PROVIDER_FIELDS):
        raise ValueError(f'{family} has legacy API environment settings. Configure its routes in {FILE}.')


def worker_auth_mode(run, worker, state, pool, environment):
    check_legacy_environment(worker['kind'], pool, environment)
    # Legacy run files were created by a launcher that required explicit API routes.
    legacy_run = 'model_explicit' not in worker and (Path(run)/'run.json').is_file()
    return auth_mode(pool, state.get('auth_mode') or worker.get('auth_mode'),
                     previously_launched=bool(legacy_run or state.get('launches') or state.get('token')))


def ordered(providers, state, now):
    """The providers to try, best first, for one launch.

    Normally the file's order, cheapest first. After a failure the worker continues from
    the provider it moved to, and an hour later it goes back to the cheapest one. A name
    that has left the file is forgotten.
    """
    names = [provider.name for provider in providers]
    if state.get('route_order') != names:
        state['route_order'] = names
        state.pop('route_current', None)
        state.pop('route_failed_at', None)
    current = state.get('route_current')
    failed_at = state.get('route_failed_at')
    if current not in names:
        current, failed_at = None, None
        state.pop('route_current', None)
        state.pop('route_failed_at', None)
    if current is None or not isinstance(failed_at, (int, float)) or now - failed_at >= RETRY_FIRST_SECONDS:
        return list(providers)
    index = names.index(current)
    return providers[index:] + providers[:index]


def failed(providers, state, name, now):
    """Record that `name` failed: move to the next provider and start the hour."""
    names = [provider.name for provider in providers]
    if name not in names:
        return
    state['route_order'] = names
    state['route_current'] = names[(names.index(name) + 1) % len(names)]
    state['route_failed_at'] = now


def succeeded(state, name, now=None):
    """Record the provider that worked, and stay on it.

    The hour since the failure keeps running: a provider that works is not a reason to
    go straight back to a cheaper one that has just failed. When the hour is up,
    `ordered` tries the cheapest again by itself.
    """
    state['route_current'] = name


def describe(providers):
    """Names and order, for `providers refresh`. Never includes a key."""
    lines = []
    for family in FAMILIES:
        listed = providers.get(family)
        if listed:
            lines.append(f'{family}: ' + ', '.join(
                f'{index}. {provider.name}' for index, provider in enumerate(listed, 1)))
    return '\n'.join(lines) or 'No providers configured.'


def refresh(path):
    """Re-read the file and report. Workers use the new list at their next launch."""
    providers = load(path, missing_ok=True)
    return describe(providers) + '\nWorkers use this list at their next launch; nothing was restarted.'
