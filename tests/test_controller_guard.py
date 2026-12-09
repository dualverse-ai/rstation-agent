import json
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import signal
import subprocess
import sys
from threading import Event
import time
from types import SimpleNamespace

import pytest
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from common import ROOT, alive, lock, pid_token, read, save
import controller_guard
import controller_upgrade
from controller_guard import ControllerGuard, ensure_guardian, reclaim_idle_clis, reload_when_idle


def test_large_journal_defers_and_codex_symlink_is_recognized(tmp_path):
    from controller_guard import pending_tools,native_child
    run,runtime,cfg=fixture_run(tmp_path)
    launch=runtime/'launch_000001';launch.mkdir()
    with (launch/'transcript.jsonl').open('wb') as out:out.truncate(33*1024*1024)
    assert pending_tools(run,cfg['workers'][0],{'launches':1})
    target=tmp_path/'node_modules/@openai/codex/bin/codex.js';target.parent.mkdir(parents=True);target.touch()
    link=tmp_path/'codex';link.symlink_to(target)
    assert native_child({'args':['node',str(link),'--config']})
    assert not native_child({'args':['node',str(tmp_path/'experiment.js')]})


def fixture_run(path, kind='claude'):
    name=f'{kind}_1'
    run=path/'run';runtime=run/name/'.runtime';runtime.mkdir(parents=True)
    cfg={'workers':[{'name':name,'kind':kind}]}
    save(run/'run.json',cfg)
    return run,runtime,cfg


def cleanup(p):
    if p.poll() is None:
        os.killpg(p.pid,signal.SIGKILL)
    p.wait(timeout=5)


def test_restart_then_stop_and_secret_not_written(tmp_path):
    run,runtime,cfg=fixture_run(tmp_path)
    service=ControllerGuard(run,dict(os.environ,PRIVATE_TEST_SECRET='not-for-disk'),[sys.executable,'-c','import time;time.sleep(60)'])
    try:
        assert service.tick()
        first=service.child
        assert first.poll() is None
        save(run/'controller.json',dict(pid=first.pid,token=pid_token(first.pid)))
        assert service.tick() and service.child is first
        first.kill();first.wait(timeout=5)
        service.next_start=0
        assert service.tick() and service.child.pid!=first.pid
        assert read(run/'controller-recovery.json')['status']=='awaiting_response'
        assert 'not-for-disk' not in ''.join(p.read_text() for p in run.glob('*.json'))
        (run/'STOP').touch()
        assert not service.tick()
        assert service.child.poll() is None
    finally:
        if service.child:cleanup(service.child)


def test_dotenv_guardian_restarts_with_configured_store(tmp_path, monkeypatch):
    import common

    run, _, _ = fixture_run(tmp_path)
    path = tmp_path / 'operator'
    path.mkdir()
    monkeypatch.setattr(common, 'ROOT', tmp_path)
    monkeypatch.delenv('RSTATION_MANAGED_ENVIRONMENT', raising=False)
    monkeypatch.delenv('RSTATION_UPGRADE_STORE', raising=False)
    (tmp_path / '.env').write_text(f'RSTATION_UPGRADE_STORE={path}\n')
    command = [sys.executable, '-c',
               'import os,pathlib; pathlib.Path("observed-store").write_text(os.environ["RSTATION_UPGRADE_STORE"])']
    monkeypatch.chdir(run)
    service = ControllerGuard(run, common.safe_environment(), command)
    try:
        assert service.tick()
        assert service.child.wait(timeout=5) == 0
        service.next_start = 0
        assert service.tick()
        assert service.child.wait(timeout=5) == 0
        assert (run / 'observed-store').read_text() == str(path)
    finally:
        if service.child:
            cleanup(service.child)


def test_solved_does_not_disable_research_guard(tmp_path):
    run,_,_=fixture_run(tmp_path)
    save(run/'controller.json',dict(reason='problem_solved'))
    guard=ControllerGuard(run,os.environ,[sys.executable,'-c','import time;time.sleep(60)'])
    try:
        assert guard.tick() and guard.child is not None
        (run/'STOP').touch()
        assert not guard.tick()
    finally:
        if guard.child:cleanup(guard.child)


