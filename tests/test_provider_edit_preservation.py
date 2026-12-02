from pathlib import Path
import subprocess
import sys
import time

import pytest

from common import ROOT, read, save
from gpu import registered_jobs
from messages import Messages
from provider_editor import edit
from providers import FILE
from recovery import ResearchManager
from test_workers import cfg, env


def roster(tmp_path):
    run = tmp_path / 'roster'
    work = run / 'codex_1'
    (work / '.runtime').mkdir(parents=True)
    edit(tmp_path, None, {'family': 'codex', 'set': [
        {'name': 'primary', 'api_key': 'fixture-original', 'base_url': 'http://127.0.0.1:1'}
    ]})
    return run, work


def edit_endpoint(tmp_path):
    edit(tmp_path, None, {'family': 'codex', 'set': [
        {'name': 'primary', 'api_key': 'fixture-edited', 'base_url': 'http://127.0.0.1:2'}
    ]})


@pytest.mark.parametrize('status', ['paused', 'stopped'])
def test_provider_edit_preserves_operator_hold_and_saved_workspace(tmp_path, status):
    run, work = roster(tmp_path)
    config, environment = cfg(run), env(run, 'codex')
    save(run / 'run.json', config)
    state_path = work / '.runtime/state.json'
    save(state_path, {'spawn': 1, 'launches': 1, 'resumes': 0, 'next': 0,
                      'token': 'saved-native-session', 'status': status})
    transcript = work / '.runtime/launch_000001/transcript.jsonl'
    transcript.parent.mkdir()
    transcript.write_text('{"type":"thread.started","thread_id":"saved-native-session"}\n')
    notes = work / 'notes'
    notes.write_text('saved experiment')
    hold = work / '.runtime/PAUSE' if status == 'paused' else run / 'STOP'
    hold.touch()
    m = ResearchManager(run, config, environment)
    try:
        before = {path: path.read_bytes() for path in (hold, state_path, transcript, notes)}
        edit_endpoint(tmp_path)
        assert m.provider_pool('codex_1')[0].base_url == 'http://127.0.0.1:2'
        assert not m.active_sessions
        assert m.states['codex_1']['token'] == 'saved-native-session'
        assert m.states['codex_1']['status'] == status
        assert hold.is_file()
        assert {path: path.read_bytes() for path in before} == before
        assert list(transcript.parent.parent.glob('launch_*')) == [transcript.parent]
    finally:
        m.close()


@pytest.mark.parametrize('kind', ['claude', 'codex'])
def test_legacy_only_worker_credentials_are_rejected(tmp_path, kind):
    run = tmp_path / 'roster'
    run.mkdir()
    config, environment = cfg(run, kind), env(run, kind)
    environment.update(CODEX_API_KEY='fixture-legacy', CODEX_BASE_URL='http://127.0.0.1:1',
                       ANTHROPIC_API_KEY='fixture-legacy', ANTHROPIC_BASE_URL='http://127.0.0.1:1')
    m = ResearchManager(run, config, environment)
    # The scheduler fixture creates a named file from its legacy inputs.
    (tmp_path / FILE).unlink()
    name = f'{kind}_1'
    try:
        assert not m.launch_cli_job(name)
        runtime = run / name / '.runtime'
        assert m.states[name]['launches'] == 0 and name not in m.active_sessions
        log = (runtime / 'console.log').read_text()
        assert 'Check providers.env' in log and 'fixture-legacy' not in log
    finally:
        m.close()


def test_provider_edit_preserves_running_and_queued_gpu_helpers(tmp_path):
    run, work = roster(tmp_path)
    config = cfg(run)
    config['workers'][0]['gpus'] = [0]
    config['gemini_context_tokens'] = 700000
    config_path = run / 'run.json'
    save(config_path, config)
    Messages(work).add('Keep the experiment running.', source='operator')
    notice = work / '.runtime/operator_messages.json'
    preserved = {path: path.read_bytes() for path in (config_path, notice)}
    coordinator = Path(config['gpu_coord_file'])
    helpers = []
    release = work / 'release'
    command = [
        sys.executable, '-c',
        'import os,pathlib,sys,time\n'
        'started, release = map(pathlib.Path, sys.argv[1:])\n'
        'started.write_text(os.environ["CUDA_VISIBLE_DEVICES"])\n'
        'while not release.exists():\n'
        '    time.sleep(.05)\n',
    ]

    def start(label):
        log = tmp_path / f'{label}.log'
        with log.open('w') as output:
            helper = subprocess.Popen(
                [sys.executable, str(ROOT / 'main.py'), '_gpu', str(run), 'codex_1', '--',
                 *command, str(work / label), str(release)],
                stdout=output, stderr=subprocess.STDOUT,
            )
        helpers.append(helper)
        deadline = time.monotonic() + 6
        while helper.poll() is None and time.monotonic() < deadline:
            if 'Waiting for a shared GPU' in log.read_text():
                return helper
            time.sleep(.05)
        pytest.fail(log.read_text())

    try:
        running = start('running')
        deadline = time.monotonic() + 6
        jobs = []
        while running.poll() is None and time.monotonic() < deadline:
            jobs = list(registered_jobs(work))
            if jobs and (work / 'running').exists():
                break
            time.sleep(.05)
        assert len(jobs) == 1 and jobs[0]['helper_pid'] == running.pid
        assert (work / 'running').read_text() == '0'
        queued = start('queued')
        before = coordinator.read_bytes()
        assert read(coordinator)['allocations']

        edit_endpoint(tmp_path)

        assert running.poll() is None and queued.poll() is None
        assert not (work / 'queued').exists()
        assert list(registered_jobs(work)) == jobs
        assert coordinator.read_bytes() == before
        assert {path: path.read_bytes() for path in preserved} == preserved
        release.touch()
        for helper in helpers:
            assert helper.wait(timeout=8) == 0
        assert (work / 'queued').read_text() == '0'
        assert not list(registered_jobs(work))
        assert not read(coordinator)['allocations']
    finally:
        release.touch()
        for helper in helpers:
            if helper.poll() is None:
                helper.terminate()
            try:
                helper.wait(timeout=5)
            except subprocess.TimeoutExpired:
                helper.kill()
                helper.wait()
