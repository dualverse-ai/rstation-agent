import json
import shlex
import subprocess

import pytest

from fleet_provider_editor import FAMILIES, FleetEditor


def target(label, **overrides):
    return {
        'label': label, 'host': f'{label}.example', 'python': '/opt/example runtime/python',
        'main': '/opt/example app/main.py', 'data_dir': "/srv/example 'data'",
        'run_as': 'test_operator', **overrides,
    }


def route(name, *, enabled=True, key='fixture_value_initial', endpoint=None):
    return {'name': name, 'enabled': enabled, 'api_key': key,
            'base_url': endpoint or f'https://{name.lower()}.example/v1'}


def inventory(*rows):
    return {family: (dict((row['name'], row) for row in rows) if family == 'gemini' else {})
            for family in FAMILIES}


class MockSSH:
    def __init__(self, files, *, standalone=False):
        self.files = files
        self.standalone = standalone
        self.offline = set()
        self.lost_reply = set()
        self.account_override = {}
        self.legacy = set()
        self.calls = []
        self.edits = []

    def __call__(self, argv, *, input, stdout, stderr, timeout, encoding):
        assert argv[:7] == ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', '--']
        assert stdout == subprocess.PIPE
        assert stderr == subprocess.DEVNULL
        assert encoding == 'utf-8'
        expected = shlex.split(argv[8])
        assert expected[:4] == ['/usr/sbin/runuser', '-u', 'test_operator', '--']
        label = argv[7].removesuffix('.example')
        if expected[4] == '/usr/bin/test':
            assert input == ''
            assert expected[5] == '-f'
            paths = {"/srv/example 'data'/providers.env": None,
                     "/srv/example 'data'/providers.test_account.env": 'test_account'}
            key = (label, paths[expected[6]])
            assert len(expected) == 7
            self.calls.append((key, 'probe'))
            return subprocess.CompletedProcess(argv, int(key not in self.files), '')
        entry = (['/opt/example app/provider_editor.py'] if self.standalone
                 else ['/opt/example app/main.py', 'providers'])
        prefix = ['--', '/opt/example runtime/python', *entry]
        assert expected[3:3 + len(prefix)] == prefix
        action, data_flag, data_dir, *account_args = expected[3 + len(prefix):]
        assert (data_flag, data_dir) == ('--data-dir', "/srv/example 'data'")
        account = None
        if account_args:
            account_flag, account = account_args
            assert account_flag == '--account'
        key = (label, account)
        self.calls.append((key, action))
        if key in self.offline:
            raise subprocess.TimeoutExpired(argv, timeout, output='untrusted_stdout', stderr='untrusted_stderr')
        groups = self.files.get(key, inventory())
        if action == 'edit':
            payload = json.loads(input)
            self.edits.append((key, payload))
            rows = groups[payload['family']]
            for name in payload.get('remove', []):
                del rows[name]
            for update in payload.get('set', []):
                update = dict(update)
                name = update.pop('name')
                final = update.pop('new_name', name)
                if name not in rows:
                    assert {'base_url', 'api_key'} <= update.keys()
                    rows[name] = route(name, **{'key': update['api_key']})
                rows[name].update(update, name=final)
                if name != final:
                    rows = {final if old == name else old: row for old, row in rows.items()}
            if 'order' in payload:
                order = payload['order']
                disabled = [name for name, row in rows.items() if not row['enabled']]
                assert set(order) == rows.keys() - set(disabled)
                rows = {name: rows[name] for name in [*order, *disabled]}
            groups[payload['family']] = rows
            if key in self.lost_reply:
                self.lost_reply.remove(key)
                raise subprocess.TimeoutExpired(argv, timeout, output=input, stderr='untrusted_stderr')
        else:
            assert action == 'list'
            assert input == ''
        families = []
        for family, rows in groups.items():
            providers = []
            for row in rows.values():
                full_key = row['api_key']
                public = {**row, 'key_preview': full_key[:min(6, len(full_key) - 1)] + '**'}
                if key in self.legacy:
                    public.pop('enabled')
                    public['key_preview'] = full_key[:6] + '**'
                providers.append(public)
            families.append({'family': family, 'providers': providers})
        response = {'account': self.account_override.get(key, account),
                    'file': '/srv/private-file-name', 'families': families}
        return subprocess.CompletedProcess(argv, 0, json.dumps(response), 'untrusted_stderr')