def test_failed_child_backoff(tmp_path):
    run,_,_=fixture_run(tmp_path)
    guard=ControllerGuard(run,os.environ,[sys.executable,'-c','pass'])
    guard.tick();first=guard.child;first.wait(timeout=5)
    guard.tick()
    assert guard.child is None and guard.failures==1
    assert read(run/'guardian.json')['status']=='waiting'


@pytest.mark.parametrize('protection',['none','tool','journal','unknown_journal','node_tool','forged_receipt'])
def test_reclaim_preserves_work_and_unfreezes(tmp_path,protection):
    run,runtime,cfg=fixture_run(tmp_path, 'gemini' if protection=='forged_receipt' else 'claude')
    child_line=""
    if protection in {'tool','node_tool','forged_receipt'}:
        args="['bash','-c','exec -a node sleep 60']" if protection=='node_tool' else "['sleep','60']"
        child_line=f"p=subprocess.Popen({args});pathlib.Path(sys.argv[1]).write_text(str(p.pid))\n"
    code='import subprocess,time,pathlib,sys\n'+child_line+'time.sleep(60)'
    p=subprocess.Popen([sys.executable,'-c',code,str(tmp_path/'child')],start_new_session=True)
    try:
        if child_line:
            deadline=time.monotonic()+5
            while not (tmp_path/'child').exists() and time.monotonic()<deadline:time.sleep(.01)
            assert (tmp_path/'child').exists()
        save(runtime/'state.json',dict(pid=p.pid,pid_token=pid_token(p.pid),launches=1))
        if protection=='forged_receipt':
            child_pid=int((tmp_path/'child').read_text())
            assert os.getpgid(child_pid)==p.pid
            save(runtime/'live_input.json',dict(pid=child_pid,token=pid_token(child_pid),backend='gemini'))
        launch=runtime/'launch_000001';launch.mkdir()
        if protection!='unknown_journal':
            event={'type':'assistant','message':{'content':[{'type':'tool_use','id':'a','name':'Bash'}]}} if protection=='journal' else {'type':'result','is_error':False}
            (launch/'transcript.jsonl').write_text(json.dumps(event)+'\n')
        result=reclaim_idle_clis(run,cfg)
        if protection=='none':
            assert result;p.wait(timeout=5)
        else:
            assert not result and alive(p.pid,pid_token(p.pid))
            assert Path(f'/proc/{p.pid}/stat').read_text().rsplit(')',1)[1].split()[0] not in {'T','t'}
            if child_line:assert Path('/proc/'+(tmp_path/'child').read_text()).exists()
    finally:cleanup(p)


def test_missing_worker_pid_does_not_block_new_controller(tmp_path):
    run,_,cfg=fixture_run(tmp_path)
    assert reclaim_idle_clis(run,cfg)


@pytest.mark.parametrize('finished_tool',[False,True])
def test_large_journal_uses_completed_turn_but_protects_new_tools(tmp_path,finished_tool):
    from controller_guard import pending_tools
    run,runtime,cfg=fixture_run(tmp_path)
    worker=dict(name=cfg['workers'][0]['name'],kind='codex')
    launch=runtime/'launch_000001';launch.mkdir()
    with (launch/'transcript.jsonl').open('wb') as f:
        f.write(b'{}\n'*(12*1024*1024))
        f.write(b'{"type":"turn.completed"}\n')
        f.write(b'{"type":"item.started","item":{"id":"tool","type":"command_execution"}}\n')
        if finished_tool:
            f.write(b'{"type":"item.completed","item":{"id":"tool","type":"command_execution"}}\n')
    assert pending_tools(run,worker,{'launches':1}) is not finished_tool


