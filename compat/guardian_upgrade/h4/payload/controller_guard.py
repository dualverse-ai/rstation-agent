"""Restart enrolled research controllers; credentials stay in process memory.

Only a running/explicitly launched run is enrolled. Explicit STOP exits
are terminal. Paused workers, saved conversations and live experiments survive.
"""
from contextlib import contextmanager
import ctypes
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

from common import ROOT, alive, lock, pid_token, read, save
import controller_upgrade
from live_watchdog import descendants, group_has_work, process


def code_revision():
    digest = hashlib.sha256()
    for name in ('main.py', 'recovery.py', 'gemini_failover.py', 'gemini_compaction.py', 'gemini_stream.py', 'claude_compaction.py', 'worker_control.py', 'fresh_approval.py', 'session_adoption.py', 'provider_control.py', 'live_cli.py', 'messages.py', 'controller_guard.py', 'capabilities.py', 'coder.py', 'coder_service.py', 'coder_workspace.py', 'council.py', 'council_service.py', 'antigravity.py'):
        digest.update((ROOT/name).read_bytes())
    digest.update((ROOT/'gemini_saved_approval.py').read_bytes())
    digest.update((ROOT/'controller_upgrade.py').read_bytes())
    return digest.hexdigest()[:16]


def pending_tools(run, worker, state):
    """Check the frozen CLI's journal, including tools with no OS child."""
    from types import SimpleNamespace
    from recovery import ResearchManager
    observer = SimpleNamespace(pending_tools={})
    path = run/worker['name']/'.runtime'/f"launch_{state.get('launches', 0):06d}"/'transcript.jsonl'
    if not path.exists():
        return True  # Cannot establish a safe checkpoint for a live CLI.
    large = path.stat().st_size > 32*1024*1024
    with path.open('rb') as stream:
        if large:
            stream.seek(-4*1024*1024, 2)
            stream.readline()  # Drop the possibly incomplete first event.
        lines = stream.readlines()
    anchored = not large
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            return True
        if isinstance(event, dict):
            # A completed turn bounds the history relevant to pending tools.
            # Descendant and process-group checks still protect background work.
            if event.get('type') == 'turn.completed':
                observer.pending_tools = {}
                anchored = True
            if anchored:
                ResearchManager._record_pending_tools(observer, worker['name'], event, worker['kind'])
    return not anchored or bool(observer.pending_tools.get(worker['name']))


def native_child(info, children=None):
    args = info['args']
    if not args:
        return False
    name = Path(args[0]).name
    if name == 'node':
        paths = [str(Path(a).resolve()) for a in args[1:3] if a.startswith('/')]
        if any('/@openai/codex/' in a or '/@anthropic-ai/claude-code/' in a for a in paths):
            return True
        # An installed launcher symlink can change while its old Node wrapper
        # stays alive. Recognize that wrapper from its still-running native
        # child, not from the newly installed symlink target alone.
        if len(args)>1 and args[1]=='/usr/local/bin/codex' and info.get('pid'):
            for child in (children or {}).values():
                if child['parent'] != info['pid']:
                    continue
                try:
                    current=process(child['pid'])
                    executable=(Path('/proc')/str(child['pid'])/'exe').resolve(strict=True)
                    if (current['start']==child['start'] and current['parent']==info['pid']
                            and executable.name=='codex' and '/@openai/codex/' in str(executable)):
                        return True
                except (OSError, ValueError, IndexError):
                    continue
        return False
    return name in {'codex', 'codex-code-mode-host', 'agy', 'claude'}


def stopped(pid, token):
    deadline = time.monotonic()+1
    while alive(pid, token) and time.monotonic() < deadline:
        if process(pid)['state'] in {'T', 't'}:
            return True
        time.sleep(.01)
    return False