def providers(response, family='gemini'):
    return next(group['providers'] for group in response['families'] if group['family'] == family)


def statuses(response):
    return {row['target']: row['status'] for row in response['results']}


def test_one_save_projects_to_existing_names_and_configured_add_scope():
    shared = ('pool', None)
    private = ('pool', 'test_account')
    empty = ('empty', None)
    disabled = ('other', None)
    ssh = MockSSH({
        shared: inventory(route('alpha'), route('beta'), route('local'),
                          route('retired'), route('sleeping', enabled=False)),
        private: inventory(route('beta', key='fixture_value_private'), route('alpha'),
                           route('privateOnly', enabled=False)),
        empty: inventory(),
        disabled: inventory(route('beta')),
    })
    ssh.files[shared]['claude']['spare'] = route('spare')
    editor = FleetEditor([
        target('pool'), target('private', host='pool.example', account='test_account'),
        target('empty', families=['gemini']), target('other', families=['codex']),
    ], run=ssh)
    result = editor.edit({
        'family': 'gemini',
        'set': [{'name': 'alpha', 'new_name': 'renamed'},
                {'name': 'beta', 'base_url': 'https://new-beta.example/v2'},
                {'name': 'sleeping', 'base_url': 'https://sleeping.example/v2'},
                {'name': 'new', 'add': True, 'base_url': 'https://new.example/v1',
                 'api_key': 'fixture_value_new'}],
        'remove': ['retired'],
        'order': ['new', 'beta', 'renamed', 'sleeping'],
    })
    assert result['complete']
    edits = dict(ssh.edits)
    assert edits[shared]['order'] == ['new', 'beta', 'local', 'renamed']
    assert edits[shared]['remove'] == ['retired']
    assert edits[private]['order'] == ['beta', 'renamed']
    assert edits[empty]['order'] == ['new']
    assert edits[disabled]['order'] == ['beta']
    assert 'add' not in edits[empty]['set'][0]
    assert all('api_key' not in row for scope in (private, disabled) for row in edits[scope]['set'])
    assert ssh.files[private]['gemini']['beta']['api_key'] == 'fixture_value_private'
    assert not ssh.files[shared]['gemini']['sleeping']['enabled']
    assert not ssh.files[private]['gemini']['privateOnly']['enabled']
    assert ssh.files[shared]['claude']['spare'] == route('spare')
    assert {row['name']: row['enabled'] for row in providers(result)}['sleeping'] is False


def test_offline_target_cannot_turn_rotation_into_addition():
    present = ('present', 'test_account')
    absent = ('absent', None)
    offline = ('offline', None)
    ssh = MockSSH({present: inventory(route('rotate')), absent: inventory(route('other')),
                   offline: inventory(route('rotate'))})
    ssh.offline.add(offline)
    editor = FleetEditor([target('present', account='test_account'), target('absent'),
                          target('offline')], run=ssh)
    request = {'family': 'gemini', 'set': [
        {'name': 'rotate', 'api_key': 'fixture_value_rotation', 'base_url': 'https://new.example/v1'},
    ]}
    result = editor.edit(request)
    assert not result['complete']
    assert statuses(result) == {'present': 'ok', 'absent': 'unchanged', 'offline': 'timeout'}
    assert [key for key, _ in ssh.edits] == [present]
    ssh.offline.clear()
    assert editor.edit(request)['complete']
    assert 'rotate' not in ssh.files[absent]['gemini']
    assert ssh.files[offline]['gemini']['rotate']['api_key'] == 'fixture_value_rotation'