def test_idle_detached_code_mode_host_reclaimed(tmp_path):
    run,runtime,cfg=fixture_run(tmp_path)
    p=subprocess.Popen([sys.executable,'-c',
        "import subprocess,pathlib,sys,time; c=subprocess.Popen(['bash','-c','exec -a codex-code-mode-host sleep 60'],start_new_session=True);pathlib.Path(sys.argv[1]).write_text(str(c.pid));c.wait()",
        str(tmp_path/'child')],start_new_session=True)
    child=None
    try:
        deadline=time.monotonic()+5
        while not (tmp_path/'child').exists() and time.monotonic()<deadline:time.sleep(.01)
        child=int((tmp_path/'child').read_text());time.sleep(.1)
        child_token=pid_token(child)
        save(runtime/'state.json',dict(pid=p.pid,pid_token=pid_token(p.pid),launches=1))
        launch=runtime/'launch_000001';launch.mkdir();(launch/'transcript.jsonl').write_text('{}\n')
        assert reclaim_idle_clis(run,cfg)
        p.wait(timeout=5)
        assert not alive(child,child_token)
    finally:
        cleanup(p)
        if child and pid_token(child):os.killpg(child,signal.SIGKILL)


def test_guardian_singleton_and_stop(tmp_path):
    run,_,_=fixture_run(tmp_path)
    save(run/'controller.json',dict(pid=os.getpid(),token=pid_token(os.getpid())))
    child=ensure_guardian(run,os.environ)
    try:
        assert child is not None
        assert ensure_guardian(run,os.environ) is None
        (run/'STOP').touch();child.wait(timeout=5)
        assert read(run/'guardian.json')['status']=='stopped'
    finally:cleanup(child)


def test_reload_replaces_controller_only_at_safe_checkpoint(tmp_path):
    run,runtime,_=fixture_run(tmp_path)
    ctl=subprocess.Popen(['sleep','60'],start_new_session=True)
    native=subprocess.Popen(['sleep','60'],start_new_session=True)
    try:
        state=dict(pid=native.pid,pid_token=pid_token(native.pid),launches=1)
        save(runtime/'state.json',state)
        info=dict(pid=ctl.pid,token=pid_token(ctl.pid))
        assert not reload_when_idle(run,info)
        assert ctl.poll() is None and native.poll() is None
        launch=runtime/'launch_000001';launch.mkdir();(launch/'transcript.jsonl').write_text('{}\n')
        assert reload_when_idle(run,info)
        ctl.wait(timeout=5);native.wait(timeout=5)
    finally:cleanup(native);cleanup(ctl)


OLD = '1' * 16
TARGET = '2' * 16
LATER = '3' * 16


def release(revision):
    return revision * 4


def identity(pid=None, revision=OLD):
    pid = pid or os.getpid()
    return dict(pid=pid, token=pid_token(pid), code_revision=revision)


def issue(run, action='publish', *, expect=None, source=None, target=TARGET):
    source = source or identity()
    return controller_upgrade.issue(SimpleNamespace(
        run=run, action=action, expect=expect, pid=source['pid'], token=source['token'],
        boot=controller_upgrade.boot_id(), release=release(target), revision=target, wait=60))


def observed(run, record, pid=None):
    process = controller_upgrade.process_identity(pid or os.getpid())
    args = SimpleNamespace(run=run)
    controller_upgrade.launched(args, record, process)
    return controller_upgrade.launched(args, record, process, ready=True)


@pytest.fixture
def store(tmp_path, monkeypatch):
    """Use genuine record modes and flock on a temporary, test-only directory."""
    from contextlib import contextmanager
    path = tmp_path/'operator'
    path.mkdir()

    @contextmanager
    def directory():
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            yield fd
        finally:
            os.close(fd)

    monkeypatch.setattr(controller_upgrade, 'OWNER', os.geteuid())
    monkeypatch.setattr(controller_upgrade, 'STORE', path)
    monkeypatch.setattr(controller_upgrade, 'protected_directory', directory)
    return path


