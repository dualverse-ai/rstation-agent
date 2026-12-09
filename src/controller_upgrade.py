"""Operator-issued controller handoffs. The issuer runs from a protected copy."""
import argparse
from contextlib import ExitStack, contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import select
import signal
import stat
import subprocess
import tempfile
import threading
import time
import uuid


REPLACEMENT_TIMEOUT = 110

STORE = os.environ.get('RSTATION_UPGRADE_STORE')
OWNER = 0
LIMIT = 8192
OPEN = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
BOOTSTRAP = """import ctypes
import sys
if ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0) != 0:
    raise OSError('Cannot protect the controller from same-UID inspection.')
from pathlib import Path
bundle = Path(sys.argv.pop(1))
site = bundle / '.venv/lib' / ('python%d.%d' % sys.version_info[:2]) / 'site-packages'
sys.path[:0] = [str(bundle / 'src'), str(bundle), str(site)]
"""

QUIET_AFTER_STARTUP = """
import os
import threading
def quiet_after_startup(signal_fd):
    with os.fdopen(signal_fd, 'rb') as signal:
        signal.read(1)
    with open(os.devnull, 'wb') as discard:
        os.dup2(discard.fileno(), 2)
os.set_inheritable({fd}, False)
threading.Thread(target=quiet_after_startup, args=({fd},), daemon=True).start()
"""

WAIT_FOR_LAUNCH_RECORD = """
import os
with os.fdopen({fd}, 'rb') as start:
    if start.read(1) != b'1':
        raise SystemExit('Launch authorization was not recorded.')
"""


@contextmanager
def startup_child(command, *, checkpoint=False, cancel_witness=None, pass_fds=(), **options):
    """Capture a fixed-size tail in an anonymous, owner-only temporary file."""
    with tempfile.TemporaryFile() as capture, ExitStack() as stack:
        stop = threading.Event()
        lock = threading.Lock()
        reader, writer = os.pipe()
        with os.fdopen(reader, 'rb', buffering=0) as incoming, os.fdopen(writer, 'wb') as outgoing:
            if checkpoint:
                signal, release = os.pipe()
                with os.fdopen(signal, 'rb') as child_signal:
                    stack.enter_context(os.fdopen(release, 'wb'))
                    command = [*command[:5], QUIET_AFTER_STARTUP.format(fd=signal) + command[5],
                               *command[6:]]
                    child = subprocess.Popen(command, **{**options, 'stderr': outgoing},
                                             pass_fds=(*pass_fds, child_signal.fileno()))
            else:
                child = subprocess.Popen(command, stderr=outgoing, pass_fds=pass_fds, **options)
            if cancel_witness is not None:
                stack.callback(stop_unverified_child, child, cancel_witness)
            outgoing.close()

            def collect():
                tail = b''
                while not stop.is_set():
                    if not select.select([incoming], [], [], .05)[0]:
                        continue
                    data = incoming.read(LIMIT)
                    if not data:
                        return
                    tail = (tail + data)[-LIMIT:]
                    with lock:
                        capture.seek(0)
                        capture.write(tail)
                        capture.truncate()

            drain = threading.Thread(target=collect, daemon=True)
            drain.start()

            def fail(label, status):
                drain.join(.2)
                with lock:
                    capture.seek(0)
                    lines = capture.read(LIMIT).rstrip().splitlines()
                line = lines[-1].decode('utf-8', 'replace') if lines else ''
                raise ValueError(f'{label} exited before verification (status {status}). '
                                 f'Stderr: {safe_stderr_line(line)}')

            try:
                yield child, fail
            finally:
                try:
                    stack.close()
                finally:
                    stop.set()
                    drain.join()


