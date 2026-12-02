"""Reattach a controller to a native session whose wrapper owns its I/O."""

import json
import os
import re
from ipaddress import ip_address
from pathlib import Path
import socket
import subprocess
import time
from urllib.parse import urlsplit

from common import alive, read
from controller_upgrade import boot_id, source_uid
from live_watchdog import group_has_work, process
from station.workers.job_manager import CliJobSession


def uid(pid, token):
    return source_uid(dict(pid=pid, token=token, boot=boot_id()))


def journal_state(path, kind, name):
    from gemini_failover import conversation_ids
    from recovery import ResearchManager
    from types import SimpleNamespace

    identities = set()
    observer = SimpleNamespace(pending_tools={})
    offset = 0
    with path.open() as stream:
        while line := stream.readline():
            if not line.endswith('\n'):
                break
            offset = stream.tell()
            event = json.loads(line)
            if not isinstance(event, dict):
                continue
            if event.get('type') == 'turn.completed':
                observer.pending_tools.clear()
            ResearchManager._record_pending_tools(observer, name, event, kind)
            if kind == 'gemini':
                identities.update(conversation_ids(event))
            elif kind == 'codex' and event.get('type') == 'thread.started':
                identities.add(event.get('thread_id'))
            elif kind == 'claude' and event.get('session_id'):
                identities.add(event['session_id'])
    return identities, offset, observer.pending_tools.get(name, set())


class AdoptedWrapper:
    def __init__(self, wrapper, native, directory):
        self.pid, self.token = wrapper
        self.directory = directory
        self.offset = None
        self.pending = set()
        self.native = native
        self.returncode = None

    def poll(self):
        if self.returncode is not None:
            return self.returncode
        if (alive(self.pid, self.token) or alive(*self.native)
                or group_has_work(self.pid, set())):
            return None
        receipt = read(self.directory/'wrapper.json', {})
        if (receipt.get('pid'), receipt.get('token')) == (self.pid, self.token):
            code = receipt.get('returncode')
            self.returncode = code if type(code) is int else -1
        else:
            self.returncode = -1
        return self.returncode

    def wait(self, timeout):
        deadline = time.monotonic() + timeout
        while self.poll() is None:
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired('adopted wrapper', timeout)
            time.sleep(.05)
        return self.returncode

    def signal(self, sig):
        from controller_guard import controller_signals
        with controller_signals(self.pid, self.token) as send:
            send(sig)


def adopt_session(run, worker, *, parent=None):
    from controller_guard import native_child

    kind = worker['kind']
    work = (run / worker['name']).resolve()
    folder = work / '.runtime'
    try:
        state = read(folder / 'state.json', {})
        sid, launch = state.get('token'), state.get('launches')
        wrapper_key = state.get('pid'), state.get('pid_token')
        if (not isinstance(sid, str) or not sid or type(launch) is not int or launch < 1
                or state.get('status') != 'running' or state.get('blocked_reason')
                or state.get('session_unavailable') or not alive(*wrapper_key)):
            return None
        pid, token = wrapper_key
        directory = folder / f'launch_{launch:06d}'
        journal = directory / 'transcript.jsonl'
        prompt = directory / 'prompt.txt'
        stderr = directory / 'stderr.txt'
        wrapper = process(pid)
        native_record = read(folder / 'live_input.json', {})
        native_key = native_record.get('pid'), native_record.get('token')
        if native_record.get('backend') != kind or not alive(*native_key):
            return None
        native = process(native_key[0])
        owner = work.stat().st_uid
        proc = Path('/proc') / str(pid)
        argv = [os.fsdecode(part) for part in proc.joinpath('cmdline').read_bytes().split(b'\0')[:-1]]
        if (wrapper['group'] != pid or wrapper['start'] != token
                or parent is not None and wrapper['parent'] != parent
                or native['parent'] != pid or native['group'] != pid
                or native['start'] != native_key[1] or not native_child(native)
                or uid(*wrapper_key) != owner or uid(*native_key) != owner
                or len(argv) < 13 or Path(argv[1]).name != 'live_cli.py'
                or argv[2:8] != ['--kind', kind, '--workspace', str(work), '--prompt-file', str(prompt)]
                or argv[8] != '--model' or argv[10] != '--conversation'
                or argv[11] not in ('', sid) or argv[12] != '--'
                or proc.joinpath('cwd').resolve(strict=True) != work
                or not proc.joinpath('fd/1').samefile(journal)
                or not proc.joinpath('fd/2').samefile(stderr)
                or read(folder / 'live_input.json', {}) != native_record
                or not alive(*wrapper_key) or not alive(*native_key)):
            return None
        identities, offset, pending = journal_state(journal, kind, worker['name'])
        if identities != {sid} or not alive(*wrapper_key) or not alive(*native_key):
            return None
    except (OSError, ValueError, KeyError, TypeError):
        return None
    adopted = AdoptedWrapper(wrapper_key, native_key, directory)
    adopted.offset = offset
    adopted.pending = pending
    return CliJobSession(session_id=directory.name, run_dir=str(directory), backend=kind,
                         transcript_format='jsonl', process=adopted,
                         transcript_handle=None, stderr_handle=None, prompt_path=str(prompt), command=[],
                         transcript_path=str(journal), stderr_path=str(stderr),
                         last_message_path=None, last_transcript_growth_timestamp=time.time())