@pytest.mark.parametrize('archive_fails', [False, True])
def test_verified_completion_ignores_stale_hash(tmp_path, store, monkeypatch, archive_fails):
    run, _, _ = fixture_run(tmp_path)
    source = subprocess.Popen(['sleep', '60'], start_new_session=True)
    try:
        record = issue(run, source=identity(source.pid))
        # This test process is the independently observed replacement.
        save(run/'controller.json', identity(revision=OLD))
        observed(run, record)
        monkeypatch.setattr(controller_guard, 'code_revision', lambda: LATER)
        monkeypatch.setattr(controller_guard, 'reload_when_idle', forbidden_reload)
        guard = ControllerGuard(run, {})
        assert guard.tick() and read(run/'guardian.json')['upgrade']['status'] == 'verified_live'
        if archive_fails:
            def fail(*_):
                raise PermissionError('test archive failure')
            monkeypatch.setattr(controller_upgrade, 'archive', fail)
            with pytest.raises(PermissionError):
                issue(run, 'archive', expect=record['id'])
        else:
            issue(run, 'archive', expect=record['id'])

        for step in (0, 31, 62):
            monkeypatch.setattr(controller_guard.time, 'time', lambda: 1000 + step)
            assert guard.tick()
            state = read(run/'guardian.json')
            assert guard.child is None and state['status'] == 'watching'
            if archive_fails:
                assert state['upgrade']['status'] == 'verified_live'
        assert len(list(store.glob('*.completed.json'))) == int(not archive_fails)
    finally:
        cleanup(source)


def forbidden_reload(*_):
    raise AssertionError('This process is not eligible for a handoff')


@pytest.mark.parametrize('entry', ['malformed', 'wrong_schema', 'wrong_mode', 'symlink',
                                  'fifo', 'oversized', 'foreign_run'])
def test_untrusted_upgrade_never_signals(tmp_path, store, monkeypatch, entry):
    run, _, _ = fixture_run(tmp_path)
    save(run/'controller.json', identity())
    record = issue(run)
    marker = store/controller_upgrade.record_name(controller_upgrade.run_identity(run))
    marker.unlink()
    if entry == 'symlink':
        target = tmp_path/'target.json'
        save(target, record)
        target.chmod(0o444)
        marker.symlink_to(target)
    elif entry == 'fifo':
        os.mkfifo(marker)
    else:
        if entry == 'foreign_run':
            record['run'][2] += 1
        marker.write_text({'malformed': '{', 'wrong_schema': '[]', 'oversized': ' ' * 9000}
                          .get(entry, json.dumps(record)))
        marker.chmod(0o644 if entry == 'wrong_mode' else 0o444)
    legacy = run/'controller-upgrade.json'
    legacy.symlink_to(marker)
    monkeypatch.setattr(controller_guard, 'reload_when_idle', forbidden_reload)
    assert ControllerGuard(run, {}).tick()
    assert 'upgrade' not in read(run/'guardian.json')
    assert legacy.is_symlink()


def test_unprivileged_issuer_and_writable_store_are_rejected(tmp_path, monkeypatch):
    if os.geteuid() != 0:
        denied = subprocess.run([sys.executable, '-I', str(ROOT/'controller_upgrade.py'),
                                 'archive', str(tmp_path), '--expect', 'f'*32],
                                capture_output=True, text=True)
        assert denied.returncode and 'requires root' in denied.stderr
    monkeypatch.setattr(controller_upgrade, 'STORE', tmp_path)
    with controller_upgrade.request(tmp_path) as record:
        assert record is None  # The path under /tmp is never a protected store.


def test_forged_heartbeat_and_receipts_do_not_prove_startup(tmp_path, store, monkeypatch):
    run, _, _ = fixture_run(tmp_path)
    record = issue(run)
    forged = identity(revision=TARGET)
    save(run/'controller.json', forged)
    for filename in ('controller-upgrade.json', 'controller-startup.json', 'controller-recovery.json'):
        save(run/filename, {**record, **forged, 'status': 'recovered'})
    with pytest.raises(ValueError, match='Exact loaded'):
        issue(run, 'archive', expect=record['id'])
    calls = []
    monkeypatch.setattr(controller_guard, 'reload_when_idle', lambda _, source: calls.append(source) and False)
    assert ControllerGuard(run, {}).tick()
    assert calls == [record['source']]
    assert read(run/'guardian.json')['upgrade']['attempts'] == 0