def claim_uncommitted_witness(witness):
    try:
        fcntl.flock(witness, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def stop_unverified_child(child, witness):
    if child.poll() is not None or not claim_uncommitted_witness(witness):
        return
    # Holding our independent witness descriptor prevents a late child commit
    # while signals are in flight. Only the original, unreaped child is signaled.
    child.terminate()
    try:
        child.wait(timeout=2)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait(timeout=2)


def safe_stderr_line(line):
    # Exception messages and paths can contain credentials. Only emit fixed
    # exception names and stock import diagnostics from a known module.
    imported = re.fullmatch(
        r"ImportError: cannot import name '(idle_gpu_slots|protected_profile|code_revision|main|reap_orphan_gpu_jobs)' "
        r"from '(gpu|startup_environment|controller_guard|main)'(?: \(.*\))?", line)
    if imported:
        return f"ImportError: cannot import name '{imported[1]}' from '{imported[2]}'"
    missing = re.fullmatch(
        r"ModuleNotFoundError: No module named '(gpu|common|main|startup_environment|controller_guard|yaml|dotenv)'",
        line)
    if missing:
        return missing[0]
    category = line.partition(':')[0]
    if category in {'ImportError', 'ModuleNotFoundError', 'ValueError', 'RuntimeError',
                    'OSError', 'FileNotFoundError', 'PermissionError', 'SyntaxError',
                    'TypeError', 'AttributeError', 'KeyError', 'NameError'}:
        return f'{category}: [message withheld]'
    return '[message withheld]' if line else '[empty]'


def startup_probe(label, command, **options):
    with startup_child(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, **options) as (child, fail):
        try:
            stdout, _ = child.communicate(timeout=20)
        except subprocess.TimeoutExpired:
            child.kill()
            child.communicate()
            raise ValueError(f'{label} timed out.') from None
        if child.returncode:
            fail(label, child.returncode)
        return stdout


def wait_for_checkpoint(child, fail, label, timeout, verify, *, cancel_witness=None):
    deadline = time.monotonic() + timeout
    while True:
        status = child.poll()
        if status is not None:
            fail(label, status)
        if verify():
            return
        if time.monotonic() >= deadline:
            if cancel_witness is not None and not claim_uncommitted_witness(cancel_witness):
                # The child may have committed between the last check and the
                # deadline. Require the complete existing startup proof.
                if verify():
                    return
            raise ValueError(f'{label} timed out waiting for its startup checkpoint.')
        time.sleep(.2)


def matches(value, pattern):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def request_id(value):
    return matches(value, r'[0-9a-f]{32}')


def boot_id():
    return Path('/proc/sys/kernel/random/boot_id').read_text().strip()


def run_identity(run):
    path = Path(run).resolve(strict=True)
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError('Run must be a directory.')
    return [str(path), info.st_dev, info.st_ino]


def valid_proof(proof):
    return (type(proof) is dict and proof.keys() == {'pid', 'token', 'boot', 'release', 'revision', 'at'}
            and valid_process({key: proof[key] for key in ('pid', 'token', 'boot')})
            and matches(proof['release'], r'[0-9a-f]{64}')
            and matches(proof['revision'], r'[0-9a-f]{16}')
            and type(proof['at']) is int and 0 < proof['at'] < 2**63)


def valid_process(value):
    return (type(value) is dict and value.keys() == {'pid', 'token', 'boot'}
            and type(value['pid']) is int and 1 < value['pid'] < 2**31
            and matches(value['token'], r'[0-9]{1,20}')
            and matches(value['boot'], r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}'))


def process_token(pid):
    try:
        fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
        return None if fields[0] in {'Z', 'X'} else fields[19]
    except (OSError, IndexError):
        return None


def live(identity):
    return identity['boot'] == boot_id() and process_token(identity['pid']) == identity['token']


def launcher_live(record):
    return (record['observed'] is None and time.monotonic() < record['expires']
            and live(record['launcher']))


def at_target(proof, record):
    return all(proof[key] == record[key] for key in ('release', 'revision'))


def valid_startup(value):
    return (isinstance(value, list) and len(value) == 2
            and (value[0] is None or matches(value[0], r'[0-9]+(?::[0-9]+){4}'))
            and matches(value[1], r'[0-9]+(?::[0-9]+){4}'))


@contextmanager
def protected_directory():
    path = Path(STORE or '')
    if not path.is_absolute() or '..' in path.parts or path == Path('/'):
        raise ValueError('Configure an absolute RSTATION_UPGRADE_STORE.')
    with ExitStack() as stack:
        fd = None
        for part in path.parts:
            fd = os.open(part, OPEN | os.O_DIRECTORY, dir_fd=fd)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            if info.st_uid != OWNER or info.st_mode & 0o022:
                raise ValueError('Untrusted upgrade directory.')
        yield fd


def current(fd, name, identity):
    try:
        handle = os.open(name, OPEN, dir_fd=fd)
    except FileNotFoundError:
        return None
    with os.fdopen(handle, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != OWNER
                or stat.S_IMODE(info.st_mode) != 0o444 or info.st_size > LIMIT):
            raise ValueError('Untrusted upgrade record.')
        data = stream.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise ValueError('Oversized upgrade record.')
    record = json.loads(data)
    if (type(record) is not dict or record.keys() - {'startup'} != {
            'id', 'run', 'release', 'revision', 'source', 'observed', 'started', 'launcher', 'expires'}
            or ('startup' in record and not valid_startup(record['startup']))
            or not request_id(record['id']) or record['run'] != identity
            or not matches(record['release'], r'[0-9a-f]{64}')
            or not matches(record['revision'], r'[0-9a-f]{16}')
            or not valid_process(record['source']) or not valid_process(record['launcher'])
            or type(record['expires']) is not int
            or (record['started'] is not None and not valid_process(record['started']))
            or (record['observed'] is not None and not valid_proof(record['observed']))):
        raise ValueError('Invalid upgrade record.')
    return record


def record_name(identity):
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest() + '.json'


@contextmanager
def request(run, *, snapshot=False):
    """Hold a shared lock through the guardian's decision and any signal."""
    with ExitStack() as stack:
        try:
            identity = run_identity(run)
            fd = stack.enter_context(protected_directory())
            if not snapshot:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            record = current(fd, record_name(identity), identity)
            if run_identity(run) != identity:
                record = None
        except (OSError, ValueError, RecursionError):
            record = None
        yield record


def write(fd, name, record):
    temp = '.upgrade-' + uuid.uuid4().hex
    handle = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
    try:
        with os.fdopen(handle, 'w') as stream:
            json.dump(record, stream)
            stream.flush()
            os.fchmod(stream.fileno(), 0o444)
            os.fsync(stream.fileno())
        os.replace(temp, name, src_dir_fd=fd, dst_dir_fd=fd)
        os.fsync(fd)
    finally:
        try:
            os.unlink(temp, dir_fd=fd)
        except FileNotFoundError:
            pass


def archive(fd, name, record, outcome):
    audit = record['id'] + '.' + outcome + '.json'
    os.rename(name, audit, src_dir_fd=fd, dst_dir_fd=fd)
    os.fsync(fd)


def process_identity(pid, token=None, boot=None):
    identity = dict(pid=pid, token=process_token(pid) if token is None else token,
                    boot=boot_id() if boot is None else boot)
    if not valid_process(identity) or not live(identity):
        raise ValueError('Verified process is no longer live.')
    return identity


@contextmanager
def transaction(run):
    if os.geteuid() != OWNER:
        raise ValueError('Controller upgrade issuance requires root.')
    identity = run_identity(run)
    name = record_name(identity)
    with protected_directory() as fd:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if run_identity(run) != identity:
            raise ValueError('Run directory changed.')
        yield fd, name, identity, current(fd, name, identity)


def issue(args, *, expected_run=None, expected_uid=None, source_lock=None, startup=None):
    with transaction(args.run) as (fd, name, identity, record):
        if expected_run is not None and identity != expected_run:
            raise ValueError('Run directory changed during preflight.')
        if (record['id'] if record else None) != args.expect:
            raise ValueError('Current request changed. Verify the current record.')
        if args.action == 'archive':
            if not record['observed'] or not at_target(record['observed'], record):
                raise ValueError('Exact loaded target evidence is required for completion.')
            archive(fd, name, record, 'completed')
            return dict(record, live_at_archive=live(record['observed']))

        source = process_identity(args.pid, args.token, args.boot)
        if expected_uid is not None and (source_uid(source) != expected_uid
                or not same_controller_lock(Path(identity[0]), source_lock)
                or not has_startup_lock(args.pid, source_lock)):
            raise ValueError('Source credentials or controller lock changed during preflight.')
        if not matches(args.release, r'[0-9a-f]{64}') or not matches(args.revision, r'[0-9a-f]{16}'):
            raise ValueError('Invalid release or revision.')
        if record:
            if record['revision'] == args.revision and record['release'] == args.release:
                raise ValueError('This target already has a request. Review the deployment.')
            outcome = ('completed' if record['observed'] and at_target(record['observed'], record)
                       else 'superseded')
            archive(fd, name, record, outcome)
        record = dict(id=uuid.uuid4().hex, run=identity, release=args.release, revision=args.revision,
                      source=source, launcher=process_identity(os.getpid()), observed=None, started=None,
                      expires=int(time.monotonic()) + args.wait + 120)
        if startup is not None:
            record['startup'] = startup
        write(fd, name, record)
        return record


def parse_id(value):
    if not request_id(value):
        raise argparse.ArgumentTypeError('Expected a 32-digit request ID.')
    return value


def checked_path(path):
    path = path.resolve(strict=True)
    for part in (path, *path.parents):
        info = part.stat()
        if info.st_uid != OWNER or info.st_mode & 0o022:
            raise ValueError('Unprotected release, interpreter or issuer input path.')
    return path


def walk_error(error):
    raise error


def probe(bundle):
    bundle = checked_path(bundle)
    for parent, dirs, files in os.walk(bundle, onerror=walk_error):
        for name in dirs + files:
            path = Path(parent) / name
            resolved = checked_path(path)
            if not resolved.is_relative_to(bundle) or not (resolved.is_file() or resolved.is_dir()):
                raise ValueError('Bundle contains an external link or special file.')
    python = bundle / '.venv/bin/python'
    if (not python.is_file() or not os.access(python, os.X_OK)
            or not (bundle/'main.py').is_file() or not (bundle/'src/launcher.py').is_file()):
        raise ValueError('Bundle requires main.py, src/launcher.py, and a protected .venv/bin/python.')
    if Path('/proc/sys/kernel/yama/ptrace_scope').read_text().strip() not in {'1', '2', '3'}:
        raise ValueError('The startup witness requires Yama ptrace restrictions.')
    cfg = bundle/'.venv/pyvenv.cfg'
    homes = [line.partition('=')[2].strip() for line in cfg.read_text().splitlines()
             if line.partition('=')[0].strip() == 'home']
    if len(homes) != 1 or not Path(homes[0]).is_absolute():
        raise ValueError('The venv must identify its protected Python home.')
    home = checked_path(Path(homes[0]))
    if not (home.is_relative_to(bundle) or home.is_relative_to('/usr')):
        raise ValueError('Python home must be within the bundle or the trusted operating system.')
    return bundle, python


def verified_manifest(bundle, manifest, *, expected=()):
    data = checked_path(manifest).read_bytes()
    names = set()
    for line in data.decode('ascii').splitlines():
        digest, separator, name = line.partition('  ')
        path = bundle/name
        if (not separator or not matches(digest, r'[0-9a-f]{64}') or not name
                or Path(name).is_absolute() or '..' in Path(name).parts
                or not path.resolve().is_relative_to(bundle)):
            raise ValueError('Invalid release manifest entry.')
        checksum = hashlib.sha256()
        with path.open('rb') as stream:
            for chunk in iter(lambda: stream.read(128 * 1024), b''):
                checksum.update(chunk)
        if checksum.hexdigest() != digest:
            raise ValueError('Release checksum mismatch.')
        names.add(name)
    if not {'main.py', 'src/launcher.py', 'src/controller_guard.py',
            'src/controller_upgrade.py', *expected} <= names:
        raise ValueError('Release manifest omits required source files.')
    return hashlib.sha256(data).hexdigest()


def launched(args, request, child, *, ready=False):
    with transaction(args.run) as (fd, name, identity, record):
        if not record or record['id'] != request['id'] or not live(child):
            raise ValueError('Request or replacement process changed.')
        if ready:
            if record['started'] != child:
                raise ValueError('Replacement identity mismatch.')
            record['observed'] = dict(child, release=record['release'], revision=record['revision'],
                                      at=time.time_ns())
        else:
            record['started'] = child
        write(fd, name, record)
        return record


def has_startup_lock(pid, info):
    identity = f'{os.major(info.st_dev):02x}:{os.minor(info.st_dev):02x}:{info.st_ino}'
    for line in Path('/proc/locks').read_text().splitlines():
        if line.split()[1:6] == ['FLOCK', 'ADVISORY', 'WRITE', str(pid), identity]:
            return True
    return False


def controller_credentials(uid):
    account = pwd.getpwuid(uid)
    return dict(user=uid, group=account.pw_gid, extra_groups=os.getgrouplist(account.pw_name, account.pw_gid))


def source_uid(source):
    if not live(source):
        raise ValueError('Verified source is no longer live.')
    status = Path(f"/proc/{source['pid']}/status").read_text(errors='replace')
    entries = [line.split()[1:] for line in status.splitlines() if line.startswith('Uid:')]
    if not live(source):
        raise ValueError('Verified source changed while reading credentials.')
    # Linux exposes real, effective, saved and filesystem UIDs here even for
    # non-dumpable processes whose procfs directory is owned by root.
    if len(entries) != 1 or len(entries[0]) != 4 or any(
            not matches(value, r'[0-9]{1,10}') for value in entries[0]):
        raise ValueError('Source UID record is invalid.')
    uids = {int(value) for value in entries[0]}
    if len(uids) != 1 or not 0 < (uid := uids.pop()) < 2**32 - 1:
        raise ValueError('Source must have matching non-root real, effective, saved and filesystem UIDs.')
    return uid


def same_controller_lock(run, previous):
    current = (run/'controller.lock').lstat()
    return (stat.S_ISREG(current.st_mode)
            and (current.st_dev, current.st_ino) == (previous.st_dev, previous.st_ino))


def explicit_environment(path):
    secret = checked_path(path)
    if secret != Path(path).absolute():
        raise ValueError('The private environment path must be canonical and contain no symlinks.')
    # Its protected ancestors provide the immutability guarantee of this
    # legacy input. Reject special files before reading any bytes.
    info = secret.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or stat.S_IMODE(info.st_mode) != 0o600:
        raise ValueError('The private environment must be a regular mode-0600 file.')
    try:
        with secret.open('rb') as stream:
            data = stream.read(256 * 1024 + 1)
        if len(data) > 256 * 1024:
            raise ValueError
        env = json.loads(data)
        if type(env) is not dict or any(
                not key or '=' in key or '\0' in key or not isinstance(value, str) or '\0' in value
                for key, value in env.items()):
            raise ValueError
        for key, value in env.items():
            os.fsencode(key)
            os.fsencode(value)
    except (ValueError, RecursionError):
        raise ValueError('Invalid private environment.') from None
    if any(key.upper().startswith(('LD_', 'DYLD_', 'PYTHON', 'BASH_ENV', 'ENV',
                                    'NODE_OPTIONS', 'PERL5OPT', 'RUBYOPT', 'GCONV_PATH',
                                    'GLIBC_TUNABLES')) for key in env):
        raise ValueError('Startup environment contains loader or interpreter overrides.')
    return env


RETAINED_PROBE = """
import json
import os
import startup_environment as retained
try:
    run = sys.argv[1]
    expected_run = [run, int(sys.argv[2]), int(sys.argv[3])]
    explicit = os.environ if sys.argv[4] == 'explicit' else None
    _, stamps = retained.protected_profile(run, expected_run, explicit=explicit)
except retained.EnvironmentError as error:
    print(error.status)
    sys.exit(0)
except OSError:
    print('unavailable')
    sys.exit(0)
print(json.dumps(stamps))
"""

RETAINED_START = """
import os
import startup_environment as retained
environment_stamp, config_stamp, device, inode = sys.argv[1:5]
del sys.argv[1:5]
run = sys.argv[2]
values, _ = retained.protected_profile(run, [run, int(device), int(inode)], [environment_stamp, config_stamp])
# The interpreter has already started with a clean environment under the
# runtime account. The retained library search path is for worker child execs.
os.environ.update(values)
"""

EXPLICIT_START = """
import os
import startup_environment as retained
config_stamp, device, inode = sys.argv[1:4]
del sys.argv[1:4]
run = sys.argv[2]
retained.protected_profile(run, [run, int(device), int(inode)], [None, config_stamp], explicit=os.environ)
"""


GPU_FENCE = """
import contextlib
import fcntl
import time
from common import alive, read
import gpu

def live_helper(workspaces):
    for work in workspaces:
        for path in (work/'.runtime/gpu-jobs').glob('*.json'):
            job = read(path, {})
            if alive(job.get('helper_pid'), job.get('helper_token')):
                return True
    return False

@contextlib.contextmanager
def legacy_idle_gpu_slots(run, config):
    workers = config['workers']
    workspaces = [run/worker['name'] for worker in workers]
    with contextlib.ExitStack() as stack:
        if live_helper(workspaces):
            yield False
            return
        for worker, work in zip(workers, workspaces):
            if not worker.get('gpus'):
                continue
            for index in range(config['gpu_per_agent']):
                slot = stack.enter_context((work/'.runtime'/f'gpu-slot-{index}.lock').open('a+'))
                try:
                    fcntl.flock(slot, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    yield False
                    return
        yield not live_helper(workspaces)

idle_gpu_slots = getattr(gpu, 'idle_gpu_slots', legacy_idle_gpu_slots)
run = Path(sys.argv[1])
while not (run/'STOP').exists():
    with idle_gpu_slots(run, read(run/'run.json')) as idle:
        if idle:
            print('idle', flush=True)
            sys.stdin.buffer.read(1)
            sys.exit(0)
    time.sleep(0.5)
print('stopped', flush=True)
"""

GUARDIAN_START = """
from controller_guard import main
pid, token, revision, witness = sys.argv[3:]
sys.argv[1] = sys.argv[2]
main((int(pid), token, revision), int(witness))
"""


@contextmanager
def gpu_fence(bundle, python, run, credentials, deadline):
    # The run and GPU slot files belong to the runtime account.
    command = [str(python), '-I', '-S', '-B', '-c', BOOTSTRAP + GPU_FENCE, str(bundle), str(run)]
    with startup_child(command, cwd='/', env={}, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                       **credentials) as (fence, fail), fence:
        try:
            reply = b''
            while b'\n' not in reply and len(reply) < 16:
                if not select.select([fence.stdout], [], [], max(0, deadline - time.monotonic()))[0]:
                    raise ValueError('Handoff ended before the registered GPU jobs were idle.')
                chunk = os.read(fence.stdout.fileno(), 16 - len(reply))
                if not chunk:
                    try:
                        status = fence.wait(timeout=.2)
                    except subprocess.TimeoutExpired:
                        raise ValueError('GPU fence closed its startup pipe.') from None
                    fail('GPU fence', status)
                reply += chunk
            if reply == b'stopped\n':
                raise ValueError('Handoff stopped while waiting for the registered GPU jobs to become idle.')
            if reply != b'idle\n':
                raise ValueError('GPU fence returned an invalid startup reply.')
            yield
        finally:
            fence.stdin.close()
            if reply != b'idle\n' and fence.poll() is None:
                fence.kill()


def transfer_guardian(command, env, credentials, run, controller, revision):
    # Use the same protected interpreter and startup inputs as the controller.
    with tempfile.TemporaryFile(dir=STORE) as witness:
        takeover = [str(controller['pid']), controller['token'], revision, str(witness.fileno())]
        with startup_child([*command, '_guardian', str(run), *takeover], checkpoint=True,
            env=env, cwd='/', start_new_session=True, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, pass_fds=(witness.fileno(),), **credentials) as (guardian, fail):
            info = os.fstat(witness.fileno())
            wait_for_checkpoint(guardian, fail, 'Bundle guardian', 15,
                                lambda: has_startup_lock(guardian.pid, info) and live(controller))


ADOPTION_PROBE = """
import os
from common import read
from live_adoption import discover, independent_transport
run = Path(sys.argv[1])
source, uid = map(int, sys.argv[2:4])
if os.geteuid() != uid or (run/'STOP').exists():
    sys.exit(2)
sessions = discover(run, read(run/'run.json'), parent=source)
sys.exit(0 if sessions and all(independent_transport(s) for s in sessions.values()) else 2)
"""


@contextmanager
def fence_for_adoption(run, source, uid, source_lock, validate):
    from common import read
    from controller_guard import controller_signals, stopped

    entry = read(run/'guardian.json', {})
    guardian = process_identity(entry.get('pid'), entry.get('token'), source['boot'])
    guard_lock = (run/'guardian.lock').lstat()
    if source_uid(guardian) != uid or not has_startup_lock(guardian['pid'], guard_lock):
        raise ValueError('Could not verify guardian ownership.')
    with ExitStack() as stack:
        signals = []
        for owner in (guardian, source):
            pid, token = owner['pid'], owner['token']
            send = stack.enter_context(controller_signals(pid, token))
            if stopped(pid, token, timeout=0):
                raise ValueError('Existing owner is already stopped.')
            send(signal.SIGSTOP)
            stack.callback(resume_adoption_owner, owner, send)
            if not stopped(pid, token):
                raise ValueError('Could not fence existing owner.')
            signals.append(send)
        if (not same_controller_lock(run, source_lock)
                or not has_startup_lock(source['pid'], source_lock)
                or not has_startup_lock(guardian['pid'], guard_lock)):
            raise ValueError('Controller or guardian lock changed.')
        validate()
        yield signals[1], signals[0], guardian


def resume_adoption_owner(owner, send):
    if live(owner):
        try:
            send(signal.SIGCONT)
        except ProcessLookupError:
            pass


def start_adoption_guardian(command, env, credentials, run, previous):
    from common import read
    deadline = time.monotonic() + 15
    while live(previous):
        if time.monotonic() >= deadline:
            raise ValueError('Previous guardian did not exit.')
        time.sleep(.05)
    with startup_child(command, checkpoint=True, env=env, cwd='/', start_new_session=True,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       **credentials) as (child, fail):
        def verified():
            receipt = read(run/'guardian.json', {})
            return (receipt.get('pid') == child.pid
                    and has_startup_lock(child.pid, (run/'guardian.lock').stat()))
        try:
            wait_for_checkpoint(child, fail, 'Adoption guardian', 15, verified)
        except (OSError, ValueError):
            if child.poll() is None:
                child.kill()
                child.wait()
            raise


def handoff(args):
    if os.geteuid() != OWNER:
        raise ValueError('Controller upgrade issuance requires root.')
    bundle, python = probe(args.bundle)
    environment = getattr(args, 'environment', None)
    adoption = getattr(args, 'adopt_live', False)
    expected = ['src/gpu.py']
    if adoption:
        expected += ['src/live_adoption.py', 'src/checkpoint_retirement.py',
                     'src/worker_control.py', 'src/recovery.py', 'src/provider_relay.py']
    if environment is None or (bundle/'src/startup_environment.py').is_file():
        expected += ['src/startup_environment.py', 'src/providers.py', 'src/common.py']
    args.release = verified_manifest(bundle, args.manifest, expected=expected)
    run_id = run_identity(args.run)
    run = Path(run_id[0])
    if environment is None and run != Path(args.run).absolute():
        raise ValueError('Use the canonical run directory for retained startup.')
    source = process_identity(args.pid, args.token, args.boot)
    uid = source_uid(source)
    if run.stat().st_uid != uid:
        raise ValueError('The source must run as the non-root owner of the run directory.')
    source_lock = (run/'controller.lock').lstat()
    if not stat.S_ISREG(source_lock.st_mode) or not has_startup_lock(args.pid, source_lock):
        raise ValueError('The source does not hold this run\'s controller lock.')
    credentials = controller_credentials(uid)
    startup = None
    env = {} if environment is None else explicit_environment(environment)
    startup_code, inputs = '', []
    if environment is None or (bundle/'src/startup_environment.py').is_file():
        # A clean, credential-dropped child opens the account file using the
        # verified code. The privileged issuer receives filesystem metadata only.
        device, inode = (str(value) for value in run_id[1:])
        result = startup_probe('Startup environment probe',
            [str(python), '-I', '-S', '-B', '-c', BOOTSTRAP + RETAINED_PROBE,
            str(bundle), str(run), device, inode, 'retained' if environment is None else 'explicit'],
            env=env, cwd='/', **credentials).decode('ascii', 'replace').strip()
        try:
            startup = json.loads(result)
        except (ValueError, RecursionError):
            startup = None
        if not valid_startup(startup) or (startup[0] is None) != (environment is not None):
            status = result if result in {'missing', 'stale', 'changed', 'loader_override', 'malformed',
                'wrong_uid', 'wrong_run_mode', 'wrong_file_mode', 'unsafe_path', 'unavailable_path',
                'unsafe_file_type', 'unexpected_setting',
                'profile_conflict'} else 'unavailable'
            raise ValueError(f'Startup environment {status}. Run startup-env check as the source account.')
        if environment is None:
            startup_code, inputs = RETAINED_START, [*startup, device, inode]
        else:
            startup_code, inputs = EXPLICIT_START, [startup[1], device, inode]
    # Check the bundle's actual revision before publishing any permission to signal.
    revision = startup_probe('Bundle revision probe', [str(python), '-I', '-S', '-B', '-c',
        BOOTSTRAP + 'import main; from controller_guard import code_revision; print(code_revision())',
        str(bundle)], env={}, cwd='/', **credentials)
    args.revision = revision.decode('ascii', 'replace').strip()
    if not matches(args.revision, r'[a-f0-9]{16}'):
        raise ValueError('Bundle revision probe returned an invalid revision.')
    if STORE is not None:
        env['RSTATION_UPGRADE_STORE'] = str(STORE)
    deadline = time.monotonic() + args.wait
    with ExitStack() as stack:
        if adoption:
            def validate():
                probe = subprocess.run(
                    [str(python), '-I', '-S', '-B', '-c', BOOTSTRAP + ADOPTION_PROBE,
                     str(bundle), str(run), str(source['pid']), str(uid)], env={}, cwd='/',
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=20, **credentials)
                if probe.returncode or source_uid(source) != uid:
                    raise ValueError('Could not verify live wrappers and independent transport.')

            validate()
            signal_source, signal_guard, guardian = stack.enter_context(
                fence_for_adoption(run, source, uid, source_lock, validate))
        else:
            stack.enter_context(gpu_fence(bundle, python, run, credentials, deadline))
        record = issue(args, expected_run=run_id, expected_uid=uid, source_lock=source_lock, startup=startup)
        print(json.dumps(record), flush=True)
        if adoption:
            from common import save
            info = run.stat()
            save(run/'live-adoption.json', {'request': record['id']}, owner=(info.st_uid, info.st_gid))
            if (run/'STOP').exists():
                raise ValueError('Run stopped before adoption.')
            signal_guard(signal.SIGKILL)
            entry = ('import runpy; sys.argv.pop(1); '
                     'runpy.run_module("controller_guard", run_name="__main__")')
            guard_command = [str(python), '-I', '-S', '-B', '-c', BOOTSTRAP + startup_code + entry,
                             str(bundle), *inputs, '_guardian', str(run)]
            start_adoption_guardian(guard_command, env, credentials, run, guardian)
            if (run/'STOP').exists():
                raise ValueError('Run stopped before releasing the source controller.')
            signal_source(signal.SIGKILL)
        while live(record['source']):
            if (run/'STOP').exists() or time.monotonic() >= deadline:
                raise ValueError('Handoff ended before source exit.')
            with transaction(args.run) as (_, _, _, active):
                if not active or active['id'] != record['id']:
                    raise ValueError('Handoff was superseded.')
            time.sleep(.2)
        witness = stack.enter_context(tempfile.TemporaryFile(dir=STORE))
        startup_scope = stack.enter_context(ExitStack())
        with transaction(args.run) as (fd, name, identity, active):
            if (not active or active['id'] != record['id'] or identity != record['run']
                    or not launcher_live(active) or active['started'] is not None or (run/'STOP').exists()
                    or not same_controller_lock(run, source_lock)):
                raise ValueError('Handoff authorization changed.')
            read_start, write_start = os.pipe()
            with os.fdopen(read_start, 'rb') as start_signal:
                start = startup_scope.enter_context(os.fdopen(write_start, 'wb', buffering=0))
                # flock applies to open file descriptions, so reopen the
                # anonymous witness for the child instead of passing our fd.
                with open(f'/proc/self/fd/{witness.fileno()}', 'r+b') as child_witness:
                    command = [str(python), '-I', '-S', '-B', '-c',
                        BOOTSTRAP + WAIT_FOR_LAUNCH_RECORD.format(fd=start_signal.fileno())
                        + startup_code
                        + 'import runpy; runpy.run_module("main", run_name="__main__")',
                        str(bundle), *inputs, '_controller', str(run), '--keep-experiments',
                        '--upgrade-witness-fd', str(child_witness.fileno()), '--upgrade-revision', args.revision]
                    if adoption:
                        command.append('--adopt-live')
                    child, fail = startup_scope.enter_context(startup_child(command, checkpoint=True,
                        cancel_witness=witness, env=env, cwd='/', start_new_session=True,
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                        pass_fds=(child_witness.fileno(), start_signal.fileno()), **credentials))
            try:
                started = process_identity(child.pid)
            except ValueError:
                try:
                    status = child.wait(timeout=.2)
                except subprocess.TimeoutExpired:
                    raise ValueError('Replacement controller process identity is unavailable.') from None
                fail('Replacement controller', status)
            active['started'] = started
            write(fd, name, active)
        try:
            start.write(b'1')
        except BrokenPipeError:
            try:
                status = child.wait(timeout=.2)
            except subprocess.TimeoutExpired:
                raise ValueError('Replacement controller closed its launch pipe.') from None
            fail('Replacement controller', status)
        start.close()
        info = os.fstat(witness.fileno())
        wait_for_checkpoint(child, fail, 'Replacement controller', REPLACEMENT_TIMEOUT,
                            lambda: has_startup_lock(child.pid, info) and has_startup_lock(child.pid, source_lock),
                            cancel_witness=witness)
        startup_scope.close()
        guardian_command = [str(python), '-I', '-S', '-B', '-c',
            BOOTSTRAP + startup_code + GUARDIAN_START, str(bundle), *inputs]
        if not adoption:
            transfer_guardian(guardian_command, env, credentials, run, started, args.revision)
        return launched(args, record, started, ready=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    start = commands.add_parser('handoff')
    finish = commands.add_parser('archive')
    check = commands.add_parser('probe')
    check.add_argument('bundle', type=Path)
    check.add_argument('manifest', type=Path)
    for command in (start, finish):
        command.add_argument('run', type=Path)
        command.add_argument('--expect', required=command is finish, type=parse_id)
    for option in ('bundle', 'manifest'):
        start.add_argument('--' + option, type=Path, required=True)
    start.add_argument('--environment', type=Path, help='Protected legacy environment input.')
    start.add_argument('--pid', type=int, required=True)
    start.add_argument('--token', required=True)
    start.add_argument('--boot', required=True)
    start.add_argument('--adopt-live', action='store_true')
    start.add_argument('--wait', type=int, default=3600, metavar='SECONDS')
    try:
        args = parser.parse_args()
        if args.action == 'handoff' and not 1 <= args.wait <= 86400:
            raise ValueError('Handoff wait must be between 1 and 86400 seconds.')
        if args.action == 'probe':
            bundle, _ = probe(args.bundle)
            print(verified_manifest(bundle, args.manifest))
        else:
            print(json.dumps(handoff(args) if args.action == 'handoff' else issue(args)))
    except ValueError as exc:
        parser.exit(1, f'{exc}\n')
    except (OSError, RecursionError, IndexError, KeyError, subprocess.SubprocessError):
        parser.exit(1, 'Upgrade store, release or startup evidence unavailable.\n')


if __name__ == '__main__':
    main()
