"""Private, run-bound launcher configuration for a same-account restart."""
import argparse
from contextlib import ExitStack, contextmanager
import ctypes
import errno
import json
import os
from pathlib import Path
import stat
import uuid

from native_auth import HOME_SETTINGS, NATIVE_ROUTE_NAMES, NATIVE_SECRET_INPUTS, memory_inputs


FILE = '.rstation-startup.env.json'
LIMIT = 256 * 1024
DIRECTORY = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
ROUTES = frozenset(
    family + '_' + backup + field
    for family in ('CODEX', 'CLAUDE', 'GEMINI')
    for backup in ('', 'BACKUP_')
    for field in ('API_KEY', 'BASE_URL', 'HTTP_PROXY', 'HTTPS_PROXY')
)
SERVICE_AUTH_SETTINGS = frozenset('''
    HF_TOKEN HUGGING_FACE_HUB_TOKEN HUGGINGFACE_HUB_TOKEN WANDB_API_KEY
    AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN AWS_SECURITY_TOKEN
    AZURE_CLIENT_SECRET AZURE_CLIENT_CERTIFICATE_PASSWORD
    AZURE_STORAGE_KEY AZURE_STORAGE_SAS_TOKEN AZURE_STORAGE_CONNECTION_STRING
    GOOGLE_OAUTH_ACCESS_TOKEN GOOGLE_CREDENTIALS CLOUDSDK_AUTH_ACCESS_TOKEN
'''.split())
SETTINGS = frozenset('''
    HOME USER LOGNAME SHELL PATH LANG LANGUAGE TZ TERM COLORTERM TMP TEMP
    XDG_CONFIG_HOME XDG_DATA_HOME XDG_CACHE_HOME XDG_STATE_HOME XDG_RUNTIME_DIR TMPDIR
    VIRTUAL_ENV CONDA_PREFIX CONDA_DEFAULT_ENV CONDA_BIN_PATH STATION_PYTHON_EXECUTABLE
    CODEX_BIN_PATH CLAUDE_BIN_PATH ANTIGRAVITY_BIN_PATH CODEX_HOME CLAUDE_CONFIG_DIR GEMINI_CLI_HOME
    RSTATION_AGENT_DATA RSTATION_MANAGED_ENVIRONMENT
    SSL_CERT_FILE SSL_CERT_DIR REQUESTS_CA_BUNDLE CURL_CA_BUNDLE NODE_EXTRA_CA_CERTS
    HTTP_PROXY HTTPS_PROXY ALL_PROXY NO_PROXY http_proxy https_proxy all_proxy no_proxy
    SSH_AUTH_SOCK SSH_AGENT_PID SSH_ASKPASS SSH_ASKPASS_REQUIRE GIT_SSH GIT_SSH_COMMAND
    GIT_CONFIG_GLOBAL GIT_CONFIG_SYSTEM GIT_CONFIG_NOSYSTEM GIT_SSL_CAINFO
    CUDA_HOME CUDA_PATH CUDACXX CUDAHOSTCXX CUDNN_PATH CUDNN_ROOT
    CPATH C_INCLUDE_PATH CPLUS_INCLUDE_PATH LIBRARY_PATH PKG_CONFIG_PATH CMAKE_PREFIX_PATH
    CMAKE_BUILD_PARALLEL_LEVEL CC CXX FC MAKEFLAGS MAX_JOBS
    HF_HOME HF_HUB_CACHE HUGGINGFACE_HUB_CACHE HF_DATASETS_CACHE HF_MODULES_CACHE
    HF_TOKEN_PATH HF_ENDPOINT HF_HUB_OFFLINE HF_DATASETS_OFFLINE HF_HUB_DISABLE_TELEMETRY
    TRANSFORMERS_CACHE TRANSFORMERS_OFFLINE TORCH_HOME TORCH_EXTENSIONS_DIR
    TRITON_CACHE_DIR TRITON_HOME TORCHINDUCTOR_CACHE_DIR
    UV_CACHE_DIR UV_OFFLINE UV_NO_INDEX UV_LINK_MODE PIP_CACHE_DIR PIP_CONFIG_FILE PIP_NO_INDEX
    WANDB_DIR WANDB_CACHE_DIR WANDB_CONFIG_DIR WANDB_DATA_DIR WANDB_ARTIFACT_DIR WANDB_MODE
    OMP_NUM_THREADS OPENBLAS_NUM_THREADS MKL_NUM_THREADS TOKENIZERS_PARALLELISM
    GLOO_SOCKET_IFNAME UCX_NET_DEVICES SLURM_CONF
    AWS_CONFIG_FILE AWS_SHARED_CREDENTIALS_FILE AWS_PROFILE AWS_DEFAULT_PROFILE
    AWS_ROLE_ARN AWS_ROLE_SESSION_NAME AWS_WEB_IDENTITY_TOKEN_FILE
    AZURE_CLIENT_ID AZURE_TENANT_ID AZURE_CLIENT_CERTIFICATE_PATH
    AZURE_CLIENT_SEND_CERTIFICATE_CHAIN AZURE_FEDERATED_TOKEN_FILE AZURE_AUTHORITY_HOST
    AZURE_STORAGE_ACCOUNT
    GOOGLE_APPLICATION_CREDENTIALS GOOGLE_CLOUD_PROJECT GCLOUD_PROJECT GOOGLE_CLOUD_QUOTA_PROJECT
    CLOUDSDK_AUTH_ACCESS_TOKEN_FILE CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE
    NETRC KRB5_CONFIG KRB5CCNAME
    DISABLE_TELEMETRY DISABLE_ERROR_REPORTING DISABLE_NON_ESSENTIAL_MODEL_CALLS
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC
'''.split()) | SERVICE_AUTH_SETTINGS | HOME_SETTINGS | {'RSTATION_WORKER_' + key for key in ROUTES}
OPERATIONAL_PREFIXES = ('LC_', 'CUDA_', 'NVIDIA_', 'NCCL_', 'TORCH_NCCL_', 'HIP_', 'ROCR_', 'HSA_')
LOADER_PREFIXES = ('LD_', 'DYLD_', 'PYTHON', 'BASH_FUNC_')
LOADER_NAMES = {'BASH_ENV', 'ENV', 'NODE_OPTIONS', 'PERL5OPT', 'RUBYOPT', 'GCONV_PATH', 'GLIBC_TUNABLES'}