def test_reused_pid_cannot_authorize_signal_or_startup(tmp_path, store, monkeypatch):
    run, _, _ = fixture_run(tmp_path)
    record = issue(run)
    with pytest.raises(ValueError, match='no longer live'):
        controller_upgrade.process_identity(os.getpid(), '1')
    save(run/'controller.json', identity())
    # Simulate a source PID from an earlier boot and a heartbeat for today's PID.
    marker = store/controller_upgrade.record_name(controller_upgrade.run_identity(run))
    record['source']['boot'] = '00000000-0000-0000-0000-000000000000'
    marker.unlink()
    save(marker, record)
    marker.chmod(0o444)
    monkeypatch.setattr(controller_guard, 'reload_when_idle', forbidden_reload)
    assert ControllerGuard(run, {}).tick()
    assert read(run/'guardian.json')['upgrade']['status'] == 'awaiting_verified_startup'
    with pytest.raises(ProcessLookupError):
        with controller_guard.controller_signals(os.getpid(), '1'):
            forbidden_reload()


def test_new_publication_cannot_be_consumed_by_old_completion(tmp_path, store, monkeypatch):
    run, _, _ = fixture_run(tmp_path)
    original = issue(run)
    observed(run, original)
    entered, release_lock = Event(), Event()
    original_proof = controller_upgrade.process_identity

    def blocked_proof(*args):
        entered.set()
        assert release_lock.wait(5)
        return original_proof(*args)

    monkeypatch.setattr(controller_upgrade, 'process_identity', blocked_proof)
    with ThreadPoolExecutor(max_workers=2) as threads:
        publish = threads.submit(issue, run, expect=original['id'], target=LATER)
        try:
            assert entered.wait(5)
            complete = threads.submit(issue, run, 'archive', expect=original['id'])
            assert not complete.done()
        finally:
            release_lock.set()
        newer = publish.result(timeout=5)
        with pytest.raises(ValueError, match='Current request changed'):
            complete.result(timeout=5)
    with controller_upgrade.request(run) as active:
        assert active == newer
    assert (store/(original['id']+'.completed.json')).exists()


def test_superseded_request_when_newer_release_is_already_running(tmp_path, store, monkeypatch):
    run, _, _ = fixture_run(tmp_path)
    original = issue(run)
    newer = issue(run, expect=original['id'], target=LATER)
    observed(run, newer)
    assert (store/(original['id']+'.superseded.json')).exists()
    save(run/'controller.json', identity(revision=LATER))
    monkeypatch.setattr(controller_guard, 'reload_when_idle', forbidden_reload)
    assert ControllerGuard(run, {}).tick()
    upgrade = read(run/'guardian.json')['upgrade']
    assert (upgrade['id'], upgrade['status'], upgrade['attempts']) == (newer['id'], 'verified_live', 1)


def wait_until(condition):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        result = condition()
        if result:
            return result
        time.sleep(.02)
    pytest.fail('Timed out waiting for isolated process')