def test_retry_after_lost_edit_reply_preserves_committed_add_and_rename(capsys, caplog):
    first, second = ('first', None), ('second', None)
    ssh = MockSSH({first: inventory(route('old'), route('obsolete')),
                   second: inventory(route('old'), route('obsolete'))})
    ssh.lost_reply.add(first)
    ssh.offline.add(second)
    editor = FleetEditor([target('first'), target('second')], run=ssh)
    request = {'family': 'gemini',
               'set': [{'name': 'old', 'new_name': 'renamed', 'api_key': 'fixture_value_rotation'},
                       {'name': 'fresh', 'add': True, 'api_key': 'fixture_value_addition',
                        'base_url': 'https://fresh.example/v1'}],
               'remove': ['obsolete'], 'order': ['fresh', 'renamed']}
    first_result = editor.edit(request)
    assert not first_result['complete']
    assert statuses(first_result) == {'first': 'timeout', 'second': 'timeout'}
    assert [row['name'] for row in providers(first_result)] == ['fresh', 'renamed']
    ssh.offline.clear()
    result = editor.edit(request)
    assert result['complete']
    assert statuses(result) == {'first': 'ok', 'second': 'ok'}
    assert [key for key, _ in ssh.edits].count(first) == 2
    assert dict(ssh.edits)[first] == {'family': 'gemini', 'order': ['fresh', 'renamed']}
    assert not (capsys.readouterr().out + caplog.text)
    response = json.dumps([first_result, result])
    for value in ('fixture_value_rotation', 'fixture_value_addition', 'untrusted_stderr',
                  'untrusted_stdout', '/srv/private-file-name'):
        assert value not in response


def test_unexpected_account_blocks_edits_and_legacy_short_keys_are_hidden():
    shared, private = ('shared', None), ('private', 'test_account')
    ssh = MockSSH({shared: inventory(route('wrong')), private: inventory(
        route('safe', key='abcd', endpoint='https://user:credential@safe.example/v1?token=secret#other')
    )})
    ssh.account_override[shared] = 'test_account'
    ssh.legacy.add(private)
    editor = FleetEditor([target('shared'), target('private', account='test_account')], run=ssh)
    listing = editor.list()
    assert statuses(listing) == {'shared': 'invalid_response', 'private': 'ok'}
    assert not listing['complete']
    assert providers(listing) == [{'name': 'safe', 'base_url': 'https://safe.example/v1',
                                   'key_preview': '**', 'enabled': True}]
    changed = editor.edit({'family': 'gemini', 'remove': ['wrong'],
                           'set': [{'name': 'safe', 'enabled': False}]})
    assert not changed['complete']
    assert statuses(changed) == {'shared': 'invalid_response', 'private': 'unsupported'}
    assert not ssh.edits


def test_enabled_updates_and_add_conflicts_preserve_account_boundaries():
    shared, private = ('shared', None), ('private', 'test_account')
    ssh = MockSSH({shared: inventory(route('active'), route('inactive', enabled=False)),
                   private: inventory(route('active'), route('fresh', key='fixture_value_private'))})
    editor = FleetEditor([target('shared'), target('private', account='test_account',
                                                  add_families=['gemini'])], run=ssh)
    request = {'family': 'gemini', 'set': [
        {'name': 'active', 'enabled': False}, {'name': 'inactive', 'enabled': True},
        {'name': 'fresh', 'add': True, 'api_key': 'fixture_value_addition',
         'base_url': 'https://different.example/v1'},
    ], 'order': ['fresh', 'inactive']}
    result = editor.edit(request)
    assert not result['complete']
    assert statuses(result) == {'shared': 'ok', 'private': 'conflict'}
    [(key, payload)] = ssh.edits
    assert key == shared
    assert payload['order'] == ['fresh', 'inactive']
    assert payload['set'][0] == {'name': 'active', 'enabled': False}
    assert payload['set'][1] == {'name': 'inactive', 'enabled': True}
    assert ssh.files[private]['gemini']['fresh']['api_key'] == 'fixture_value_private'


