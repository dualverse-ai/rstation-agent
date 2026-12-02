from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from provider_relay import ProviderRelay


@contextmanager
def api(calls, status=200, *, payload=b'provider-response', release=None):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            calls.append((self.path, dict(self.headers)))
            if release is not None and not release.wait(10):
                self.send_error(504)
                return
            self.send_response(status)
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .05})
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}'
        finally:
            server.shutdown()
            thread.join()


def test_next_request_rotates_and_edit_resets_preference(tmp_path):
    file = tmp_path/'providers.env'
    calls_a, calls_b = [], []
    with api(calls_a, 429) as a, api(calls_b) as b:
        def edit(order, a_key='mock-original-a', b_key='mock-original-b'):
            settings = f'GEMINI_PROVIDERS={order}\n'
            for name, url, key in [('a', a, a_key), ('b', b, b_key)]:
                if name in order.split(','):
                    settings += f'GEMINI_{name}_API_KEY={key}\nGEMINI_{name}_BASE_URL={url}/{name}?relay=1\n'
            temp = file.with_suffix('.tmp')
            temp.write_text(settings)
            temp.replace(file)

        edit('a,b')
        route_path = tmp_path/'provider-route.json'
        with ProviderRelay(tmp_path/'run', 'gemini_1', 'gemini', {}, 'test', route_path=route_path) as relay:
            def send(token):
                return urlopen(Request(relay.url + f'/v1beta/models/test:generateContent?key={token}&alt=sse',
                                       b'{}', {'x-goog-api-key': token}), timeout=3)

            with pytest.raises(HTTPError, match='404'):
                send('unrelated-loopback-client')
            assert calls_a == calls_b == []
            with pytest.raises(HTTPError, match='429') as rejected:
                send(relay.token)
            assert rejected.value.read() == b'provider-response'
            assert route_path.read_text().strip() == '{\n  "provider": "a"\n}'
            assert len(calls_a) == 1 and not calls_b
            with send(relay.token) as reply:
                assert reply.read() == b'provider-response'
            edit('b,a', b_key='mock-new-b')
            with send(relay.token) as reply:
                assert reply.status == 200
            assert len(calls_b) == 2
            assert '"provider": "b"' in route_path.read_text()
            path, headers = calls_b[-1]
            assert path == '/b/v1beta/models/test:generateContent?relay=1&alt=sse&key=mock-new-b'
            assert headers['X-Goog-Api-Key'] == 'mock-new-b'
            edit('a', a_key='mock-new-a')
            with pytest.raises(HTTPError, match='429'):
                send(relay.token)
            assert len(calls_a) == 2 and len(calls_b) == 2
            assert '"provider": "a"' in route_path.read_text()
            assert calls_a[-1][1]['X-Goog-Api-Key'] == 'mock-new-a'
            edit('')
            with pytest.raises(HTTPError, match='503'):
                send(relay.token)
            assert '"provider": null' in route_path.read_text()
            assert len(calls_a) == 2 and len(calls_b) == 2