def test_real_upgrade_defers_and_starts_once(tmp_path, store, monkeypatch):
    from station.eval_research.gpu_coordinator import GPUCoordinator
    from test_workers import cfg, fake_cli
    run, runtime, config = fixture_run(tmp_path)
    config = cfg(tmp_path, 'claude')
    config.update(coder=False, council=False, replacement_managed=True)
    save(run/'run.json', config)
    (run.parent/'providers.env').write_text(
        'CLAUDE_PROVIDERS=primary\nCLAUDE_primary_API_KEY=fixture\n'
        'CLAUDE_primary_BASE_URL=https://claude.example.com\n')
    target = controller_guard.code_revision()
    script = tmp_path/'isolated-controller.py'
    script.write_text(f"""
import os, sys, time
from pathlib import Path
sys.path.insert(0, {str(ROOT / 'src')!r})
from common import lock, save, pid_token
from gpu import reap_orphan_gpu_jobs
run = Path(sys.argv[1])
with lock(run/'controller.lock', True):
    if '--keep-experiments' in sys.argv:
        reap_orphan_gpu_jobs(run, 'claude_1')
    save(run/'controller.json', dict(pid=os.getpid(), token=pid_token(os.getpid()), code_revision=sys.argv[2]))
    while not (run/'STOP').exists():
        time.sleep(.02)
""")
    env = {'PATH': os.defpath, 'CLAUDE_BIN_PATH': fake_cli(tmp_path, 'claude'),
           'RSTATION_WORKER_CLAUDE_API_KEY': 'mock-key',
           'RSTATION_WORKER_CLAUDE_BASE_URL': 'http://127.0.0.1:1'}
    command = [sys.executable, str(script), str(run)]
    old = subprocess.Popen(command + [OLD], env=env, start_new_session=True)
    native = subprocess.Popen(['sleep', '60'], start_new_session=True)
    helper = subprocess.Popen(['sleep', '60'], start_new_session=True)
    experiment = subprocess.Popen(['sleep', '60'], start_new_session=True)
    controller = None
    guard = ControllerGuard(run, env)
    private_env = tmp_path/'env.json'
    save(private_env, env)
    private_env.chmod(0o600)
    monkeypatch.setattr(controller_upgrade, 'checked_path', lambda path: path)
    monkeypatch.setattr(controller_upgrade, 'probe', lambda bundle: (bundle, Path(sys.executable)))
    # The test uses the supplied interpreter rather than provisioning a second
    # venv. Production resolves only the pinned bundle's site-packages.
    import yaml
    monkeypatch.setattr(controller_upgrade, 'BOOTSTRAP', controller_upgrade.BOOTSTRAP +
                        f'\nsys.path.append({str(Path(yaml.__file__).resolve().parents[1])!r})\n')
    monkeypatch.setattr(controller_upgrade, 'verified_manifest',
                        lambda bundle, _, **kwargs: release(target))
    monkeypatch.setattr(controller_upgrade, 'controller_credentials', lambda _: {})
    popen = subprocess.Popen
    def diagnostic_popen(command, *args, **kwargs):
        if '--upgrade-witness-fd' in command:
            kwargs['stderr'] = None
        return popen(command, *args, **kwargs)
    monkeypatch.setattr(subprocess, 'Popen', diagnostic_popen)
    pool = ThreadPoolExecutor(1)
    try:
        before = wait_until(lambda: read(run/'controller.json'))
        args = SimpleNamespace(run=run, environment=private_env, bundle=ROOT, manifest=ROOT,
            action='handoff', expect=None, wait=10, pid=before['pid'], token=before['token'],
            boot=controller_upgrade.boot_id())
        def active_request():
            with controller_upgrade.request(run) as active:
                return active
        (runtime/'PAUSE').touch()
        state = dict(pid=native.pid, pid_token=pid_token(native.pid), launches=1, token='saved-session',
                     spawn=1, resumes=0, route_count=0, next=0)
        save(runtime/'state.json', state)
        launch = runtime/'launch_000001'
        launch.mkdir()
        journal = launch/'transcript.jsonl'
        journal.write_text('{"type":"assistant","message":{"content":[{"type":"tool_use","id":"a","name":"Bash"}]}}\n')
        coordinator = GPUCoordinator(config['gpu_coord_file'], [0], 'isolated-owner', 300)
        assert coordinator.allocate('test-job', 1) == [0]
        save(runtime/'gpu-jobs/test.json', dict(owner='isolated-owner', helper_pid=helper.pid,
             helper_token=pid_token(helper.pid), pid=experiment.pid, token=pid_token(experiment.pid)))
        # DECISION-gpu-fence-timing.md and DECISION-gateway-timeout.md govern
        # the publication's handoff and saved-session timing.
        fence_waiting = Event()
        original_fence = controller_upgrade.gpu_fence
        from contextlib import contextmanager

        @contextmanager
        def observed_fence(*args, **kwargs):
            fence_waiting.set()
            with original_fence(*args, **kwargs):
                yield

        monkeypatch.setattr(controller_upgrade, 'gpu_fence', observed_fence)
        handoff = pool.submit(controller_upgrade.handoff, args)
        assert fence_waiting.wait(timeout=5)
        assert active_request() is None
        assert old.poll() is None and native.poll() is None
        cleanup(experiment)
        cleanup(helper)
        (runtime/'gpu-jobs/test.json').unlink()
        initial = wait_until(active_request)
        assert guard.tick()
        assert old.poll() is None and native.poll() is None
        assert read(run/'guardian.json')['upgrade']['attempts'] == 0

        journal.write_text('{}\n')
        import worker_control
        with monkeypatch.context() as patch:
            patch.setattr(worker_control, 'read_request', lambda folder: {'spec': {'action': 'fresh'}})
            guard.next_reload_check = 0
            assert guard.tick() and old.poll() is None and native.poll() is None

        guard.next_reload_check = 0
        assert guard.tick()
        old.wait(timeout=5)
        native.wait(timeout=5)
        proof = handoff.result(timeout=10)['observed']
        controller = proof['pid']
        after = wait_until(lambda: (info if (info := read(run/'controller.json'))['pid'] == controller else None))
        assert after['code_revision'] == target
        assert guard.tick() and read(run/'guardian.json')['upgrade']['status'] == 'verified_live'
        assert read(run/'guardian.json')['upgrade']['attempts'] == 1 and guard.child is None
        assert read(runtime/'state.json')['token'] == 'saved-session'
        assert (runtime/'PAUSE').exists()
        assert issue(run, 'archive', expect=initial['id'])['live_at_archive']
        new_guard = ControllerGuard(run, env)
        with monkeypatch.context() as patch:
            patch.setattr(controller_guard, 'reload_when_idle', forbidden_reload)
            for _ in range(3):
                assert new_guard.tick() and alive(controller, proof['token'])
                assert new_guard.child is None

        assert controller_upgrade.source_uid(proof) == os.getuid()
        with pytest.raises(PermissionError):
            Path(f'/proc/{controller}/environ').read_bytes()
        controller_lock = (run/'controller.lock').stat()
        assert controller_upgrade.has_startup_lock(controller, controller_lock)
        (run/'STOP').touch()
        assert not guard.tick()
        wait_until(lambda: not alive(controller, proof['token']))
    finally:
        (run/'STOP').touch()
        pool.shutdown()
        if controller and pid_token(controller):
            os.kill(controller, signal.SIGKILL)
        for proc in (guard.child, old, native, helper, experiment):
            if proc:
                cleanup(proc)


