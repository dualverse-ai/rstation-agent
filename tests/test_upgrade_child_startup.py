import fcntl
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

import controller_upgrade as upgrade


ROOT = Path(upgrade.__file__).parent


def setup_issuer(tmp_path, monkeypatch):
    bundle = tmp_path / 'bundle'
    bundle.mkdir()
    run = tmp_path / 'run'
    runtime = run / 'worker/.runtime'
    runtime.mkdir(parents=True)
    (run / 'controller.lock').touch()
    (run / 'run.json').write_text('{"workers":[{"name":"worker","gpus":[0]}],"gpu_per_agent":2}')
    source = bundle / 'src'
    source.mkdir()
    shutil.copyfile(ROOT / 'common.py', source / 'common.py')
    (source / 'gpu.py').write_text('')
    monkeypatch.setattr(upgrade, 'OWNER', os.geteuid())
    monkeypatch.setattr(upgrade, 'STORE', tmp_path)
    monkeypatch.setattr(upgrade, 'probe', lambda _: (bundle, Path(sys.executable)))
    monkeypatch.setattr(upgrade, 'verified_manifest', lambda *args, **kwargs: 'a' * 64)
    source = {'pid': 1}
    monkeypatch.setattr(upgrade, 'process_identity', lambda pid, *args: {'pid': pid})
    monkeypatch.setattr(upgrade, 'source_uid', lambda _: os.geteuid())
    monkeypatch.setattr(upgrade, 'controller_credentials', lambda _: {})
    monkeypatch.setattr(upgrade, 'has_startup_lock', lambda pid, info: pid == 1)
    monkeypatch.setattr(upgrade, 'explicit_environment', lambda _: {})
    monkeypatch.setattr(upgrade, 'live', lambda _: False)
    monkeypatch.setattr(upgrade, 'same_controller_lock', lambda *_: True)
    monkeypatch.setattr(upgrade, 'launcher_live', lambda _: True)
    monkeypatch.setattr(upgrade, 'write', lambda *_: None)
    active = dict(id='fixture', run=upgrade.run_identity(run), source=source, started=None)

    @contextmanager
    def transaction(_):
        yield None, None, active['run'], active

    monkeypatch.setattr(upgrade, 'issue', lambda *_args, **_kwargs: dict(active))
    monkeypatch.setattr(upgrade, 'transaction', transaction)
    return bundle, run, runtime


@pytest.mark.parametrize('site,label', [
    ('retained', 'Startup environment probe'),
    ('revision', 'Bundle revision probe'),
    ('fence', 'GPU fence'),
    ('replacement', 'Replacement controller'),
    ('guardian', 'Bundle guardian'),
])
def test_import_exit_reports_status_and_safe_stderr(tmp_path, monkeypatch, site, label):
    bundle, run, _ = setup_issuer(tmp_path, monkeypatch)
    failure = "import sys; sys.stderr.write('synthetic-secret' * 1000 + '\\n'); import yaml\n"
    # The child sees an isolated sys.path. Make the import fail even if the
    # system installation happens to expose PyYAML.
    failure = failure.replace('import yaml', "raise ModuleNotFoundError(\"No module named 'yaml'\")")
    (bundle / 'src/controller_guard.py').write_text(
        (failure if site == 'guardian' else '') + 'def code_revision(): return "1234567890abcdef"\n')
    (bundle / 'src/main.py').write_text(
        ('if __name__ == "__main__":\n    ' if site == 'replacement' else '') + failure
        if site in ('revision', 'replacement') else '')
    if site == 'retained':
        (bundle / 'src/startup_environment.py').write_text(failure)
    if site == 'fence':
        (bundle / 'src/gpu.py').write_text(failure)
    if site == 'guardian':
        command = [sys.executable, '-I', '-S', '-B', '-c', upgrade.BOOTSTRAP + upgrade.GUARDIAN_START,
                   str(bundle)]
        invoke = lambda: upgrade.transfer_guardian(command, {}, {}, run, {'pid': 1, 'token': 'fixture'},
                                                   '1234567890abcdef')
    else:
        args = SimpleNamespace(bundle=bundle, manifest=None, run=run, environment='fixture',
                               pid=1, token='test', boot='test', wait=2)
        invoke = lambda: upgrade.handoff(args)
    with pytest.raises(ValueError, match=rf"^{label} exited.*status 1.*No module named 'yaml'") as error:
        invoke()
    assert 'synthetic-secret' not in str(error.value)
    assert len(str(error.value).split('Stderr: ')[-1]) <= 300