class EnvironmentError(ValueError):
    def __init__(self, status, info=None):
        self.status = status
        self.info = info
        super().__init__(f'Startup environment {status}. Run startup-env check. '
                         'For a missing file, backfill the approved profile as the runtime account.')


def startup_settings(values):
    """Select launcher inputs and normalize the supported short route names."""
    if any(not key or '=' in key or '\0' in key or not isinstance(value, str) or '\0' in value
           for key, value in values.items()):
        raise EnvironmentError('malformed')
    selected = {
        key: value for key, value in values.items()
        if key in SETTINGS or key.startswith(OPERATIONAL_PREFIXES)
        and not any(token in key.upper() for token in ('TOKEN', 'SECRET', 'PASSWORD', 'API_KEY', 'ACCESS_KEY'))
    }
    # Preserve legacy same-UID settings so protected startup can validate them.
    selected.update({key: value for key, value in values.items()
                     if bootstrap_override(key) and not key.startswith('BASH_FUNC_')
                     and not any(token in key.upper() for token in ('TOKEN', 'SECRET', 'PASSWORD', 'API_KEY', 'ACCESS_KEY'))})
    for key in ROUTES.intersection(values) - NATIVE_ROUTE_NAMES:
        canonical = 'RSTATION_WORKER_' + key
        if canonical in selected and selected[canonical] != values[key]:
            raise EnvironmentError('conflict')
        selected[canonical] = values[key]
    try:
        for key, value in selected.items():
            os.fsencode(key)
            os.fsencode(value)
    except UnicodeError:
        raise EnvironmentError('malformed') from None
    return selected


def from_shell(values):
    return {**startup_settings(values), **memory_inputs(values)}


def bootstrap_override(key):
    return key.upper().startswith(LOADER_PREFIXES) or key.upper() in LOADER_NAMES


def retained_bootstrap_override(key):
    # Protected handoff reads this value after exec under the run account.
    return key != 'LD_LIBRARY_PATH' and bootstrap_override(key)


def _path(path):
    path = Path(path).absolute()
    if '..' in path.parts or path.anchor != '/':
        raise EnvironmentError('unsafe_path')
    return path


@contextmanager
def _directory_chain(path):
    with ExitStack() as stack:
        fd = os.open('/', DIRECTORY)
        stack.callback(os.close, fd)
        info = os.fstat(fd)
        chain = [(info.st_dev, info.st_ino)]
        for name in path.parts[1:]:
            try:
                fd = os.open(name, DIRECTORY, dir_fd=fd)
            except OSError as exc:
                status = 'unsafe_path' if exc.errno in (errno.ELOOP, errno.ENOTDIR) else 'unavailable_path'
                raise EnvironmentError(status) from None
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            chain.append((info.st_dev, info.st_ino))
        yield fd, info, chain


