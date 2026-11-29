"""Standalone stdlib issuer for reviewed Gemini pre-start claim evidence.

Install a reviewed copy in a root-controlled directory and run it with the
system interpreter in isolated mode. The controller imports the read side.
"""
import argparse
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import pwd
import re
import stat
import sys
import uuid

DIRECTORY = os.environ.get('RSTATION_GEMINI_FAILED_CLAIM_DIR')
OPERATION = 'refund_gemini_prestart_claims'
LIMIT = 16384
READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
HASH = re.compile(r'[0-9a-f]{64}')
NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,79}')


def integer(value, minimum=0, maximum=2**63-1):
    return type(value) is int and minimum <= value <= maximum


def canonical_uuid(value):
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except ValueError:
        return False


def digest(value):
    return isinstance(value, str) and HASH.fullmatch(value) is not None


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate field in failed-claim evidence.')
        result[key] = value
    return result


def decode(raw):
    return json.loads(raw, object_pairs_hook=unique_fields)


def valid_record(record):
    fields = {'operation', 'id', 'worker', 'workspace', 'uid', 'gid', 'sid', 'model',
              'claim', 'real_launch', 'store', 'state_sha256', 'console_sha256',
              'journal_sha256', 'base_sha256', 'pool_sha256', 'provider_revision',
              'control_revision', 'policy_sha256', 'route_id'}
    if not isinstance(record, dict) or record.keys() != fields:
        return False
    work, store = record['workspace'], record['store']
    if (not isinstance(work, dict) or work.keys() != {'path', 'device', 'inode'}
            or not isinstance(store, dict) or store.keys() != {'device', 'inode', 'size'}):
        return False
    path = work['path']
    return (
        record['operation'] == OPERATION and canonical_uuid(record['id'])
        and isinstance(record['worker'], str) and NAME.fullmatch(record['worker']) is not None
        and isinstance(path, str) and len(path) <= 4096 and path.startswith('/')
        and str(Path(path)) == path and Path(path).name == record['worker']
        and '..' not in Path(path).parts and not any(ord(char) < 32 for char in path)
        and integer(work['device']) and integer(work['inode'], 1)
        and integer(store['device']) and integer(store['inode'], 1) and integer(store['size'], 16)
        and integer(record['uid'], 1, 2**32-2) and integer(record['gid'], 1, 2**32-2)
        and canonical_uuid(record['sid'])
        and isinstance(record['model'], str) and 1 <= len(record['model']) <= 200
        and re.fullmatch(r'[^\s\x00-\x1f\x7f]+', record['model']) is not None
        and integer(record['claim'], 2) and integer(record['real_launch'], 1)
        and 1 <= record['claim'] - record['real_launch'] < 14
        and integer(record['provider_revision'], 1) and integer(record['control_revision'], 1)
        and all(digest(record[key]) for key in (
            'state_sha256', 'console_sha256', 'journal_sha256', 'base_sha256',
            'pool_sha256', 'policy_sha256', 'route_id'))
    )


@contextmanager
def trusted_directory(path):
    path = Path(path or '')
    if not path.is_absolute() or '..' in path.parts or path == Path('/'):
        raise ValueError('Configure an absolute RSTATION_GEMINI_FAILED_CLAIM_DIR.')
    with ExitStack() as stack:
        fd = None
        for part in path.parts:
            fd = os.open(part, READ | os.O_DIRECTORY, dir_fd=fd)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            if info.st_uid != 0 or info.st_mode & 0o022:
                raise ValueError('Untrusted permit directory.')
        yield fd


def read_at(directory, request_id):
    if not canonical_uuid(request_id):
        raise ValueError('Invalid permit ID.')
    fd = os.open(request_id + '.json', READ, dir_fd=directory)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                or stat.S_IMODE(info.st_mode) != 0o440 or info.st_size > LIMIT):
            raise ValueError('Untrusted failed-claim permit.')
        raw = stream.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise ValueError('Oversized failed-claim permit.')
    record = decode(raw)
    if (not valid_record(record) or record['id'] != request_id
            or record['gid'] != info.st_gid):
        raise ValueError('Invalid failed-claim permit.')
    return record


def load(request_id, *, directory=None):
    with trusted_directory(DIRECTORY if directory is None else directory) as fd:
        return read_at(fd, request_id)


def issue(record):
    if os.geteuid() != 0:
        raise ValueError('Failed-claim permit issuance requires root.')
    if not valid_record(record) or pwd.getpwuid(record['uid']).pw_gid != record['gid']:
        raise ValueError('Invalid reviewed evidence or controller group.')
    with trusted_directory(DIRECTORY) as directory:
        temp = '.permit-' + uuid.uuid4().hex
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
                     dir_fd=directory)
        try:
            with os.fdopen(fd, 'w') as stream:
                os.fchown(stream.fileno(), 0, record['gid'])
                os.fchmod(stream.fileno(), 0o440)
                json.dump(record, stream, indent=2)
                stream.write('\n')
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(temp, record['id'] + '.json', src_dir_fd=directory,
                        dst_dir_fd=directory, follow_symlinks=False)
            except FileExistsError:
                if read_at(directory, record['id']) != record:
                    raise ValueError('Permit ID already belongs to different evidence.') from None
            os.fsync(directory)
        finally:
            os.unlink(temp, dir_fd=directory)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('issue',))
    parser.add_argument('--attest-prestart', required=True, action='store_true',
                        help='Confirm independent review of this bounded pre-native failure range.')
    parser.parse_args()
    try:
        if os.geteuid() != 0 or not (sys.flags.isolated and sys.flags.no_site):
            raise ValueError()
        script = Path(__file__).absolute()
        with trusted_directory(script.parent) as parent:
            info = os.stat(script.name, dir_fd=parent, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                raise ValueError()
        raw = sys.stdin.buffer.read(LIMIT + 1)
        if len(raw) > LIMIT:
            raise ValueError()
        record = decode(raw)
        issue(record)
        print(record['id'])
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        raise SystemExit('Permit issuance rejected. Use root, an isolated system Python, a trusted script and reviewed evidence.') from None


if __name__ == '__main__':
    main()
