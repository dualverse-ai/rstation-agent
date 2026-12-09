"""Opt-in, per-launch SSE compatibility for the native Gemini client.

This is an explicit loopback API endpoint, not a CONNECT/TLS interceptor.
Upstream HTTPS uses the normal certificate verification and selected route.
"""
from contextlib import contextmanager
from http.client import HTTPException
import http.server
import json
import re
import secrets
import threading
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from antigravity import NEON_XHIGH


def neon_xhigh_request(path, body, *, repair_tool_results=False):
    """Restore native XHIGH on Neon generation requests with a capacity override."""
    if not re.fullmatch(r'/v1(?:beta)?/models/gemini-4-neon:(?:streamGenerateContent|generateContent)',
                        urlsplit(path).path):
        return body
    try:
        request = json.loads(body)
    except (ValueError, UnicodeError):
        return body
    if not isinstance(request, dict):
        return body
    generation = request.get('generationConfig')
    if not isinstance(generation, dict):
        return body
    thinking = generation.get('thinkingConfig')
    if not isinstance(thinking, dict):
        return body
    thinking.pop('thinkingBudget', None)
    thinking['thinkingLevel'] = 'XHIGH'
    # Keep escaped lone surrogates intact when rewriting tool output.
    return json.dumps(request, ensure_ascii=False).encode(errors='backslashreplace' if repair_tool_results else 'strict')


class SSEComments:
    """Remove SSE comment lines, normalize CR/LF, preserve all other fields."""
    def __init__(self):
        self.pending = b''
        self.event = False

    def feed(self, chunk, *, final=False):
        self.pending += chunk
        output = bytearray()
        while True:
            match = re.search(b'[\r\n]', self.pending)
            if match is None:
                break
            pos = match.start()
            if self.pending[pos:] == b'\r' and not final:
                break  # CRLF can straddle network reads.
            width = 2 if self.pending[pos:pos + 2] == b'\r\n' else 1
            line, self.pending = self.pending[:pos], self.pending[pos + width:]
            if line.startswith(b':'):
                continue
            if line:
                self.event = True
                output.extend(line + b'\n')
            elif self.event:
                output.extend(b'\n')
                self.event = False
        if final and self.pending:
            # Do not turn a truncated upstream event into a complete one.
            if not self.pending.startswith(b':'):
                output.extend(self.pending)
            self.pending = b''
        return bytes(output)


def inline_image_part(part):
    if not isinstance(part, dict) or set(part) != {'inlineData'}:
        return False
    image = part['inlineData']
    if not isinstance(image, dict) or set(image) != {'data', 'mimeType'}:
        return False
    mime, data = image['mimeType'], image['data']
    return (isinstance(mime, str) and re.fullmatch(r'image/[a-zA-Z0-9][a-zA-Z0-9.+-]*', mime)
            and isinstance(data, str) and len(data) % 4 == 0
            and re.fullmatch(r'[A-Za-z0-9+/]+={0,2}', data) is not None)


def has_part_reference(response):
    pending = [response]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            if '$ref' in value:
                return True
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    return False


