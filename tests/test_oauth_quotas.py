import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fleet_dashboard import handler
from oauth_quotas import OAuthQuotaMonitor, main, parse_usage, timestamp

RESET = '2026-12-20T11:22:33Z'
NEXT_RESET = '2026-12-20T11:23:33Z'
NOW = datetime(2026, 12, 17, 10, tzinfo=timezone.utc)


def usage(pct, reset=RESET):
    return (
        '\x1b[32mGemini Models\x1b[0m\n'
        '  Five Hour Limit  Remaining: 0%  Resets at: 2026-12-18T01:00:00Z\n'
        f'  Weekly Limit\n    Remaining: {pct}%\n    Resets at: {reset}\n'
        'Claude / GPT\n  Weekly Limit: Remaining: 51%\n'
    )


class OAuthQuotaTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / 'home'
        self.addCleanup(patch.stopall)
        patch('oauth_quotas.Path.home', return_value=self.home).start()
        self.which = patch('oauth_quotas.shutil.which', return_value=None).start()
        self.vault = self.home / '.local/share/agent-desk/google-oauth-accounts'
        self.config = {'oauth_quotas': {'vault_dir': str(self.vault), 'alert_cmd': ['dummy-alert'], 'accounts': {}}}
        self.options = self.config['oauth_quotas']
        self.accounts = self.options['accounts']
        self.data = self.root / 'data'
        self.run_command = patch('oauth_quotas.subprocess.run').start()
        self.run_command.return_value = self.result(usage(97))
        self.clock = patch('oauth_quotas.datetime', wraps=datetime).start()
        self.clock.now.return_value = NOW

    def token_slot(self, name):
        path = self.vault / name / '.gemini' / 'antigravity-cli'
        path.mkdir(parents=True)
        marker = path / 'antigravity-oauth-token-dummy'
        marker.touch()
        return marker

    def result(self, output='', code=0):
        return subprocess.CompletedProcess([], code, output, 'dummy raw stderr')

    def monitor(self):
        return OAuthQuotaMonitor(self.config, self.data)

    def alerts(self):
        return [call.args[0][-1] for call in self.run_command.call_args_list if call.args[0][0] == 'dummy-alert']

    def local_time(self, value):
        return timestamp(value).astimezone().strftime('%Y-%m-%d %H:%M:%S %Z')

    def test_no_config_discovers_signed_in_slots_with_alerts_off(self):
        self.token_slot('signed-in')
        (self.vault / 'empty').mkdir()
        self.run_command.return_value = self.result(usage(0))
        monitor = OAuthQuotaMonitor({}, self.data)
        monitor.poll()
        self.which.assert_called_once_with('agy')
        self.assertEqual(self.run_command.call_args.args[0], [str(self.home / '.local/bin/agy'), 'usage'])
        self.assertEqual([(row['name'], row['weekly_remaining_pct']) for row in monitor.snapshot()], [('signed-in', 0)])
        self.assertIsNone(monitor.alert_cmd)
        self.assertEqual(json.loads(monitor.path.read_text())['alerted'], {})
        self.assertEqual(self.run_command.call_count, 1)

    def test_parse_grouped_inline_ansi_and_percentages(self):
        for pct in (97, 4.125, 0):
            with self.subTest(pct=pct):
                self.assertEqual(parse_usage(usage(pct)), {
                    'weekly_remaining_pct': pct, 'weekly_reset_at': RESET,
                    'five_hour_remaining_pct': 0, 'five_hour_reset_at': '2026-12-18T01:00:00Z',
                    'claude_gpt_weekly_remaining_pct': 51,
                })
        self.assertEqual(parse_usage('Claude/GPT Weekly Limit Remaining: 94%'),
                         {'claude_gpt_weekly_remaining_pct': 94})
        self.assertEqual(parse_usage('Gemini Models Weekly Limit Remaining: 1%'),
                         {'weekly_remaining_pct': 1})

    def test_parse_retained_countdown_layout_and_keep_cycle_across_polls(self):
        output = (
            'GEMINI MODELS\n'
            '  Weekly Limit Remaining      60.64%    Refreshes in 5d 6h 40m\n'
            '  Five Hour Limit Remaining   92.45%    Refreshes in 3h 40m\n'
            'CLAUDE AND GPT MODELS\n'
            '  Weekly Limit Remaining     100.00%    Quota available\n'
            '  Five Hour Limit Remaining  100.00%    Quota available\n'
        )
        self.run_command.return_value = self.result(output)
        self.token_slot('countdown')
        monitor = self.monitor()
        monitor.poll()
        row = monitor.snapshot()[0]
        self.assertEqual(row['weekly_remaining_pct'], 60.64)
        self.assertEqual(row['five_hour_remaining_pct'], 92.45)
        self.assertEqual(row['claude_gpt_weekly_remaining_pct'], 100)
        self.assertEqual(row['weekly_reset_at'], '2026-12-22T16:40:00Z')
        self.assertEqual(row['five_hour_reset_at'], '2026-12-17T13:40:00Z')
        self.assertTrue(row['weekly_reset_estimated'])
        self.run_command.return_value = self.result(output.replace('60.64%', '4.5%'))
        monitor.poll()
        self.clock.now.return_value = NOW + timedelta(minutes=10, seconds=15)
        next_output = output.replace('60.64%', '4.5%').replace('6h 40m', '6h 30m').replace('3h 40m', '3h 30m')
        self.run_command.return_value = self.result(next_output)
        monitor = self.monitor()
        monitor.poll()
        self.assertEqual(monitor.snapshot()[0]['weekly_reset_at'], row['weekly_reset_at'])
        self.assertEqual(len(self.alerts()), 1)
        self.assertIn('approx. ' + self.local_time(row['weekly_reset_at']), self.alerts()[0])

    def test_parse_iso_resets_with_optional_labels_in_each_window(self):
        reset = '2026-12-24T11:22:33Z'
        for detail in (f' 4.50% (Resets {reset})', f': 4.5% ... Refreshes in 2d ({reset})',
                       f': 4.5% Reset time: {reset}', f': 4.5% Resets: {reset}'):
            with self.subTest(detail=detail):
                output = f'Gemini Models\nWeekly Limit Remaining{detail}\nFive Hour Limit Remaining 90%'
                self.assertEqual(parse_usage(output), {'weekly_remaining_pct': 4.5, 'weekly_reset_at': reset,
                                                       'five_hour_remaining_pct': 90})
        self.assertEqual(parse_usage('Gemini Models Weekly Limit Remaining: 0%\nReset: 2026-12-24T10:14:13Z'),
                         {'weekly_remaining_pct': 0, 'weekly_reset_at': '2026-12-24T10:14:13Z'})

    def test_discovers_slots_and_merges_remote_with_isolated_commands(self):
        self.token_slot('local-slot')
        (self.vault / 'empty').mkdir()
        self.which.return_value = str(self.root / 'bin/agy')
        remote_home = str(self.root / "remote ' home")
        cache_dir = str(self.root / 'remote cache')
        settings = json.dumps({"example": "sample value with an apostrophe: '"})
        self.accounts.update({
            'local-slot': {'label': 'Local label', 'assigned': 'Local workload'},
            'empty': {'label': 'Unused'},
            'remote-slot': {'standby': True, 'remote': {
                'host': 'example.invalid', 'user': 'example-user', 'home': remote_home,
                'agy_bin': '/dummy/agy path', 'proxy': 'http://proxy.example.invalid:8080',
                'settings_json': settings, 'cache_dir': cache_dir, 'no_proxy': 'localhost,example.invalid',
            }},
        })
        with patch.dict(os.environ, {'GEMINI_API_KEY': 'dummy-key', 'OPENAI_API_KEY': 'dummy-key'}, clear=True):
            monitor = self.monitor()
            monitor.poll()
        local, remote = self.run_command.call_args_list
        self.assertEqual(local.args[0], [self.which.return_value, 'usage'])
        self.assertEqual(local.kwargs['env']['HOME'], str(self.vault / 'local-slot'))
        self.assertEqual(local.kwargs['env']['XDG_CONFIG_HOME'], str(self.vault / 'local-slot' / '.config'))
        self.assertEqual(local.kwargs['env']['AGY_CLI_FORCE_FILE_TOKEN_STORAGE'], '1')
        self.assertNotIn('GEMINI_API_KEY', local.kwargs['env'])
        self.assertNotIn('OPENAI_API_KEY', remote.kwargs['env'])
        self.assertEqual(local.kwargs['timeout'], 25)
        self.assertEqual(remote.kwargs['timeout'], 25)
        self.assertEqual(remote.args[0][:-1], [
            'ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', '--', 'example.invalid',
        ])
        su = shlex.split(remote.args[0][-1])
        self.assertEqual(su[:4], ['su', '-s', '/bin/bash', '-c'])
        self.assertEqual(su[5:], ['--', 'example-user'])
        command = shlex.split(su[4])
        self.assertEqual(command[:3], ['env', '-i', 'PATH=$PATH'])
        self.assertIn(f'HOME={remote_home}', command)
        self.assertIn(f'XDG_DATA_HOME={remote_home}/.local/share', command)
        self.assertIn(f'XDG_CACHE_HOME={cache_dir}', command)
        self.assertNotIn(f'XDG_CACHE_HOME={remote_home}/.cache', command)
        self.assertIn('HTTP_PROXY=http://proxy.example.invalid:8080', command)
        self.assertIn('HTTPS_PROXY=http://proxy.example.invalid:8080', command)
        self.assertIn('NO_PROXY=localhost,example.invalid', command)
        self.assertNotIn('NO_PROXY=localhost,127.0.0.1,::1', command)
        self.assertEqual(command[-4:], ['/dummy/agy path', '--settings', settings, 'usage'])
        rows = monitor.snapshot()
        self.assertEqual([(row['name'], row['label']) for row in rows],
                         [('local-slot', 'Local label'), ('remote-slot', 'remote-slot')])
        self.assertTrue(rows[1]['standby'])
        self.assertNotIn('example.invalid', json.dumps(rows))

        self.accounts['remote-slot']['remote'] = {'host': 'example.invalid', 'home': remote_home,
                                                 'proxy': 'http://proxy.example.invalid:8080'}
        monitor.poll()
        command = shlex.split(self.run_command.call_args.args[0][-1])
        self.assertIn(f'XDG_CACHE_HOME={remote_home}/.cache', command)
        self.assertIn('NO_PROXY=localhost,127.0.0.1,::1', command)
        self.assertEqual(command[-2:], ['agy', 'usage'])

    def test_discovers_configured_local_home_override(self):
        self.token_slot('other-home')
        self.accounts['overridden'] = {'home': str(self.vault / 'other-home')}
        self.options['vault_dir'] = str(self.root / 'unused-vault')
        self.options['agy_bin'] = str(self.root / 'custom agy')
        monitor = self.monitor()
        monitor.poll()
        self.which.assert_not_called()
        self.assertEqual(self.run_command.call_args.args[0], [self.options['agy_bin'], 'usage'])
        self.assertEqual(self.run_command.call_args.kwargs['env']['HOME'], str(self.vault / 'other-home'))
        self.assertEqual([row['name'] for row in monitor.snapshot()], ['overridden'])

    def test_transient_failure_preserves_last_reading_and_does_not_alert(self):
        marker = self.token_slot('low')
        self.run_command.return_value = self.result(usage(0))
        monitor = self.monitor()
        monitor.poll(no_alert=True)
        before = monitor.snapshot()[0]
        for failure in (self.result('dummy raw stdout', 1), self.result('unknown output'),
                        subprocess.TimeoutExpired(['dummy command'], 25, 'dummy raw stdout')):
            with self.subTest(failure=type(failure).__name__):
                self.run_command.side_effect = [failure]
                monitor.poll()
                row = monitor.snapshot()[0]
                self.assertEqual(row['weekly_remaining_pct'], 0)
                self.assertEqual(row['weekly_reset_at'], before['weekly_reset_at'])
                self.assertEqual(row['projected_buffer_pct'], before['projected_buffer_pct'])
                self.assertTrue(row['checked_at'])
                self.assertEqual(row['error'], 'Quota check failed')
                self.assertNotIn('dummy raw', monitor.path.read_text())
        marker.unlink()
        self.run_command.reset_mock()
        monitor = self.monitor()
        monitor.poll()
        self.run_command.assert_not_called()
        self.assertEqual(monitor.snapshot(), [])
        self.assertEqual(json.loads(monitor.path.read_text())['accounts'], [])
        self.assertEqual(self.alerts(), [])

    def test_weekly_projection(self):
        self.token_slot('forecast')
        monitor = self.monitor()
        for pct, remaining_hours, expected in ((76, 84, (52.0, None)), (20, 96, (-86.7, 18.0)),
                                                (0, 84, (-100.0, 0.0)), (80, 166, (-1580.0, 8.0)),
                                                (80, 167, (None, None))):
            with self.subTest(pct=pct, remaining_hours=remaining_hours):
                reset = (NOW + timedelta(hours=remaining_hours)).isoformat()
                self.run_command.return_value = self.result(usage(pct, reset))
                monitor.poll(no_alert=True)
                row = monitor.snapshot()[0]
                self.assertEqual((row['projected_buffer_pct'], row['hours_to_empty']), expected)

    def test_alert_candidates_rank_by_projection_then_include_unavailable_separately(self):
        for name in ('active', 'high-current', 'high-buffer', 'early', 'stale', 'zero-buffer'):
            self.token_slot(name)
        self.accounts['high-buffer'] = {'assigned': 'Example workload'}
        self.options['alert_note'] = 'Example notification note.'
        self.options['timezone'] = 'Atlantic/Azores'
        monitor = self.monitor()
        monitor.poll(no_alert=True)
        self.token_slot('unavailable')
        probes = [(0, 84), (20.4, 167), (60.64, 68), (90, 150)]
        self.run_command.side_effect = [*(self.result(usage(pct, (NOW + timedelta(hours=h)).isoformat()))
                                          for pct, h in probes), self.result('private stdout', 1),
                                        self.result(code=1), self.result(usage(50, (NOW + timedelta(hours=84)).isoformat())),
                                        self.result()]
        monitor.poll()
        message, = self.alerts()
        self.assertIn('active: 0% (reset 2026-12-20 21:00:00 -0100', message)
        candidates = message.split('Candidates: ')[1].split('. Unavailable: ')[0]
        self.assertLess(candidates.index('high-buffer [Example workload]: 60.64%'), candidates.index('early: 20.4%'))
        self.assertLess(candidates.index('early: 20.4%'), candidates.index('high-current: 90%'))
        self.assertLess(candidates.index('high-current: 90%'), candidates.index('zero-buffer: 50%'))
        self.assertIn('+0% projected buffer', candidates)
        self.assertIn('+33.9% projected buffer', candidates)
        self.assertIn('stale (stale: 97% (reset 2026-12-20 10:22:33 -0100, +94.7% projected buffer))', message)
        self.assertEqual(monitor.snapshot()[0]['weekly_reset_at'], '2026-12-20T22:00:00Z')
        self.assertIn('unavailable (Quota check failed)', message)
        self.assertNotIn('stale', candidates)
        self.assertNotIn('private stdout', message)
        self.assertTrue(message.endswith(self.options['alert_note']))
        self.assertEqual(self.run_command.call_args.args[0], [*self.options['alert_cmd'], message])
        self.assertFalse(self.run_command.call_args.kwargs.get('shell', False))

    def test_alert_failure_retry_dedup_restart_and_rearm(self):
        self.token_slot('active')
        self.accounts['active'] = {'label': 'Active example', 'assigned': 'Example workload'}
        self.token_slot('standby')
        self.accounts['standby'] = {'label': 'Standby example', 'standby': True}
        self.token_slot('target')
        self.accounts['target'] = {'label': 'Target example'}
        monitor = self.monitor()

        def poll(low, reset=RESET, alert_code=0, no_alert=False):
            probes = [self.result(usage(pct, cycle)) for pct, cycle in [(low, reset), (0, RESET), (82, RESET)]]
            self.run_command.side_effect = [*probes, self.result(code=alert_code)]
            monitor.poll(no_alert=no_alert)

        poll(4.25, alert_code=1)
        self.assertEqual(json.loads(monitor.path.read_text())['alerted'], {})
        poll(4.25)
        self.assertEqual(len(self.alerts()), 2)
        message = self.alerts()[1]
        for detail in ('Active example: 4.25%', self.local_time(RESET), 'Example workload',
                       'Standby example: 0%', 'Target example: 82%'):
            self.assertIn(detail, message)
        self.assertEqual(message.count(self.local_time(RESET)), 3)

        monitor = self.monitor()
        poll(3)
        self.assertEqual(len(self.alerts()), 2)
        poll(2, NEXT_RESET, no_alert=True)
        self.assertEqual(json.loads(monitor.path.read_text())['alerted'], {})
        poll(2, NEXT_RESET)
        self.assertEqual(len(self.alerts()), 3)
        self.assertEqual(json.loads(monitor.path.read_text())['alerted'], {'active': NEXT_RESET})
        poll(5, NEXT_RESET)
        self.assertEqual(json.loads(monitor.path.read_text())['alerted'], {})
        poll(0, NEXT_RESET)
        self.assertEqual(len(self.alerts()), 4)

    def test_shared_state_deduplicates_an_unknown_cycle_across_monitors(self):
        marker = self.token_slot('shared-example')
        first, second = self.monitor(), self.monitor()

        def run(command, **kwargs):
            return self.result() if command[0] == 'dummy-alert' else self.result(
                'Gemini Models Weekly Limit Remaining: 0%')

        self.run_command.side_effect = run
        with patch('oauth_quotas.fcntl.flock', side_effect=BlockingIOError) as lock:
            first.poll()
        lock.assert_called_once()
        self.run_command.assert_not_called()
        first.poll()
        second.poll()
        self.assertEqual(len(self.alerts()), 1)
        self.assertEqual(first.snapshot()[0]['weekly_remaining_pct'], 0)
        self.assertEqual(second.snapshot()[0]['weekly_remaining_pct'], 0)
        self.assertEqual(json.loads(first.path.read_text())['alerted'], {'shared-example': 'unknown'})
        marker.unlink()
        second.poll()
        self.assertEqual(second.snapshot(), [])
        self.assertEqual(json.loads(first.path.read_text())['alerted'], {})

    def test_cli_once_no_alert(self):
        self.token_slot('cli-example')
        config_path = self.root / 'config.json'
        config_path.write_text(json.dumps(self.config))
        self.run_command.return_value = self.result(usage(0))
        for config_args in ([], ['--config', str(config_path)]):
            argv = ['oauth_quotas.py', *config_args, '--data', str(self.data), '--once', '--no-alert']
            with patch('sys.argv', argv), redirect_stdout(io.StringIO()) as output:
                main()
            self.assertEqual(json.loads(output.getvalue())[0]['weekly_remaining_pct'], 0)
        self.assertEqual(self.alerts(), [])

    def test_snapshot_route_includes_quota_rows_or_empty_list(self):
        self.token_slot('snapshot-example')
        monitor = self.monitor()
        monitor.poll()
        store = SimpleNamespace(snapshot_generation=object(), view=lambda: {'workers': []})

        def snapshot(current):
            connection = Mock()
            connection.makefile.return_value = io.BytesIO(b'GET /api/snapshot HTTP/1.1\r\nHost: localhost\r\n\r\n')
            response = io.BytesIO()
            connection.sendall.side_effect = response.write
            handler(store, oauth_monitor=current)(connection, ('127.0.0.1', 1), None)
            headers, body = response.getvalue().split(b'\r\n\r\n', 1)
            self.assertIn(b'200 OK', headers)
            return json.loads(body)

        self.assertEqual(snapshot(monitor), {'workers': [], 'oauth_accounts': monitor.snapshot()})
        restarted = self.monitor()
        self.assertEqual(snapshot(restarted), {'workers': [], 'oauth_accounts': monitor.snapshot()})
        self.assertEqual(snapshot(OAuthQuotaMonitor({}, self.root / 'missing')), {'workers': [], 'oauth_accounts': []})
        self.assertEqual(snapshot(None), {'workers': [], 'oauth_accounts': []})


if __name__ == '__main__':
    unittest.main()