@pytest.mark.parametrize('expires', [False, True], ids=['job-ends', 'deadline-expires'])
def test_gpu_fence_releases_slots(tmp_path, detached_job, expires):
    from gpu import reserve_slots
    run, runtime, config = fixture_run(tmp_path)
    config.update(gpu_per_agent=1)
    config['workers'][0]['gpus'] = [0]
    save(run/'run.json', config)
    process, registration = detached_job(runtime, helper=True)
    with ThreadPoolExecutor(1) as pool:
        entered = Event()
        release_fence = Event()

        def fence():
            with controller_upgrade.gpu_fence(ROOT, Path(sys.executable), run, {},
                                              time.monotonic() + (1 if expires else 5)):
                entered.set()
                assert release_fence.wait(timeout=5)

        future = pool.submit(fence)
        if expires:
            with pytest.raises(ValueError, match='before the registered GPU jobs were idle'):
                future.result(timeout=5)
            assert process.poll() is None
        else:
            process.terminate()
            process.wait(timeout=5)
            registration.unlink()
            try:
                assert entered.wait(timeout=5)
                assert not reserve_slots(runtime, 1, 1)
            finally:
                release_fence.set()
            future.result(timeout=5)
    slots = reserve_slots(runtime, 1, 1)
    assert len(slots) == 1
    slots[0].close()


