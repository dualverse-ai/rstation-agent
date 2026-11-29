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
import stat
import subprocess
import tempfile
import time
import uuid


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
sys.path[:0] = [str(bundle), str(site)]
"""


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
    if (type(record) is not dict or record.keys() != {
            'id', 'run', 'release', 'revision', 'source', 'observed', 'started', 'launcher', 'expires'}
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


def issue(args):
    with transaction(args.run) as (fd, name, identity, record):
        if (record['id'] if record else None) != args.expect:
            raise ValueError('Current request changed. Verify the current record.')
        if args.action == 'archive':
            if not record['observed'] or not at_target(record['observed'], record):
                raise ValueError('Exact loaded target evidence is required for completion.')
            archive(fd, name, record, 'completed')
            return dict(record, live_at_archive=live(record['observed']))

        source = process_identity(args.pid, args.token, args.boot)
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
    if not python.is_file() or not os.access(python, os.X_OK) or not (bundle/'main.py').is_file():
        raise ValueError('Bundle requires main.py and a protected .venv/bin/python.')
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


def verified_manifest(bundle, manifest):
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
    if not {'main.py', 'controller_guard.py', 'controller_upgrade.py'} <= names:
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


def handoff(args):
    if os.geteuid() != OWNER:
        raise ValueError('Controller upgrade issuance requires root.')
    bundle, python = probe(args.bundle)
    args.release = verified_manifest(bundle, args.manifest)
    secret = checked_path(args.environment)
    if stat.S_IMODE(secret.stat().st_mode) != 0o600:
        raise ValueError('The private environment file must have mode 0600.')
    env = json.loads(secret.read_text())
    if type(env) is not dict or any(not isinstance(v, str) for v in env.values()):
        raise ValueError('Invalid private environment.')
    if any(key.startswith(('LD_', 'DYLD_', 'PYTHON', 'BASH_ENV', 'ENV')) for key in env):
        raise ValueError('Startup environment contains loader or interpreter overrides.')
    if STORE is not None:
        env['RSTATION_UPGRADE_STORE'] = str(STORE)
    run = Path(run_identity(args.run)[0])
    source = process_identity(args.pid, args.token, args.boot)
    uid = source_uid(source)
    if run.stat().st_uid != uid:
        raise ValueError('The source must run as the non-root owner of the run directory.')
    source_lock = (run/'controller.lock').lstat()
    if not stat.S_ISREG(source_lock.st_mode) or not has_startup_lock(args.pid, source_lock):
        raise ValueError('The source does not hold this run\'s controller lock.')
    credentials = controller_credentials(uid)
    # Check the bundle's actual revision before publishing any permission to signal.
    revision = subprocess.check_output([str(python), '-I', '-S', '-B', '-c',
        BOOTSTRAP + 'import main; from controller_guard import code_revision; print(code_revision())',
        str(bundle)], env={}, cwd='/', stderr=subprocess.DEVNULL, timeout=20, **credentials)
    args.revision = revision.decode('ascii').strip()
    if source_uid(source) != uid or not has_startup_lock(args.pid, source_lock):
        raise ValueError('Source credentials or controller lock changed during preflight.')
    record = issue(args)
    print(json.dumps(record), flush=True)
    deadline = time.monotonic() + args.wait
    while live(record['source']):
        if (run/'STOP').exists() or time.monotonic() >= deadline:
            raise ValueError('Handoff ended before source exit.')
        with transaction(args.run) as (_, _, _, active):
            if not active or active['id'] != record['id']:
                raise ValueError('Handoff was superseded.')
        time.sleep(.2)
    with tempfile.TemporaryFile(dir=STORE) as witness:
        with transaction(args.run) as (fd, name, identity, active):
            if (not active or active['id'] != record['id'] or identity != record['run']
                    or not launcher_live(active) or active['started'] is not None or (run/'STOP').exists()):
                raise ValueError('Handoff authorization changed.')
            child = subprocess.Popen([str(python), '-I', '-S', '-B', '-c',
                BOOTSTRAP + 'import runpy; runpy.run_module("main", run_name="__main__")',
                str(bundle), '_controller', str(run), '--keep-experiments',
                '--upgrade-witness-fd', str(witness.fileno()), '--upgrade-revision', args.revision],
                env=env, cwd='/', start_new_session=True, stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, pass_fds=(witness.fileno(),),
                **credentials)
            started = process_identity(child.pid)
            active['started'] = started
            write(fd, name, active)
        deadline = time.monotonic() + 110
        info = os.fstat(witness.fileno())
        while child.poll() is None and time.monotonic() < deadline:
            if has_startup_lock(child.pid, info) and has_startup_lock(child.pid, source_lock):
                return launched(args, record, started, ready=True)
            time.sleep(.2)
        raise ValueError('Replacement did not reach the verified startup checkpoint.')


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
    for option in ('bundle', 'manifest', 'environment'):
        start.add_argument('--' + option, type=Path, required=True)
    start.add_argument('--pid', type=int, required=True)
    start.add_argument('--token', required=True)
    start.add_argument('--boot', required=True)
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