def reclaim_idle_clis(run, config):
    """Fence orphan CLIs together, and never signal a live research tool."""
    frozen = []
    try:
        from worker_control import fresh_process_absent, fresh_state_approval, read_request
        for worker in config['workers']:
            folder = run/worker['name']/'.runtime'
            state = read(folder/'state.json', {})
            request = read_request(folder) or {}
            if (request.get('spec', {}).get('action') == 'fresh' or
                    (fresh_state_approval(folder, state) and state['fresh_session']['phase'] == 'started')):
                if not fresh_process_absent(folder, state, request.get('process_group')):
                    return False
        for worker in config['workers']:
            state = read(run/worker['name']/'.runtime/state.json', {})
            pid = state.get('pid')
            if not alive(pid, state.get('pid_token')):
                continue
            if os.getpgid(pid) != pid:
                return False
            os.killpg(pid, signal.SIGSTOP)
            frozen.append((pid, state['pid_token']))
            if not stopped(pid, state['pid_token']):
                return False
            children = descendants(pid)
            if any(not native_child(p, children) for p in children.values()):
                return False
            groups = {pid}
            # Codex starts its idle code-mode host in a separate process group.
            # Fence that host too, then inspect again for tools it could spawn.
            for p in children.values():
                if p['group'] in groups:
                    continue
                if Path(p['args'][0]).name != 'codex-code-mode-host' or p['group'] != p['pid']:
                    return False
                os.killpg(p['pid'], signal.SIGSTOP)
                frozen.append((p['pid'], p['start']))
                groups.add(p['pid'])
            if any(not stopped(p['pid'], p['start']) for p in children.values()):
                return False
            current = descendants(pid)
            if set(current) != set(children) or any(current[p]['start'] != children[p]['start'] for p in children):
                return False
            if any(group_has_work(group, {pid, *children}) for group in groups):
                return False
            if pending_tools(run, worker, state):
                return False
        from gpu import stop_group
        for pid, token in frozen:
            if alive(pid, token):
                stop_group(pid)
        return True
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return False
    finally:
        for pid, token in frozen:
            try:
                # Group members may outlive their leader; a reused PID must
                # never receive the signal.
                if alive(pid, token):
                    os.killpg(pid, signal.SIGCONT)
            except ProcessLookupError:
                pass


@contextmanager
def controller_signals(pid, token):
    """Pin the process before checking its start token and sending signals."""
    if hasattr(os, 'pidfd_open') and hasattr(signal, 'pidfd_send_signal'):
        fd = os.pidfd_open(pid)
        send = signal.pidfd_send_signal
    else:
        # Some Linux Conda builds omit Python's pidfd bindings. These syscall
        # numbers are shared by the supported x86-64 and AArch64 Linux ABIs.
        if sys.platform != 'linux' or os.uname().machine not in {'x86_64', 'aarch64'}:
            raise OSError('PID file descriptors unavailable')
        syscall = ctypes.CDLL(None, use_errno=True).syscall

        def checked(number, *args):
            result = syscall(number, *args)
            if result == -1:
                error = ctypes.get_errno()
                raise OSError(error, os.strerror(error))
            return result

        fd = checked(434, pid, 0)  # pidfd_open

        def send(fd, sig):
            checked(424, fd, int(sig), ctypes.c_void_p(), 0)  # pidfd_send_signal
    try:
        if not alive(pid, token):
            raise ProcessLookupError
        yield lambda sig: send(fd, sig)
    finally:
        os.close(fd)


def reload_when_idle(run, ctl):
    """Replace old Python code without running its destructive shutdown path."""
    pid, token = ctl.get('pid'), ctl.get('token')
    if not alive(pid, token):
        return False
    try:
        with controller_signals(pid, token) as send:
            send(signal.SIGSTOP)
            killed = False
            try:
                if not stopped(pid, token) or (run/'STOP').exists():
                    return False
                if not reclaim_idle_clis(run, read(run/'run.json', {})) or (run/'STOP').exists():
                    return False
                send(signal.SIGKILL)
                killed = True
                return True
            finally:
                if not killed:
                    send(signal.SIGCONT)
    except OSError:
        return False