def test_gpu_fence_timeout_uses_deadline(tmp_path, monkeypatch):
    bundle, run, runtime = setup_issuer(tmp_path, monkeypatch)
    with (runtime / 'gpu-slot-0.lock').open('a+') as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        started = time.monotonic()
        with pytest.raises(ValueError, match='^Handoff ended before the registered GPU jobs were idle.$'):
            with upgrade.gpu_fence(bundle, Path(sys.executable), run, {}, started + .3):
                pytest.fail('fence acquired a held slot')
        assert time.monotonic() - started >= .3


def test_stderr_redacts_a_secret_on_the_last_line():
    assert upgrade.safe_stderr_line('RuntimeError: token=synthetic-secret') == 'RuntimeError: [message withheld]'
    assert upgrade.safe_stderr_line('synthetic-secret') == '[message withheld]'


REPLACEMENT = """
if __name__ == '__main__':
    import fcntl
    import os
    from pathlib import Path
    import signal
    import sys
    import time

    run = Path(sys.argv[2])
    controller_lock = (run / 'controller.lock').open('r+b')
    fcntl.flock(controller_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    witness = int(sys.argv[sys.argv.index('--upgrade-witness-fd') + 1])
    def halt(*_):
        (run / 'term').touch()
        if not (run / 'ignore-term').exists():
            sys.exit(0)
        try:
            fcntl.flock(witness, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            (run / 'commit-denied').touch()

    signal.signal(signal.SIGTERM, halt)
    (run / 'ready').touch()
    while not (run / 'commit').exists():
        time.sleep(.005)
    fcntl.flock(witness, fcntl.LOCK_EX | fcntl.LOCK_NB)
    (run / 'committed').touch()
    while True:
        time.sleep(1)
"""


def wait_until(check):
    deadline = time.monotonic() + 5
    while not check():
        if time.monotonic() >= deadline:
            pytest.fail('Synthetic replacement failed to reach the expected state')
        time.sleep(.01)


def lock_is_held(handle):
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    fcntl.flock(handle, fcntl.LOCK_UN)
    return False


@pytest.fixture
def replacement(tmp_path, monkeypatch):
    bundle, run, _ = setup_issuer(tmp_path, monkeypatch)
    (bundle / 'src/controller_guard.py').write_text('def code_revision(): return "1234567890abcdef"\n')
    (bundle / 'src/main.py').write_text(REPLACEMENT)
    children = []
    witness_paths = {}
    real_startup = upgrade.startup_child
    controller_path = run / 'controller.lock'
    controller_inode = controller_path.stat().st_ino

    def has_lock(pid, info):
        if pid == 1:
            return info.st_ino == controller_inode
        assert pid == children[0].pid
        path = controller_path if info.st_ino == controller_inode else witness_paths[info.st_ino]
        with open(path, 'rb') as handle:
            return lock_is_held(handle)

    @contextmanager
    def startup(command, **kwargs):
        with real_startup(command, **kwargs) as result:
            if '_controller' in command:
                children.append(result[0])
                witness = kwargs.get('cancel_witness')
                if witness is not None:
                    info = os.fstat(witness.fileno())
                    witness_paths[info.st_ino] = f'/proc/self/fd/{witness.fileno()}'
            yield result

    monkeypatch.setattr(upgrade, 'has_startup_lock', has_lock)
    monkeypatch.setattr(upgrade, 'startup_child', startup)
    monkeypatch.setattr(upgrade, 'transfer_guardian', lambda *_: None)
    monkeypatch.setattr(upgrade, 'launched', lambda _args, _record, _child, ready: ready)
    args = SimpleNamespace(bundle=bundle, manifest=None, run=run, environment='fixture',
                           pid=1, token='test', boot='test', wait=5)
    try:
        yield run, args, children
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)