def tool_result_roles(body):
    """Adapt native tool-result roles and parts to HAPI's Gemini interface."""
    if b'"functionResponse"' not in body:
        return body
    try:
        request = json.loads(body)
    except (ValueError, UnicodeError):
        return body
    history = request.get('contents') if isinstance(request, dict) else None
    if not isinstance(history, list):
        return body
    changed = False
    for previous, turn in zip(history, history[1:]):
        if (not isinstance(previous, dict) or previous.get('role') != 'model'
                or not isinstance(turn, dict) or turn.get('role') not in ('model', 'user')):
            continue
        replies = turn.get('parts')
        parts = previous.get('parts')
        if not isinstance(replies, list) or not replies or not isinstance(parts, list):
            continue
        if any(not isinstance(p, dict) or set(p) != {'functionResponse'} for p in replies):
            continue
        calls = [p['functionCall'] for p in parts if isinstance(p, dict) and 'functionCall' in p]
        results = [p['functionResponse'] for p in replies]
        if not all(isinstance(item, dict) and isinstance(item.get('name'), str) and item['name']
                   and isinstance(item.get('id'), str) and item['id'] for item in calls + results):
            continue
        ids = [(call['id'], call['name']) for call in calls]
        if len({ident for ident, name in ids}) != len(ids) or ids != [(r['id'], r['name']) for r in results]:
            continue
        if turn['role'] == 'model':
            turn['role'] = 'user'
            changed = True

        # Gemini CLI's compatibility format places media after its own tool result.
        adapted = []
        for reply, result in zip(replies, results):
            adapted.append(reply)
            extra = result.get('parts')
            response = result.get('response')
            if (set(result) == {'id', 'name', 'response', 'parts'} and isinstance(response, dict)
                    and 'parts' not in response and isinstance(extra, list) and extra
                    and all(inline_image_part(part) for part in extra) and not has_part_reference(response)):
                adapted.extend(result.pop('parts'))
        if len(adapted) > len(replies):
            turn['parts'] = adapted
            changed = True

    for turn in history:
        parts = turn.get('parts') if isinstance(turn, dict) else None
        if not isinstance(parts, list):
            continue
        for part in parts:
            result = part.get('functionResponse') if isinstance(part, dict) else None
            if not isinstance(result, dict):
                continue
            extra = result.get('parts')
            response = result.get('response')
            if (isinstance(response, dict) and 'parts' not in response
                    and isinstance(extra, list)
                    and all(isinstance(item, dict) and set(item) == {'text'}
                            and isinstance(item['text'], str) for item in extra)):
                response['parts'] = result.pop('parts')
                changed = True

    return json.dumps(request, ensure_ascii=False).encode(errors='backslashreplace') if changed else body


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # Never forward provider credentials to another origin.


class GeminiStream:
    def __init__(self, base_url, *, transform_body=None, neon_xhigh=False, normalize_sse=True):
        self.transform_body = transform_body
        self.neon_xhigh = neon_xhigh
        self.normalize_sse = normalize_sse
        parsed = urlsplit(base_url)
        if (parsed.scheme not in {'http', 'https'} or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment):
            raise ValueError('Invalid Gemini upstream URL')
        self.base_url = base_url.rstrip('/')
        self.prefix = '/' + secrets.token_urlsafe(32)
        self.server = None

    def __enter__(self):
        bridge = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass  # Neither credentials nor request content belongs in logs.

            def do_POST(self):
                if not self.path.startswith(bridge.prefix + '/'):
                    self.send_error(404)
                    return
                if self.headers.get('Transfer-Encoding'):
                    self.send_error(411)
                    return
                try:
                    size = int(self.headers['Content-Length'])
                    if size < 0:
                        raise ValueError
                except (TypeError, ValueError):
                    self.send_error(411)
                    return
                if bridge.transform_body and bridge.transform_body is not tool_result_roles and size > 64 * 1024 * 1024:
                    self.send_error(413)
                    return
                body = self.rfile.read(size)
                if len(body) != size:
                    self.close_connection = True
                    return
                if bridge.transform_body:
                    try:
                        body = bridge.transform_body(body)
                    except (ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError):
                        self.send_error(400, 'Invalid compaction request')
                        return
                if bridge.neon_xhigh:
                    body = neon_xhigh_request(self.path[len(bridge.prefix):], body,
                                              repair_tool_results=bridge.transform_body is tool_result_roles)
                excluded = {'host', 'connection', 'content-length', 'accept-encoding',
                            'transfer-encoding', 'proxy-authorization'}
                headers = {k: v for k, v in self.headers.items() if k.lower() not in excluded}
                headers['Accept-Encoding'] = 'identity'
                request = Request(bridge.base_url + self.path[len(bridge.prefix):],
                                  body, headers, method='POST')
                # Environment proxy handling preserves the launcher's explicit
                # model routing; NO_PROXY already includes the loopback client.
                opener = build_opener(ProxyHandler(), NoRedirect())
                started = False
                try:
                    try:
                        if bridge.transform_body and bridge.transform_body is not tool_result_roles:
                            response = opener.open(request, timeout=175)
                        else:
                            response = opener.open(request)
                    except HTTPError as error:
                        response = error  # Preserve HTTP failures for native retries.
                    with response:
                        sse = (bridge.normalize_sse and 200 <= response.status < 300
                               and response.headers.get_content_type() == 'text/event-stream'
                               and response.headers.get('Content-Encoding', 'identity') == 'identity')
                        self.send_response(response.status)
                        for key, value in response.headers.items():
                            # Do not let the native client follow a redirect
                            # outside this endpoint with its provider key.
                            if key.lower() not in {'connection', 'transfer-encoding', 'content-length', 'location'}:
                                self.send_header(key, value)
                        self.send_header('Connection', 'close')
                        self.end_headers()
                        started = True
                        self.close_connection = True
                        normalizer = SSEComments()
                        while True:
                            chunk = response.read1(65536)
                            data = normalizer.feed(chunk, final=not chunk) if sse else chunk
                            if data:
                                self.wfile.write(data)
                                self.wfile.flush()
                            if not chunk:
                                break
                except (OSError, ValueError, HTTPException):
                    self.close_connection = True
                    if not started:
                        self.send_error(502, 'Gemini upstream connection failed')

        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f'http://127.0.0.1:{self.server.server_port}{self.prefix}'
        return self

    def __exit__(self, *args):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


