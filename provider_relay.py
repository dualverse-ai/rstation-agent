"""Private HTTP API endpoint for native CLIs launched by this controller."""
from dataclasses import dataclass, field
from hmac import compare_digest
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import secrets
import threading
import time
from urllib.error import HTTPError
from urllib.parse import unquote_plus, urlencode, urlsplit, urlunsplit
from urllib.request import Request, ProxyHandler, build_opener

import providers
from antigravity import NEON_XHIGH
from common import save
from gemini_stream import (NoRedirect, SSEComments, needs_tool_result_repair,
                           neon_xhigh_request, tool_result_roles)


NATIVE_ENV = {
    'codex': ('CODEX_API_KEY', 'CODEX_BASE_URL'),
    'claude': ('ANTHROPIC_API_KEY', 'ANTHROPIC_BASE_URL'),
    'gemini': ('GEMINI_API_KEY', 'GOOGLE_GEMINI_BASE_URL'),
}
AUTH = {'authorization', 'x-api-key', 'x-goog-api-key', 'api-key'}
QUERY_AUTH = {'key', 'api_key', 'api-key', 'access_token', 'x-goog-api-key'}
HOP = {'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization',
       'te', 'trailer', 'transfer-encoding', 'upgrade'}


def connection_headers(headers):
    return HOP | {name.strip().lower() for line in headers.get_all('Connection', ())
                  for name in line.split(',')}


def query_credentials(query):
    for part in query.split('&'):
        name, _, value = part.partition('=')
        yield part, unquote_plus(name).lower(), unquote_plus(value)


@dataclass(frozen=True)
class Route:
    pool: tuple
    provider: providers.Provider = field(repr=False)
    revision: int = 0


