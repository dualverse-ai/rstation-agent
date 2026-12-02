"""Best-effort host-local evidence of completed worker turns."""
import json
import math
import os
import re
import stat
import tempfile


PROVIDER_SET = re.compile(r'[A-Za-z0-9_]{1,40}(?:,[A-Za-z0-9_]{1,40})*')
RECORD_LIMIT = 65536


def _read(path, owner):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != owner or info.st_mode & 0o022:
                return {}
            raw = stream.read(RECORD_LIMIT + 1)
        if len(raw) > RECORD_LIMIT:
            return {}
        rows = json.loads(raw)
        if not isinstance(rows, dict):
            return {}
        return {pool: at for pool, at in rows.items()
                if PROVIDER_SET.fullmatch(pool) and type(at) in (int, float)
                and 0 < at < 1e12 and math.isfinite(at)}
    except (OSError, ValueError, RecursionError):
        return {}


def record(run, pool, now, max_age):
    folder = run.parent / '.route-success'
    path = folder / (run.name + '.json')
    try:
        if folder.is_symlink():
            return
        rows = {key: at for key, at in _read(path, os.geteuid()).items() if now-max_age <= at <= now}
        rows[pool] = now
        fd, temporary = tempfile.mkstemp(prefix='.success-', dir=folder)
        try:
            with os.fdopen(fd, 'w') as stream:
                json.dump(rows, stream)
                stream.flush()
                os.fchmod(stream.fileno(), 0o644)
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    except OSError:
        pass


def recent_peer(run, pool, now, max_age):
    folder = run.parent / '.route-success'
    try:
        if folder.is_symlink():
            return False
        for path in folder.glob('*.json'):
            if path.stem == run.name or path.name.startswith('.'):
                continue
            try:
                roster = (run.parent / path.stem).lstat()
            except OSError:
                continue
            if not stat.S_ISDIR(roster.st_mode):
                continue
            at = _read(path, roster.st_uid).get(pool)
            if at is not None and now-max_age <= at <= now:
                return True
        return False
    except OSError:
        return False