def needs_tool_result_repair(upstream, environment):
    from site_config import load_site_config

    host = urlsplit(upstream).hostname
    configured = environment.get('RSTATION_GEMINI_TOOL_RESULT_HOSTS', '')
    hosts = {value.strip().lower() for value in configured.split(',')} if configured else load_site_config().stream_relay_hosts
    return bool(host and host in hosts)


@contextmanager
def native_environment(kind, config, environment, model_name=None):
    if kind != 'gemini' or environment.get('RSTATION_PROVIDER_RELAY'):
        yield None
        return
    upstream = environment.get('GOOGLE_GEMINI_BASE_URL', '')
    repair = needs_tool_result_repair(upstream, environment)
    compat = repair or config.get('gemini_sse_compat', False)
    neon = model_name == NEON_XHIGH
    if not compat and not neon:
        yield None  # Inherit exactly the original environment when disabled.
        return
    with GeminiStream(upstream, transform_body=tool_result_roles if repair else None,
                      neon_xhigh=neon, normalize_sse=compat) as bridge:
        yield dict(environment, GOOGLE_GEMINI_BASE_URL=bridge.url)


def wrap_neon_launch(launch, model_name):
    """Use the same transport for native one-shot launches and council advisers."""
    if model_name != NEON_XHIGH:
        return launch
    from dataclasses import replace
    from pathlib import Path
    import sys
    return replace(launch, command=[sys.executable, str(Path(__file__).resolve()), *launch.command])


def run_neon_native(command):
    import os
    from pathlib import Path
    import signal
    import subprocess
    import time
    from common import pid_token, save

    with native_environment('gemini', {}, os.environ, NEON_XHIGH) as environment:
        child = None
        pending_signal = None
        stop_deadline = None

        def terminate(signum, _frame):
            nonlocal pending_signal, stop_deadline
            pending_signal = signum
            if stop_deadline is None:
                stop_deadline = time.monotonic() + 5
            if child is not None:
                child.send_signal(signum)

        signal.signal(signal.SIGTERM, terminate)
        signal.signal(signal.SIGINT, terminate)
        child = subprocess.Popen(command, env=environment)
        try:
            save(Path.cwd() / '.runtime/live_input.json',
                 dict(pid=child.pid, token=pid_token(child.pid), backend='gemini'))
            if pending_signal is not None:
                child.send_signal(pending_signal)
            while True:
                try:
                    code = child.wait(timeout=0.25)
                    break
                except subprocess.TimeoutExpired:
                    if stop_deadline is not None and time.monotonic() >= stop_deadline:
                        child.kill()
                        code = child.wait()
                        break
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
        return code if code >= 0 else 128 - code


if __name__ == '__main__':
    import sys
    raise SystemExit(run_neon_native(sys.argv[1:]))