class ProviderRelay:
    def __init__(self, run, worker, family, config, model, *, pool=(), preferred=None,
                 route_path=None, environment=None):
        self.run, self.worker, self.family = run, worker, family
        self.config, self.model = config, model
        self.compatibility_environment = environment if environment is not None else {}
        self.token = secrets.token_urlsafe(32)
        self.pool = tuple(pool)
        self.preferred = preferred
        self.retry_at = time.monotonic() + providers.RETRY_FIRST_SECONDS if preferred else 0
        self.revision = 0
        self.last_route = None
        self.route_path = route_path
        self.lock = threading.Lock()

    def record_route(self, name):
        if self.route_path is not None and name != self.last_route:
            try:
                save(self.route_path, {'provider': name})
            except OSError:
                return  # Reporting failures cannot prevent inference.
        self.last_route = name

    def snapshot(self):
        with self.lock:
            try:
                pool = tuple(providers.for_worker(self.run, self.worker, self.family))
            except (OSError, ValueError):
                self.record_route(None)
                raise
            if pool != self.pool:
                self.pool, self.preferred, self.retry_at = pool, None, 0
                self.revision += 1
            if not pool:
                self.record_route(None)
                raise ValueError('No provider configured')
            if time.monotonic() >= self.retry_at:
                if self.preferred is not None:
                    self.preferred = None
                    self.revision += 1
            provider = next((p for p in self.pool if p.name == self.preferred), self.pool[0])
            self.record_route(provider.name)
            return Route(self.pool, provider, self.revision)

    def failed(self, route):
        with self.lock:
            # A late failure may only advance the exact snapshot that selected it.
            if self.revision == route.revision:
                index = route.pool.index(route.provider)
                self.preferred = route.pool[(index + 1) % len(route.pool)].name
                self.retry_at = time.monotonic() + providers.RETRY_FIRST_SECONDS
                self.revision += 1

    def environment(self, env):
        key, base = NATIVE_ENV[self.family]
        prefix = f'RSTATION_WORKER_{self.family.upper()}_'
        return dict(env, **{key: self.token, base: self.url, prefix + 'API_KEY': self.token,
                            prefix + 'BASE_URL': self.url, 'RSTATION_PROVIDER_RELAY': '1'})

    def request(self, handler, target, body, provider):
        base = urlsplit(provider.base_url)
        if (base.scheme not in {'http', 'https'} or not base.hostname
                or base.username is not None or base.fragment):
            raise ValueError('Invalid provider URL')
        path = base.path.rstrip('/') + target.path
        upstream_query = []
        upstream_auth = set()
        for query in (base.query, target.query):
            for part, name, _ in query_credentials(query):
                if name in QUERY_AUTH:
                    upstream_auth.add(name)
                elif part:
                    upstream_query.append(part)
        upstream_query.extend(urlencode({name: provider.api_key}) for name in sorted(upstream_auth))
        url = urlunsplit((base.scheme, base.netloc, path, '&'.join(upstream_query), ''))
        headers = {name: value for name, value in handler.headers.items()
                   if name.lower() not in (connection_headers(handler.headers) | AUTH
                                            | {'host', 'content-length', 'accept-encoding', 'expect'})}
        headers['Accept-Encoding'] = 'identity'
        if self.family == 'codex' or handler.headers.get('Authorization'):
            headers['Authorization'] = 'Bearer ' + provider.api_key
        if self.family == 'claude' and (handler.headers.get('x-api-key') or 'Authorization' not in headers):
            headers['x-api-key'] = provider.api_key
        if self.family == 'gemini' and (handler.headers.get('x-goog-api-key') or not upstream_auth):
            headers['x-goog-api-key'] = provider.api_key
        repair = self.family == 'gemini' and needs_tool_result_repair(
            provider.base_url, self.compatibility_environment)
        if body is not None and self.family == 'gemini':
            if repair:
                body = tool_result_roles(body)
            if self.model == NEON_XHIGH:
                body = neon_xhigh_request(target.path, body)
        upstream = Request(url, body, headers, method=handler.command)
        proxy = ((self.config.get('model_api_host_proxies') or {}).get(base.hostname)
                 or (provider.https_proxy or provider.http_proxy if base.scheme == 'https'
                     else provider.http_proxy or provider.https_proxy)
                 or self.config.get('model_api_proxy'))
        opener = build_opener(ProxyHandler({base.scheme: proxy} if proxy and proxy != 'direct' else {}), NoRedirect())
        try:
            response = opener.open(upstream)
        except HTTPError as error:
            response = error
        return response, repair or (self.family == 'gemini' and self.config.get('gemini_sse_compat', False))

    def __enter__(self):
        relay = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass

            def handle_request(self):
                try:
                    target = urlsplit(self.path)
                except ValueError:
                    self.send_error(400)
                    return
                tokens = [self.headers.get('Authorization', '').removeprefix('Bearer ')]
                tokens.extend(self.headers.get(name, '') for name in AUTH - {'authorization'})
                tokens.extend(value for _, name, value in query_credentials(target.query) if name in QUERY_AUTH)
                if (target.scheme or target.netloc or not target.path.startswith('/')
                        or not any(compare_digest(relay.token.encode(), token.encode()) for token in tokens)):
                    self.send_error(404)
                    return
                if self.headers.get('Transfer-Encoding'):
                    self.send_error(411)
                    return
                try:
                    size = int(self.headers.get('Content-Length', '0'))
                    if size < 0:
                        raise ValueError
                except ValueError:
                    self.send_error(400)
                    return
                try:
                    route = relay.snapshot()
                except (OSError, ValueError):
                    self.send_error(503, 'Provider configuration unavailable')
                    return
                body = self.rfile.read(size) if 'Content-Length' in self.headers else None
                if body is not None and len(body) != size:
                    self.close_connection = True
                    return
                try:
                    response, normalize = relay.request(self, target, body, route.provider)
                except (OSError, ValueError, HTTPException):
                    relay.failed(route)
                    self.send_error(502, 'Provider connection failed')
                    return
                with response:
                    if response.status >= 400:
                        relay.failed(route)
                    self.copy_response(response, normalize, route.provider)

            def copy_response(self, response, normalize, provider):
                sse = (normalize and 200 <= response.status < 300
                       and response.headers.get_content_type() == 'text/event-stream'
                       and response.headers.get('Content-Encoding', 'identity') == 'identity')
                excluded = connection_headers(response.headers) | {'location', 'server', 'date'}
                body_allowed = self.command != 'HEAD' and response.status not in (204, 304)
                # Preserve truncation semantics even when the upstream length is
                # unknown or the Gemini adapter changes it.
                chunked = body_allowed and (sse or 'Content-Length' not in response.headers)
                error_body = None
                self.close_connection = True
                try:
                    if body_allowed and response.status >= 400 and response.headers.get('Content-Encoding', 'identity') == 'identity':
                        error_body = response.read().replace(provider.api_key.encode(), b'[redacted]')
                        excluded.add('content-length')
                        chunked = False
                    self.send_response(response.status)
                    for name, value in response.headers.items():
                        if name.lower() not in excluded and not (chunked and name.lower() == 'content-length'):
                            self.send_header(name, value.replace(provider.api_key, '[redacted]'))
                    if error_body is not None:
                        self.send_header('Content-Length', str(len(error_body)))
                    if chunked:
                        self.send_header('Transfer-Encoding', 'chunked')
                    self.send_header('Connection', 'close')
                    self.end_headers()
                    if not body_allowed:
                        return
                    if error_body is not None:
                        self.wfile.write(error_body)
                        return
                    normalizer = SSEComments() if sse else None
                    while True:
                        chunk = response.read1(65536)
                        data = normalizer.feed(chunk, final=not chunk) if normalizer else chunk
                        if data:
                            self.wfile.write(f'{len(data):x}\r\n'.encode() + data + b'\r\n' if chunked else data)
                            self.wfile.flush()
                        if not chunk:
                            if chunked and response.length in (None, 0):
                                self.wfile.write(b'0\r\n\r\n')
                            break
                except (OSError, HTTPException):
                    pass

            do_GET = do_HEAD = do_POST = handle_request

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': .05}, daemon=True)
        self.thread.start()
        self.url = f'http://127.0.0.1:{self.server.server_port}'
        return self

    def __exit__(self, *args):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