@pytest.mark.parametrize('standalone', [False, True], ids=['main', 'standalone'])
def test_explicit_order_reaches_peers_with_unchanged_and_empty_orders(standalone):
    first, second = ('first', None), ('second', 'test_account')
    ssh = MockSSH({first: inventory(route('active')), second: inventory(route('sleeping', enabled=False))},
                  standalone=standalone)
    main = '/opt/example app/provider_editor.py' if standalone else '/opt/example app/main.py'
    editor = FleetEditor([target('first', main=main),
                          target('second', main=main, account='test_account')], run=ssh)
    assert editor.list()['complete']
    assert editor.edit({'family': 'gemini', 'order': ['active']})['complete']
    assert dict(ssh.edits) == {
        first: {'family': 'gemini', 'order': ['active']},
        second: {'family': 'gemini', 'order': []},
    }


@pytest.mark.parametrize('change', [{'remove': ['last']}, {'set': [{'name': 'last', 'enabled': False}]}],
                         ids=['remove', 'disable'])
def test_private_pool_accepts_explicit_add_after_last_active_provider(change):
    private = ('private', 'test_account')
    excluded = ('excluded', 'test_account')
    ssh = MockSSH({private: inventory(route('last')), excluded: inventory()})
    editor = FleetEditor([
        target('private', account='test_account', add_families=['gemini']),
        target('excluded', account='test_account', families=['codex'], add_families=['gemini']),
    ], run=ssh)
    assert editor.edit({'family': 'gemini', 'order': [], **change})['complete']
    assert editor.list()['complete']
    assert ssh.calls.count((private, 'probe')) == int('remove' in change)
    ssh.edits.clear()
    result = editor.edit({'family': 'gemini', 'set': [
        {'name': 'fresh', 'add': True, 'api_key': 'fixture_value_addition',
         'base_url': 'https://fresh.example/v1'},
    ]})
    assert result['complete']
    assert [key for key, _ in ssh.edits] == [private]
    assert ssh.files[private]['gemini']['fresh']['enabled']
    assert not ssh.files[excluded]['gemini']


@pytest.mark.parametrize('account', [None, 'test_account'], ids=['shared', 'private'])
def test_missing_configured_file_is_reported_and_skipped(account):
    key = ('pool', account)
    ssh = MockSSH({})
    editor = FleetEditor([target('pool', account=account, add_families=['gemini'])], run=ssh)
    listing = editor.list()
    assert not listing['complete']
    assert statuses(listing) == {'pool': 'missing_file'}
    result = editor.edit({'family': 'gemini', 'order': ['fresh'], 'set': [
        {'name': 'fresh', 'add': True, 'api_key': 'fixture_value_addition',
         'base_url': 'https://fresh.example/v1'},
    ]})
    assert not result['complete']
    assert statuses(result) == {'pool': 'missing_file'}
    assert ssh.calls == [(key, 'list'), (key, 'probe')] * 2
    assert not ssh.edits


def test_list_preserves_canonical_key_previews():
    shared = ('shared', None)
    ssh = MockSSH({shared: inventory(route('normal'), route('short', key='abcde', enabled=False),
                                     route('single', key='a'))})
    listing = FleetEditor([target('shared')], run=ssh).list()
    assert [row['key_preview'] for row in providers(listing)] == ['fixtur**', 'abcd**', '**']


@pytest.mark.parametrize('fields', [
    {'base_url': 'https://user:credential@relay.example/v1'},
    {'base_url': 'https://relay.example/v1?token=secret'},
    {'add': True, 'api_key': 'fixture_value_addition'},
    {'host': 'untrusted.example'},
])
def test_invalid_save_is_rejected_before_ssh(fields):
    ssh = MockSSH({})
    editor = FleetEditor([target('pool')], run=ssh)
    with pytest.raises(ValueError) as exc:
        editor.edit({'family': 'gemini', 'set': [{'name': 'provider', **fields}]})
    assert not ssh.calls
    assert all(value not in str(exc.value) for value in ('credential', 'token', 'fixture_value'))