@pytest.mark.parametrize('line', [
    'Uid:\t0\t0\t0\t0',
    'Uid:\t1000\t0\t1000\t1000',
    'Uid:\t1000\t1000\t1000',
    'Uid:\t1000\t1000\t1000\t4294967296',
])
def test_source_uid_rejects_invalid_or_mixed_credentials(monkeypatch, line):
    source = controller_upgrade.process_identity(os.getpid())
    read_text = Path.read_text

    def status(path, *args, **kwargs):
        if path == Path(f"/proc/{source['pid']}/status"):
            return line
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'read_text', status)
    with pytest.raises(ValueError, match='Source.*UID'):
        controller_upgrade.source_uid(source)


def test_source_uid_rejects_identity_change_during_read(monkeypatch):
    source = controller_upgrade.process_identity(os.getpid())
    checks = iter((True, False))
    monkeypatch.setattr(controller_upgrade, 'live', lambda _: next(checks))
    with pytest.raises(ValueError, match='changed while reading'):
        controller_upgrade.source_uid(source)


def test_wrong_revision_startup_stays_held_and_historical_proof_is_labeled(tmp_path, store, monkeypatch):
    run, _, _ = fixture_run(tmp_path)
    source = subprocess.Popen(['sleep', '60'], start_new_session=True)
    try:
        record = issue(run, source=identity(source.pid))
        cleanup(source)
        save(run/'controller.json', identity(revision=LATER))
        started = controller_upgrade.process_identity(os.getpid())
        controller_upgrade.launched(SimpleNamespace(run=run), record, started)
        monkeypatch.setattr(controller_upgrade, 'launcher_live', lambda _: False)
        monkeypatch.setattr(controller_guard, 'reload_when_idle', forbidden_reload)
        guard = ControllerGuard(run, {})
        for _ in range(2):
            assert guard.tick() and guard.child is None
            assert read(run/'guardian.json')['upgrade']['status'] == 'deployment_review'
        assert read(run/'guardian.json')['upgrade']['attempts'] == 1
        with pytest.raises(ValueError, match='Exact loaded'):
            issue(run, 'archive', expect=record['id'])
        proof_child = subprocess.Popen(['sleep', '60'], start_new_session=True)
        try:
            observed(run, record, proof_child.pid)
        finally:
            cleanup(proof_child)
        assert guard.tick()
        assert read(run/'guardian.json')['upgrade']['status'] == 'completed_historical'
        assert not issue(run, 'archive', expect=record['id'])['live_at_archive']
    finally:
        cleanup(source)


def test_guardian_only_replacement_leaves_controller_and_native(tmp_path):
    run, runtime, _ = fixture_run(tmp_path)
    controller = subprocess.Popen(['sleep', '60'], start_new_session=True)
    native = subprocess.Popen(['sleep', '60'], start_new_session=True)
    ctl, cli = identity(controller.pid), identity(native.pid)
    save(run/'controller.json', ctl)
    save(runtime/'state.json', cli)
    first = second = None
    try:
        with lock(run/'controller.lock'):
            first = ensure_guardian(run, {'PATH': os.defpath})
            first.terminate()
            first.wait(timeout=5)
            second = ensure_guardian(run, {'PATH': os.defpath})
            assert second is not None and second.pid != first.pid
            assert ensure_guardian(run, {'PATH': os.defpath}) is None
            assert alive(ctl['pid'], ctl['token']) and alive(cli['pid'], cli['token'])
            assert read(run/'controller.json') == ctl and read(runtime/'state.json') == cli
    finally:
        for proc in (first, second, controller, native):
            if proc:
                cleanup(proc)
