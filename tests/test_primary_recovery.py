"""Preferred-provider recovery without changing researcher conversations."""
import json
from pathlib import Path
import sys
import threading
import time
from textwrap import dedent

import pytest

from provider_editor import edit
from test_provider_relay import api
from test_workers import cfg, env, drain
from recovery import ResearchManager
from station.workers.job_manager import CliJobLaunchDecision


# The scheduler fixtures stub the relay. This workflow exercises the real listener.
relay_environment = ResearchManager._relay_environment


def manager(tmp_path, kind='claude'):
    config=cfg(tmp_path,kind);environment=env(tmp_path,kind)
    role=kind.upper()
    environment.update({f'RSTATION_WORKER_{role}_BACKUP_API_KEY':'backup',
                        f'RSTATION_WORKER_{role}_BACKUP_BASE_URL':'http://127.0.0.1:2'})
    m=ResearchManager(tmp_path,config,environment)
    name=kind+'_1'
    m.states[name].update(token='saved-research-conversation',spawn=1,launches=2,last_success=time.time())
    return m,name


def build(m,name,count=1):
    d=CliJobLaunchDecision('resume',1,count,'saved-research-conversation',count)
    return m._build_cli_job_launch_spec(name,'launch_test',d,m.states[name])


@pytest.mark.parametrize('kind', ['claude', 'codex'])
def test_recovered_primary_keeps_conversation_and_workspace(tmp_path, monkeypatch, kind):
    run = tmp_path / 'roster'
    run.mkdir()
    monkeypatch.setattr(ResearchManager, '_relay_environment', relay_environment)
    monkeypatch.setenv('NO_PROXY', '127.0.0.1')
    monkeypatch.setenv('no_proxy', '127.0.0.1')
    rejected, backup, edited = [], [], []
    release_backup = threading.Event()
    with (
        api(rejected, 429, payload=b'invalid fixture-primary') as failed_url,
        api(backup, payload=b'backup result', release=release_backup) as backup_url,
        api(edited, payload=b'edited result') as edited_url,
    ):
        (tmp_path / 'providers.env').write_text(
            f'{kind.upper()}_PROVIDERS=primary,backup,alternate\n' + ''.join(
                f'{kind.upper()}_{name}_API_KEY=fixture-{name}\n'
                f'{kind.upper()}_{name}_BASE_URL={url}/{name}\n'
                for name, url in [('primary', failed_url), ('backup', backup_url), ('alternate', failed_url)]
            )
        )
        m, name = manager(run, kind)
        session_id = m.states[name]['token']
        work = run / name
        (work / 'notes').write_text('saved experiment')
        binary = Path(m.bin_paths[kind][0])
        binary.write_text(f'#!{sys.executable}\nclaude = {kind == "claude"}\n' + dedent('''
            import json
            import os
            from pathlib import Path
            import sys
            from urllib.error import HTTPError
            from urllib.request import Request, urlopen

            def send():
                request = Request(os.environ[prefix + 'BASE_URL'] + '/fixture', b'{}',
                                  {'Authorization': 'Bearer ' + os.environ[prefix + 'API_KEY']})
                with urlopen(request, timeout=8) as response:
                    return response.read().decode()

            sid = 'saved-research-conversation'
            assert sid in sys.argv and Path('notes').read_text() == 'saved experiment'
            prefix = 'ANTHROPIC_' if claude else 'CODEX_'
            print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': sid} if claude
                             else {'type': 'thread.started', 'thread_id': sid}), flush=True)
            try:
                send()
            except HTTPError as error:
                assert error.code == 429
                assert error.read() == b'invalid [redacted]'
            else:
                raise AssertionError('expected a retryable provider error')
            Path('results').write_text(send() + '\\n' + send())
            print(json.dumps({'type': 'result', 'session_id': sid, 'is_error': False,
                              'result': 'completed'} if claude else {'type': 'turn.completed'}), flush=True)
        '''))
        try:
            assert m.launch_cli_job(name)
            session = m.active_sessions[name]
            deadline = time.monotonic() + 5
            while not backup and session.process.poll() is None and time.monotonic() < deadline:
                m.poll_cli_jobs()
                time.sleep(.02)
            assert backup and session.process.poll() is None

            edit(tmp_path, None, {'family': kind, 'order': ['alternate', 'primary', 'backup'],
                                 'set': [{'name': 'alternate', 'api_key': 'fixture-edited',
                                          'base_url': edited_url + '/updated'}]})
            m.poll_cli_jobs()
            assert m.active_sessions[name] is session and session.process.poll() is None
            assert m.states[name]['token'] == session_id
            release_backup.set()
            drain(m)

            assert session.process.returncode == 0
            assert m.states[name]['token'] == session_id and m.states[name]['status'] == 'continuing'
            assert m.states[name]['launch_route_id'] == 'alternate'
            assert (work / 'notes').read_text() == 'saved experiment'
            assert (work / 'results').read_text().splitlines() == ['backup result', 'edited result']
            assert [(path, headers['Authorization']) for path, headers in rejected + backup + edited] == [
                ('/primary/fixture', 'Bearer fixture-primary'),
                ('/backup/fixture', 'Bearer fixture-backup'),
                ('/updated/fixture', 'Bearer fixture-edited'),
            ]
        finally:
            release_backup.set()
            m.close()


@pytest.mark.parametrize('backend,start,end',[
    ('claude',{'type':'assistant','message':{'content':[{'type':'tool_use','id':'a'}]}},
     {'type':'user','message':{'content':[{'type':'tool_result','tool_use_id':'a'}]}}),
    ('codex',{'type':'item.started','item':{'id':'a','type':'command_execution'}},
     {'type':'item.completed','item':{'id':'a','type':'command_execution'}}),
    ('gemini',{'step_update':{'step_index':4,'step_type':'tool','state':'ACTIVE'}},
     {'step_update':{'step_index':4,'step_type':'tool','state':'DONE'}}),
])
def test_tracks_native_tool_boundaries(tmp_path,backend,start,end):
    m,name=manager(tmp_path)
    try:
        m._record_pending_tools(name,start,backend)
        m._record_pending_tools(name,start,backend)
        assert len(m.pending_tools[name])==1
        m._record_pending_tools(name,end,backend)
        assert not m.pending_tools[name]
    finally:m.close()


def test_codex_plan_item_is_not_a_pending_tool(tmp_path):
    m,name=manager(tmp_path)
    try:
        m._record_pending_tools(name,{'type':'item.started','item':{'id':'plan','type':'todo_list'}},'codex')
        assert not m.pending_tools[name]
    finally:m.close()