@contextmanager
def _directory(path, uid, *, private=False):
    # Ancestors can be managed by another account. The private run inode and
    # file bind the data to the runtime UID. Rewalk while the first chain is pinned.
    path = _path(path)
    with _directory_chain(path) as (fd, info, chain):
        if private and info.st_uid != uid:
            raise EnvironmentError('wrong_uid', info)
        if private and stat.S_IMODE(info.st_mode) != 0o700:
            raise EnvironmentError('wrong_run_mode', info)
        yield fd, [str(path), info.st_dev, info.st_ino]
        try:
            with _directory_chain(path) as (_, current, current_chain):
                if (current_chain != chain or current.st_uid != info.st_uid
                        or stat.S_IMODE(current.st_mode) != stat.S_IMODE(info.st_mode)):
                    raise EnvironmentError('changed', info)
        except (OSError, EnvironmentError):
            raise EnvironmentError('changed', info) from None


def _stamp(info):
    return ':'.join(str(value) for value in
                    (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _read(fd, name, uid, *, expected=None, modes=(0o600,)):
    try:
        handle = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
    except FileNotFoundError:
        raise EnvironmentError('missing') from None
    try:
        info = os.fstat(handle)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise EnvironmentError('unsafe_file_type', info)
        if info.st_uid != uid:
            raise EnvironmentError('wrong_uid', info)
        if stat.S_IMODE(info.st_mode) not in modes:
            raise EnvironmentError('wrong_file_mode', info)
        stamp = _stamp(info)
        if expected is not None and stamp != expected:
            raise EnvironmentError('changed', info)
        # Reopen the pinned regular inode. A FIFO, device or swapped pathname
        # is never opened for data.
        with open(f'/proc/self/fd/{handle}', 'rb') as stream:
            data = stream.read(LIMIT + 1)
        named = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if stamp != _stamp(os.fstat(handle)) or stamp != _stamp(named):
            raise EnvironmentError('changed', info)
        try:
            if len(data) > LIMIT:
                raise ValueError
            document = json.loads(data, object_pairs_hook=_object)
        except (ValueError, RecursionError):
            raise EnvironmentError('malformed', info) from None
        if type(document) is not dict:
            raise EnvironmentError('malformed', info)
        return document, info
    except FileNotFoundError:
        raise EnvironmentError('changed') from None
    except OSError:
        raise EnvironmentError('unavailable') from None
    finally:
        os.close(handle)


def _load(fd, identity, uid, expected=None):
    document, info = _read(fd, FILE, uid, expected=expected)
    if document.keys() != {'version', 'run', 'uid', 'environment'} or type(document['version']) is not int:
        raise EnvironmentError('malformed', info)
    if (document['version'] != 1 or type(document['uid']) is not int or document['uid'] != uid
            or document['run'] != identity):
        raise EnvironmentError('stale', info)
    values = document['environment']
    if type(values) is not dict:
        raise EnvironmentError('malformed', info)
    try:
        selected = startup_settings(values)
    except EnvironmentError as exc:
        raise EnvironmentError(exc.status, info) from None
    if selected.keys() != values.keys():
        raise EnvironmentError('unexpected_setting', info)
    return selected, info


def load(run, *, uid=None, expected=None, expected_run=None, protected=False):
    uid = os.geteuid() if uid is None else uid
    if uid != os.geteuid():
        raise EnvironmentError('wrong_uid')
    with _directory(run, uid, private=True) as (fd, identity):
        if expected_run is not None and identity != expected_run:
            raise EnvironmentError('stale')
        values, info = _load(fd, identity, uid, expected)
        if protected and any(map(retained_bootstrap_override, values)):
            raise EnvironmentError('loader_override', info)
    return values, _stamp(info)


def _protected_config(fd, uid, expected):
    return _read(fd, 'run.json', uid, expected=expected, modes=(0o600, 0o640, 0o644))


def check_protected_config(run, identity, expected):
    uid = os.geteuid()
    with _directory(run, uid) as (fd, actual):
        if actual != identity or os.fstat(fd).st_uid != uid:
            raise EnvironmentError('stale')
        _protected_config(fd, uid, expected)


def protected_profile(run, identity, expected=None, *, explicit=None):
    """Validate the run and profile from an already-started, account-owned interpreter."""
    uid = os.geteuid()
    with _directory(run, uid, private=explicit is None) as (fd, actual):
        if actual != identity or os.fstat(fd).st_uid != uid:
            raise EnvironmentError('stale')
        if explicit is None:
            values, env_info = _load(fd, actual, uid, expected[0] if expected else None)
            env_stamp = _stamp(env_info)
        else:
            values, env_stamp = explicit, None
        blocked = retained_bootstrap_override if explicit is None else bootstrap_override
        if any(map(blocked, values)):
            raise EnvironmentError('loader_override')
        config, config_info = _protected_config(fd, uid, expected[1] if expected else None)
        # Providers come from providers.env at each launch; only check the CLIs exist.
        # Provider settings already in a retained file are kept as written, so a private
        # launcher copy that still reads them can hand off and be handed back to.
        from recovery import executable
        try:
            for kind in {worker['kind'] for worker in config['workers']}:
                executable(kind, values)
        except (OSError, ValueError, KeyError, TypeError):
            raise EnvironmentError('profile_conflict') from None
        for name, stamp in ((FILE, env_stamp), ('run.json', _stamp(config_info))):
            if stamp is not None and _stamp(os.stat(name, dir_fd=fd, follow_symlinks=False)) != stamp:
                raise EnvironmentError('changed')
    return values, [env_stamp, _stamp(config_info)]


def check(run, *, protected=False):
    uid = os.geteuid()
    row = dict(path=str(Path(run).absolute() / FILE), uid=None, mode=None)
    if uid == 0:
        return dict(row, status='root_runtime_exempt')
    info = None
    try:
        with _directory(run, uid, private=True) as (fd, identity):
            values, info = _load(fd, identity, uid)
        status = 'loader_override' if protected and any(map(retained_bootstrap_override, values)) else 'ready'
    except EnvironmentError as exc:
        status, info = exc.status, exc.info
    except OSError:
        status = 'unavailable'
    if info is not None:
        row.update(uid=info.st_uid, mode=f'{stat.S_IMODE(info.st_mode):04o}')
    return dict(row, status=status)


def _publish(fd, data):
    name = FILE + '.' + uuid.uuid4().hex
    handle = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
    try:
        with os.fdopen(handle, 'wb') as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        rename = ctypes.CDLL(None, use_errno=True).renameat2
        result = rename(fd, name.encode(), fd, FILE.encode(), 1)  # RENAME_NOREPLACE
        if result != 0:
            error = ctypes.get_errno()
            if error == errno.EEXIST:
                return False
            raise OSError(error, os.strerror(error))
        directory = os.open('.', os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        return True
    finally:
        try:
            os.unlink(name, dir_fd=fd)
        except FileNotFoundError:
            pass


def retain(run, values):
    uid = os.geteuid()
    if uid == 0:
        raise EnvironmentError('root_runtime_exempt')
    native_inputs = memory_inputs(values)
    values = startup_settings({key: value for key, value in values.items()
                               if key not in NATIVE_SECRET_INPUTS})
    with _directory(run, uid, private=True) as (fd, identity):
        data = json.dumps(dict(version=1, run=identity, uid=uid, environment=values)).encode()
        if len(data) > LIMIT:
            raise EnvironmentError('malformed')
        try:
            existing, info = _load(fd, identity, uid)
        except EnvironmentError as exc:
            if exc.status != 'missing':
                raise
            if _publish(fd, data):
                return {**values, **native_inputs}
            existing, info = _load(fd, identity, uid)
        if existing != values:
            raise EnvironmentError('conflict', info)
        return {**existing, **native_inputs}


def require_runtime_account(run):
    uid = os.geteuid()
    if uid != 0 and Path(run).stat().st_uid != uid:
        raise EnvironmentError('wrong_uid')


def runtime(run, fallback):
    if os.geteuid() == 0:
        return fallback()
    return {**load(run)[0], **memory_inputs(fallback())}


def guardian_runtime(run, inherited):
    """Read the account's profile, or reuse the guardian's inherited settings."""
    try:
        return runtime(run, lambda: inherited)
    except EnvironmentError as exc:
        if exc.status != 'missing' or not inherited:
            raise
        # load() only reports missing after checking the run owner and mode.
        require_runtime_account(run)
        return inherited


def operator_cli(argv):
    parser = argparse.ArgumentParser(prog='agents startup-env')
    sub = parser.add_subparsers(dest='action', required=True)
    check_parser = sub.add_parser('check')
    check_parser.add_argument('run', type=Path)
    check_parser.add_argument('--protected', action='store_true')
    backfill = sub.add_parser('backfill')
    backfill.add_argument('run', type=Path)
    backfill.add_argument('--from-file', type=Path, required=True)
    args = parser.parse_args(argv)
    if args.action == 'backfill':
        uid = os.geteuid()
        if not uid:
            raise EnvironmentError('root_runtime_exempt')
        source = args.from_file
        with _directory(source.parent, uid) as (fd, _):
            values, _ = _read(fd, source.name, uid)
        retain(args.run, values)
    row = check(args.run, protected=getattr(args, 'protected', False))
    print(json.dumps(row))
    return row['status'] == 'ready'