def discover(run, config, *, parent=None):
    """Return verified sessions, or defer if any recorded launch is ambiguous."""
    adopted = {}
    for worker in config['workers']:
        name = worker['name']
        folder = run / name / '.runtime'
        state = read(folder / 'state.json', {})
        native = read(folder / 'live_input.json', {})
        if not (alive(state.get('pid'), state.get('pid_token'))
                or alive(native.get('pid'), native.get('token'))):
            group = state.get('last_process_group') or state.get('pid')
            if group and group_has_work(group, set()):
                return None
            continue
        session = adopt_session(run, worker, parent=parent)
        if session is None:
            return None
        adopted[name] = session
    return adopted


def endpoints(pid):
    proc = Path('/proc') / str(pid)
    for entry in (proc/'environ').read_bytes().split(b'\0'):
        key, _, value = entry.partition(b'=')
        key = key.upper()
        if value and key == b'RSTATION_WRAPPER_PROXY':
            settings = json.loads(value)
            if not isinstance(settings, dict) or not isinstance(settings.get('host_proxies'), dict):
                raise ValueError('Invalid wrapper proxy settings.')
            for proxy in (settings.get('model_proxy'), settings.get('research_proxy'),
                          *settings['host_proxies'].values()):
                if proxy:
                    if not isinstance(proxy, str):
                        raise ValueError('Invalid wrapper proxy endpoint.')
                    yield proxy
        elif value and key != b'NO_PROXY' and key.endswith((b'_PROXY', b'_BASE_URL')):
            yield value.decode()
    for part in (proc/'cmdline').read_bytes().split(b'\0'):
        match = re.match(rb'(?:[\w.-]*\.)?(?:openai_)?base_url=["\']?(https?://[^"\']+)', part)
        if match:
            yield match[1].decode()


def fd_links(pid):
    paths = (Path('/proc') / str(pid) / 'fd').iterdir()
    result = set()
    for fd in paths:
        try:
            result.add(os.readlink(fd))
        except FileNotFoundError:
            continue
    return result


def listeners(pid, port, address):
    network = Path('/proc') / str(pid) / 'net'
    result = set()
    for filename, family in (('tcp', socket.AF_INET), ('tcp6', socket.AF_INET6)):
        for row in (network/filename).read_text().splitlines()[1:]:
            fields = row.split()
            host, remote_port = fields[1].split(':')
            if fields[3] != '0A' or int(remote_port, 16) != port:
                continue
            raw = bytes.fromhex(host)
            packed = b''.join(int.from_bytes(raw[i:i+4], 'little').to_bytes(4, 'big')
                              for i in range(0, len(raw), 4))
            bound = ip_address(socket.inet_ntop(family, packed))
            bound = getattr(bound, 'ipv4_mapped', None) or bound
            if address is None or bound == address or bound.is_unspecified:
                result.add(f'socket:[{fields[9]}]')
    return result


def transport_survives(pid, surviving_listener=None):
    for endpoint in endpoints(pid):
        url = urlsplit(endpoint)
        name = url.hostname
        if not name or url.scheme not in {'http', 'https', 'socks', 'socks4', 'socks5', 'socks5h'}:
            return False
        try:
            address = ip_address(name)
            address = getattr(address, 'ipv4_mapped', None) or address
        except ValueError:
            if name.lower().rstrip('.') not in {'localhost', 'localhost.localdomain'}:
                continue
            address = None
        if address is not None and address.is_unspecified:
            return False
        bound = listeners(pid, url.port or (443 if url.scheme == 'https' else 80), address)
        if not bound and address is not None and not address.is_loopback:
            continue
        if not bound or surviving_listener is None or not bound <= fd_links(surviving_listener):
            return False
    return True


def independent_transport(session):
    """A local bridge may survive when the verified wrapper owns its listener."""
    wrapper = session.process.pid
    try:
        return transport_survives(wrapper) and transport_survives(session.process.native[0], wrapper)
    except (OSError, ValueError, IndexError):
        return False