class ControllerGuard:
    def __init__(self, run, env, command=None):
        self.run = Path(run)
        self.env = dict(env)
        self.command = command or [sys.executable, str(ROOT/'main.py'), '_controller', str(self.run), '--keep-experiments']
        self.child = None
        self.next_start = 0
        self.failures = 0
        self.healthy_since = None
        self.next_reload_check = 0
        self.handoff = None
        self.revision = code_revision()

    def check_upgrade(self, record, ctl, now):
        source = record['source']
        proof = record['observed']
        if proof:
            if controller_upgrade.at_target(proof, record):
                designated = (ctl.get('pid'), ctl.get('token')) == (proof['pid'], proof['token'])
                return 'verified_live' if designated and controller_upgrade.live(proof) else 'completed_historical'
            return 'deployment_review'
        if not controller_upgrade.launcher_live(record):
            return 'deployment_review'
        if self.handoff == record['id'] or not controller_upgrade.live(source):
            return 'awaiting_verified_startup'
        if (ctl.get('pid'), ctl.get('token')) != (source['pid'], source['token']):
            return 'deployment_review'
        if now >= self.next_reload_check:
            self.next_reload_check = now+30
            if reload_when_idle(self.run, source):
                self.handoff = record['id']
                return 'replacing'
        return 'waiting_for_idle'

    def tick(self):
        now = time.time()
        ctl = read(self.run/'controller.json', {})
        if (self.run/'STOP').exists():
            return False
        if self.child is not None and self.child.poll() is not None:
            self.child = None  # Reap an exited child, never a different process.
        running = alive(ctl.get('pid'), ctl.get('token'))
        state = dict(pid=os.getpid(), token=pid_token(os.getpid()), heartbeat=now,
                     status='watching' if running else 'waiting', controller_pid=ctl.get('pid'),
                     attempts=self.failures, code_revision=self.revision)
        with controller_upgrade.request(self.run) as upgrade:
            if upgrade:
                upgrade_status = self.check_upgrade(upgrade, ctl, now)
                if upgrade_status == 'replacing':
                    running = False
                    state['status'] = 'waiting'
                state.update(upgrade=dict(id=upgrade['id'], status=upgrade_status,
                                          revision=upgrade['revision'],
                                          attempts=int(upgrade['started'] is not None)))
        if not running and upgrade is None:
            # A writer can have the lock while the authorized launcher claims
            # the handoff. Read only the lease, never authorize a signal here.
            with controller_upgrade.request(self.run, snapshot=True) as lease:
                upgrade = lease
        launching = upgrade and controller_upgrade.launcher_live(upgrade)
        if running:
            if self.healthy_since is None:
                self.healthy_since = now
            if now-self.healthy_since > 120:
                self.failures = 0
            receipt = read(self.run/'controller-recovery.json', {})
            if receipt.get('status') == 'awaiting_response':
                config = read(self.run/'run.json', {})
                states = [read(self.run/w['name']/'.runtime/state.json', {})
                          for w in config.get('workers', [])
                          if not (self.run/w['name']/'.runtime/PAUSE').exists()]
                if states and all(min(s.get('last_response') or 0, s.get('last_tool_completed') or 0) > receipt['at'] for s in states):
                    receipt.update(status='recovered', verified_at=now)
                    save(self.run/'controller-recovery.json', receipt)
        elif not launching and self.child is None and now >= self.next_start:
            self.healthy_since = None
            # One controller.lock also arbitrates explicit resume/adoption races.
            try:
                handle = lock(self.run/'controller.lock', True)
            except BlockingIOError:
                save(self.run/'guardian.json', state)
                return True
            handle.close()
            if (self.run/'STOP').exists():
                return False
            self.failures += 1
            self.next_start = now+min(300, 5*2**min(self.failures-1, 6))
            with (self.run/'controller.log').open('ab') as log:
                self.child = subprocess.Popen(self.command, env=self.env, stdin=subprocess.DEVNULL,
                    stdout=log, stderr=log, start_new_session=True, close_fds=True)
            save(self.run/'controller-recovery.json', dict(at=now, status='awaiting_response',
                 previous_controller=ctl.get('pid'), previous_reason=ctl.get('reason'), pid=self.child.pid))
            state.update(status='restarting', attempts=self.failures, next_start=self.next_start)
        save(self.run/'guardian.json', state)
        return True


def ensure_guardian(run, env):
    """Enrol only an already active run, without restarting any researcher."""
    run = Path(run).resolve()
    with lock(run/'guardian-start.lock'):
        ctl = read(run/'controller.json', {})
        if (run/'STOP').exists() or not alive(ctl.get('pid'), ctl.get('token')):
            return None
        guard = read(run/'guardian.json', {})
        if alive(guard.get('pid'), guard.get('token')):
            return None
        with (run/'guardian.log').open('ab') as log:
            child = subprocess.Popen([sys.executable, str(ROOT/'controller_guard.py'), str(run)],
                env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                start_new_session=True, close_fds=True)
        deadline = time.monotonic()+10
        while time.monotonic() < deadline:
            guard = read(run/'guardian.json', {})
            if guard.get('pid') == child.pid and alive(child.pid, guard.get('token')):
                return child
            if child.poll() is not None:
                raise RuntimeError('Controller guardian failed to start; inspect guardian.log')
            time.sleep(.05)
        raise RuntimeError('Controller guardian startup timed out')


def main():
    run = Path(sys.argv[1]).resolve()
    stopping = False
    def halt(*_):
        nonlocal stopping
        stopping = True
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, halt)
    with lock(run/'guardian.lock', True):
        service = ControllerGuard(run, os.environ)
        try:
            while not stopping:
                try:
                    if not service.tick():
                        break
                except (OSError, ValueError) as exc:
                    # No exception text/locals: they can contain API credentials.
                    print('Guardian state unavailable: '+type(exc).__name__, flush=True)
                time.sleep(2)
        finally:
            save(run/'guardian.json', dict(pid=None, token=None, status='stopped'))


if __name__ == '__main__':
    main()
