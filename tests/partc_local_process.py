"""Child entry points for test_partc, using only per-test trees and run data."""
import argparse
from contextlib import contextmanager
import importlib.util
import json
import os
from pathlib import Path
import signal
import site
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch


tree, run, store = map(Path, sys.argv[1:4])
action, *args = sys.argv[4:]
sys.path[:0] = [str(tree / 'src'), str(tree)]
import controller_upgrade as issuer
from common import read

release_probe = issuer.probe
release_checked_path = issuer.checked_path
issuer.OWNER = os.geteuid()
issuer.STORE = store


@contextmanager
def isolated_store():
    fd = os.open(store, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield fd
    finally:
        os.close(fd)


issuer.protected_directory = isolated_store


def local_startup_paths():
    import startup_environment
    bundle = run.parent / 'protected-bundle'
    spec = importlib.util.spec_from_file_location('fixture_startup', bundle / 'src/startup_environment.py')
    fixture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture)
    startup_environment._directory_chain = fixture._directory_chain


def bundle_probe(shared):
    # An unprivileged fixture models root ownership on the protected copy
    # and its ancestors. The separate account tree keeps its real UID.
    original = Path.stat
    root = str(tree)
    parents = {str(path) for path in tree.parents} | {'/usr', '/usr/bin'}

    def ownership(path, *args, **kwargs):
        info = original(path, *args, **kwargs)
        name = str(path)
        if name == root or name.startswith(root + '/') or name in parents:
            return SimpleNamespace(st_uid=0, st_mode=info.st_mode & ~0o022)
        return info

    with (patch.object(Path, 'stat', ownership), patch.object(issuer, 'OWNER', 0),
          patch.object(issuer, 'checked_path', release_checked_path)):
        try:
            release_probe(shared)
        except ValueError as exc:
            assert 'Unprotected release' in str(exc)
        else:
            raise AssertionError('Account-owned tree passed root ownership check')
        return release_probe(tree)


def handoff():
    shared, manifest, pid, token, wait = args
    # This process shares the fixture account with the controller. Real PID
    # tokens, boot ID, lease and procfs flock evidence remain in use.
    issuer.probe = lambda _: bundle_probe(Path(shared))
    issuer.checked_path = lambda path: path.resolve(strict=True)
    issuer.controller_credentials = lambda _: {}
    issuer.BOOTSTRAP += '\nsys.path.extend(' + repr(site.getsitepackages()) + ')\n'
    issuer.BOOTSTRAP += ('import gemini_stream\n'
                         'gemini_stream.wrap_neon_launch = lambda launch, model: launch\n')
    popen = subprocess.Popen
    def capture_guardian(command, **kwargs):
        if '_guardian' in command:
            kwargs['stderr'] = None
        return popen(command, **kwargs)
    issuer.subprocess.Popen = capture_guardian
    options = argparse.Namespace(action='handoff', run=run, bundle=tree, manifest=Path(manifest), pid=int(pid),
                                 token=token, boot=issuer.boot_id(), wait=int(wait), expect=None)
    try:
        print(json.dumps(issuer.handoff(options)), flush=True)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None


def fake_native(mode):
    if mode in {'tool', 'group', 'gpu'}:
        marker = run.parent / ('gpu.pid' if mode == 'gpu' else 'tool.pid')
        stop = run.parent / 'tool-done'
        program = (
            'from pathlib import Path; import sys, time\n'
            'while not Path(sys.argv[1]).exists():\n    time.sleep(0.25)\n'
        )
        command = [sys.executable, '-c', program, str(stop)]
        if mode == 'group':
            command = ['bash', '-c', '"$@" & echo $! > "$0"', str(marker), *command]
        child = subprocess.Popen(command)
        if mode != 'group':
            marker.write_text(str(child.pid))
        child.wait()
    time.sleep(120)


if action == 'controller':
    local_startup_paths()
    from main import controller
    controller(run, keep_experiments=True)
elif action == 'guardian':
    local_startup_paths()
    import controller_guard
    sys.argv = ['controller_guard.py', str(run)]
    controller_guard.main()
elif action == 'retain':
    from startup_environment import retain
    retain(run, os.environ)
elif action == 'handoff':
    handoff()
elif action == 'ownership':
    bundle_probe(Path(args[0]))
elif action == 'archive':
    print(json.dumps(issuer.issue(SimpleNamespace(run=run, action='archive', expect=args[0]))))
elif action == 'reload':
    from controller_guard import reload_when_idle
    print(json.dumps(reload_when_idle(run, read(run / 'controller.json'))))
elif action == 'native':
    fake_native(args[0])
else:
    raise SystemExit(f'Unexpected test action {action}')
