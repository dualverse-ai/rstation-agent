from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import threading

import pytest

from fleet_dashboard import Store, handler


ROUTE = '/api/providers'
KEY = 'synthetic-replacement-key'


class Editor:
    def __init__(self):
        self.edits = []

    def list(self):
        return {
            'families': [{'family': 'codex', 'providers': [{
                'name': 'relay', 'base_url': 'https://relay.example/v1',
                'key_preview': 'synthe**', 'enabled': False,
            }]}],
            'results': [{'target': 'Example shared account', 'status': 'ok'}],
            'complete': True,
        }

    def edit(self, payload):
        self.edits.append(payload)
        response = self.list()
        response['results'].append({'target': 'Example private account', 'status': 'timeout'})
        response['complete'] = False
        return response


@contextmanager
def dashboard(tmp_path, editor=None):
    with ThreadingHTTPServer(('127.0.0.1', 0), handler(Store(tmp_path / 'history.db'),
                                                        provider_editor=editor)) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()


def send(port, method, route=ROUTE, *, headers=None, body=None):
    connection = HTTPConnection('127.0.0.1', port, timeout=3)
    try:
        connection.request(method, route, body=body, headers=headers or {})
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        connection.close()


@pytest.mark.parametrize('browser_host', [None, '127.0.0.1', 'localhost'])
def test_editor_http_round_trip(tmp_path, capsys, browser_host):
    editor = Editor()
    with dashboard(tmp_path, editor) as port:
        host_headers = {'Host': f'{browser_host}:{port}'} if browser_host else {}
        fetch_headers = host_headers | ({'Sec-Fetch-Site': 'same-origin'} if browser_host else {})
        status, _, html = send(port, 'GET', '/', headers=host_headers)
        assert status == 200
        assert b'id="open-provider-editor" hidden' not in html
        assert b'Read-only except Edit providers' in html
        assert send(port, 'GET', '/provider-editor.js')[0] == 200
        status, headers, body = send(port, 'GET', headers=fetch_headers)
        assert status == 200 and json.loads(body) == editor.list()
        assert headers['Cache-Control'] == 'no-store'
        assert 'Access-Control-Allow-Origin' not in headers
        assert KEY.encode() not in html + body
        edit = {'family': 'codex', 'set': [{'name': 'relay', 'api_key': KEY}], 'order': ['relay']}
        post_headers = fetch_headers | {'Content-Type': 'application/json'}
        if browser_host:
            post_headers['Origin'] = f'http://{browser_host}:{port}'
        status, _, body = send(port, 'POST', headers=post_headers, body=json.dumps(edit))
        assert status == 200
        result = json.loads(body)
        assert result['complete'] is False
        assert result['results'][-1]['status'] == 'timeout'
        assert editor.edits == [edit]
        assert KEY.encode() not in body
    assert KEY not in capsys.readouterr().err


def test_editor_rejects_cross_origin_requests(tmp_path):
    editor = Editor()
    with dashboard(tmp_path, editor) as port:
        for headers in [
            {'Origin': 'https://outside.example'},
            {'Origin': f'http://localhost:{port}'},
            {'Origin': 'null'},
            {'Origin': ''},
            {'Host': 'outside.example'},
            {'Host': 'localhost:invalid'},
            {'Sec-Fetch-Site': 'cross-site'},
            {'Sec-Fetch-Mode': 'cors'},
            {'Origin': f'http://127.0.0.1:{port}', 'Sec-Fetch-Site': 'same-site'},
        ]:
            assert send(port, 'GET', headers=headers)[0] == 403
            post_headers = headers | {'Content-Type': 'application/json'}
            assert send(port, 'POST', headers=post_headers, body='{}')[0] == 403
        assert send(port, 'POST', headers={'Sec-Fetch-Site': 'same-origin',
                                          'Content-Type': 'application/json'}, body='{}')[0] == 403
        assert not editor.edits


def test_editor_post_validates_json(tmp_path):
    editor = Editor()
    with dashboard(tmp_path, editor) as port:
        headers = {'Content-Type': 'application/json'}
        assert send(port, 'POST', headers={'Content-Type': 'text/plain'}, body='{}')[0] == 415
        assert send(port, 'POST', headers=headers, body='[]')[0] == 400
        assert send(port, 'POST', headers=headers, body='{' + KEY)[0] == 400
        assert send(port, 'POST', headers=headers | {'Content-Length': '262145'}, body='')[0] == 413
        assert send(port, 'POST', headers=headers | {'Transfer-Encoding': 'chunked'}, body='{}')[0] == 400
        assert send(port, 'OPTIONS', headers=headers)[0] == 501
        assert not editor.edits


def test_read_only_install(tmp_path):
    with dashboard(tmp_path) as port:
        assert b'id="open-provider-editor" hidden' in send(port, 'GET', '/')[2]
        assert send(port, 'GET', '/api/snapshot')[0] == 200
        assert send(port, 'GET')[0] == 404
        assert send(port, 'POST', body='{}')[0] == 404


@pytest.mark.parametrize('error, expected', [(ValueError(KEY), 400), (RuntimeError(KEY), 500)])
def test_editor_exceptions_never_echo_secrets(tmp_path, capsys, error, expected):
    class FailingEditor(Editor):
        def edit(self, payload):
            raise error

    with dashboard(tmp_path, FailingEditor()) as port:
        status, _, body = send(port, 'POST', headers={
            'Origin': f'http://127.0.0.1:{port}', 'Content-Type': 'application/json',
        }, body='{}')
        assert status == expected
        assert KEY.encode() not in body
    assert KEY not in capsys.readouterr().err