@pytest.mark.parametrize('ignore_term', [False, True])
def test_replacement_timeout_reaps_only_uncommitted_child(replacement, monkeypatch, ignore_term):
    run, args, children = replacement
    if ignore_term:
        (run / 'ignore-term').touch()
    original_wait = upgrade.wait_for_checkpoint

    def expire(child, fail, label, _timeout, verify, **kwargs):
        wait_until((run / 'ready').exists)
        assert upgrade.has_startup_lock(child.pid, (run / 'controller.lock').stat())
        original_wait(child, fail, label, 0, verify, **kwargs)

    monkeypatch.setattr(upgrade, 'wait_for_checkpoint', expire)
    with subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],
                          start_new_session=True) as old_native:
        try:
            with pytest.raises(ValueError, match='^Replacement controller timed out'):
                upgrade.handoff(args)
            assert children[0].returncode == (-signal.SIGKILL if ignore_term else 0)
            assert (run / 'term').exists()
            assert (run / 'commit-denied').exists() == ignore_term
            assert old_native.poll() is None
            with (run / 'controller.lock').open('r+b') as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            old_native.terminate()
            old_native.wait(timeout=5)


@pytest.mark.parametrize('at_deadline', [False, True])
def test_replacement_checkpoint_survives_startup_scope(replacement, monkeypatch, at_deadline):
    run, args, children = replacement
    original_wait = upgrade.wait_for_checkpoint

    def commit():
        (run / 'commit').touch()
        wait_until((run / 'committed').exists)

    def await_checkpoint(child, fail, label, _timeout, verify, **kwargs):
        if not at_deadline:
            commit()
            return original_wait(child, fail, label, 5, verify, **kwargs)

        def verify_across_deadline():
            result = verify()
            if not result:
                commit()
            return result

        return original_wait(child, fail, label, 0, verify_across_deadline, **kwargs)

    monkeypatch.setattr(upgrade, 'wait_for_checkpoint', await_checkpoint)
    assert upgrade.handoff(args) is True
    assert children[0].poll() is None
    assert not (run / 'term').exists()
    assert upgrade.has_startup_lock(children[0].pid, (run / 'controller.lock').stat())


def test_replacement_survives_verification_error_after_commit(replacement, monkeypatch):
    run, args, children = replacement

    def fail_verification(*args, **kwargs):
        (run / 'commit').touch()
        wait_until((run / 'committed').exists)
        raise OSError('synthetic verification failure')

    monkeypatch.setattr(upgrade, 'wait_for_checkpoint', fail_verification)
    with pytest.raises(OSError, match='synthetic verification failure'):
        upgrade.handoff(args)
    assert children[0].poll() is None
    assert not (run / 'term').exists()


@pytest.mark.parametrize('after_write', [False, True])
def test_replacement_cannot_start_when_launch_transaction_fails(replacement, monkeypatch, after_write):
    run, args, children = replacement
    persisted = []
    original_transaction = upgrade.transaction

    def write(_fd, _name, record):
        if not after_write:
            raise OSError('synthetic write failure')
        persisted.append(record['started'])

    @contextmanager
    def transaction(path):
        with original_transaction(path) as result:
            yield result
            if persisted:
                raise OSError('synthetic transaction exit failure')

    monkeypatch.setattr(upgrade, 'write', write)
    monkeypatch.setattr(upgrade, 'transaction', transaction)
    with pytest.raises(OSError, match='synthetic .* failure'):
        upgrade.handoff(args)
    assert children[0].returncode is not None
    assert bool(persisted) == after_write
    assert not (run / 'ready').exists()
    with (run / 'controller.lock').open('r+b') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
