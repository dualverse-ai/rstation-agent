from dataclasses import dataclass
import http.server
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from gemini_stream import GeminiStream, SSEComments, native_environment
from antigravity import prepare_profile


@pytest.mark.parametrize('model', ['gemini-4-neon-xhigh', 'gemini-4-neon', 'gemini-api://gemini-4-neon-xhigh'])
def test_neon_wire_scope(upstream, model):
    payload = b'{"generationConfig":{"thinkingConfig":{"includeThoughts":true,"thinkingBudget":-1}}}'
    with native_environment('gemini', {'gemini_sse_compat': True},
                            {'GOOGLE_GEMINI_BASE_URL': upstream.url}, model) as env:
        for target in ('gemini-4-neon', 'gemini-3.8-flash', 'gemini-4-carbon'):
            path = '/v1beta/models/' + target + ':streamGenerateContent?alt=sse'
            with urlopen(Request(env['GOOGLE_GEMINI_BASE_URL'] + path, payload)) as response:
                response.read()
            body = upstream.calls[-1][1]
            if model == 'gemini-4-neon-xhigh' and target == 'gemini-4-neon':
                assert json.loads(body)['generationConfig']['thinkingConfig'] == {
                    'includeThoughts': True, 'thinkingLevel': 'XHIGH'}
            else:
                assert body == payload


@pytest.mark.skipif(not os.environ.get('RSTATION_TEST_ANTIGRAVITY_BIN'), reason='Native CLI opt-in')
def test_native_neon_capacity_and_xhigh_on_resume(tmp_path, upstream):
    from antigravity import AntigravityResume, NEON_XHIGH, refresh_context_budget
    from common import save
    from gemini_stream import wrap_neon_launch
    work = tmp_path / 'gemini_1'
    prepare_profile(work, True, NEON_XHIGH, 300000)
    save(tmp_path / 'run.json', {'gemini_context_tokens': 300000})
    def reply(path, body):
        data = {'candidates': [{'content': {'role': 'model', 'parts': [{'text': 'Mock reply'}]},
                                'finishReason': 'STOP'}],
                'usageMetadata': {'promptTokenCount': 100, 'candidatesTokenCount': 2}}
        return 200, {'Content-Type': 'text/event-stream'}, [b'data: ' + json.dumps(data).encode() + b'\n\n']
    upstream.reply = reply
    proxy = 'http://127.0.0.1:1'
    env = dict(PATH=os.defpath, HOME=str(work / '.home'), GEMINI_API_KEY='mock-only',
               GOOGLE_GEMINI_BASE_URL=upstream.url, NO_PROXY='127.0.0.1,localhost',
               HTTP_PROXY=proxy, HTTPS_PROXY=proxy, ALL_PROXY=proxy)
    backend = AntigravityResume()
    kwargs = dict(executable=os.environ['RSTATION_TEST_ANTIGRAVITY_BIN'], run_dir=str(work),
                  model_name=NEON_XHIGH, prompt='Reply briefly.')
    sid = None
    evidence = []
    for _ in range(2):
        refresh_context_budget(work, NEON_XHIGH)
        launch = backend.prepare_resume_launch(resume_token=sid, **kwargs) if sid else backend.prepare_launch(**kwargs)
        assert launch.command[launch.command.index('--model') + 1] == NEON_XHIGH
        launch = wrap_neon_launch(launch, NEON_XHIGH)
        first_request = len(upstream.calls)
        logs = work / '.home/.gemini/antigravity-cli/log'
        old_sizes = {path: path.stat().st_size for path in logs.glob('*.log')}
        turn = subprocess.run(launch.command, cwd=work, env=env, capture_output=True, text=True, timeout=40)
        results = [e['result'] for e in map(json.loads, turn.stdout.splitlines()) if e.get('event') == 'result']
        assert turn.returncode == 0 and results[-1]['status'] == 'SUCCESS', turn.stderr
        assert not sid or results[-1]['conversation_id'] == sid
        new_logs = b'\n'.join(path.read_bytes()[old_sizes.get(path, 0):] for path in logs.glob('*.log'))
        assert re.search(rb'\bmax_tokens:\s*300000\b', new_logs)
        neon = [json.loads(body) for path, body, _ in upstream.calls[first_request:] if '/gemini-4-neon:' in path]
        assert neon
        for body in neon:
            assert body['generationConfig']['thinkingConfig'] == {'includeThoughts': True, 'thinkingLevel': 'XHIGH'}
        evidence.append({'turn': 'resume' if sid else 'launch', 'selector': NEON_XHIGH,
                         'native_max_tokens': 300000, 'thinking_level': 'XHIGH',
                         'neon_requests': len(neon), 'same_conversation': True if sid else None})
        sid = results[-1]['conversation_id']
    print(json.dumps(evidence))


def test_one_shot_forwards_termination_to_native(tmp_path, upstream):
    from common import alive, read
    from gemini_stream import wrap_neon_launch
    script = tmp_path / 'native.py'
    script.write_text(
        'import pathlib, signal, time\n'
        'signal.signal(signal.SIGTERM, lambda *_: exit(23))\n'
        'pathlib.Path("ready").touch()\n'
        'while True: time.sleep(.1)\n'
    )
    @dataclass
    class Launch:
        command: list[str]

    launch = wrap_neon_launch(Launch([sys.executable, str(script)]), 'gemini-4-neon-xhigh')
    env = dict(os.environ, GOOGLE_GEMINI_BASE_URL=upstream.url)
    child = subprocess.Popen(launch.command, cwd=tmp_path, env=env, start_new_session=True)
    try:
        deadline = time.monotonic() + 5
        receipt = tmp_path / '.runtime/live_input.json'
        while time.monotonic() < deadline and not (receipt.exists() and (tmp_path / 'ready').exists()):
            time.sleep(.02)
        native = read(receipt)
        assert alive(native['pid'], native['token'])
        child.terminate()
        assert child.wait(timeout=6) == 23
        assert not alive(native['pid'], native['token'])
    finally:
        if child.poll() is None:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait()


@pytest.mark.parametrize('width', [1, 2, 3, 17, 4096])
def test_fragmented_comments_and_line_endings(width):
    wire = (b':\r\n\r\n: PING\n\ndata: {"text": "colon: PING"}\r\n'
            b': middle\r\ndata: second\r\n\r\n: last\r\rdata: [DONE]\n\n')
    normalizer = SSEComments()
    actual = b''.join(normalizer.feed(wire[i:i + width]) for i in range(0, len(wire), width))
    actual += normalizer.feed(b'', final=True)
    assert actual == b'data: {"text": "colon: PING"}\ndata: second\n\ndata: [DONE]\n\n'


def test_incomplete_event_is_not_completed():
    normalizer = SSEComments()
    assert normalizer.feed(b'data: {"truncated"') == b''
    assert normalizer.feed(b'', final=True) == b'data: {"truncated"'


@pytest.fixture
def upstream():
    class API(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = self.rfile.read(int(self.headers['Content-Length']))
            self.server.calls.append((self.path, body, dict(self.headers)))
            status, headers, chunks = self.server.reply(self.path, body)
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header('Content-Length', str(sum(map(len, chunks))))
            self.end_headers()
            for chunk in chunks:
                self.wfile.write(chunk)
                self.wfile.flush()

    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), API)
    server.calls = []
    server.reply = lambda path, body: (200, {'Content-Type': 'text/event-stream'}, [b': PING\n\ndata: {}\n\n'])
    server.url = f'http://127.0.0.1:{server.server_port}'
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def post(url):
    return urlopen(Request(url, b'{"model":"unchanged"}',
                           {'X-Goog-Api-Key': 'mock-only', 'Content-Type': 'application/json'}))


def test_route_auth_payload_and_error_passthrough(upstream):
    with GeminiStream(upstream.url + '/gateway') as bridge:
        with post(bridge.url + '/v1beta/models/carbon:streamGenerateContent?alt=sse') as response:
            assert response.read() == b'data: {}\n\n'
        path, body, headers = upstream.calls[-1]
        assert path == '/gateway/v1beta/models/carbon:streamGenerateContent?alt=sse'
        assert body == b'{"model":"unchanged"}'
        assert headers['X-Goog-Api-Key'] == 'mock-only'
        assert headers['Accept-Encoding'] == 'identity'
        upstream.reply = lambda p, b: (503, {'Content-Type': 'application/json', 'Retry-After': '4'}, [b'{"error":"unavailable"}'])
        with pytest.raises(HTTPError) as error:
            post(bridge.url + '/v1beta/models/carbon:streamGenerateContent?alt=sse')
        assert error.value.code == 503
        assert error.value.headers['Retry-After'] == '4'
        assert error.value.read() == b'{"error":"unavailable"}'
        upstream.reply = lambda p, b: (200, {'Content-Type': 'application/json'}, [b'{"text":": PING"}'])
        with post(bridge.url + '/v1beta/models/carbon:generateContent') as response:
            assert response.read() == b'{"text":": PING"}'


def test_wrong_token_and_redirect_do_not_forward_credentials(upstream):
    with GeminiStream(upstream.url) as bridge:
        with pytest.raises(HTTPError) as error:
            post(bridge.url.replace(bridge.prefix, '/incorrect') + '/v1beta/models/carbon:streamGenerateContent')
        assert error.value.code == 404
        assert upstream.calls == []
        upstream.reply = lambda p, b: (307, {'Location': upstream.url + '/elsewhere'}, [b''])
        with pytest.raises(HTTPError) as error:
            post(bridge.url + '/v1beta/models/carbon:streamGenerateContent')
        assert error.value.code == 307
        assert error.value.headers.get('Location') is None
        assert len(upstream.calls) == 1


def test_disabled_and_other_providers_unchanged():
    for kind, config in [('gemini', {}), ('codex', {'gemini_sse_compat': True}), ('claude', {'gemini_sse_compat': True})]:
        with native_environment(kind, config, {}) as env:
            assert env is None


def test_live_wrapper_uses_opt_in_without_changing_parent_route(tmp_path, upstream, monkeypatch):
    from live_cli import LiveCLI
    work = tmp_path / 'gemini_1'
    work.mkdir()
    (tmp_path / 'run.json').write_text(json.dumps({
        'workers': [{'name': 'gemini_1', 'kind': 'gemini'}], 'gemini_sse_compat': True}))
    script = tmp_path / 'fake_native.py'
    capture = tmp_path / 'captured.json'
    script.write_text('''import json, os, sys
from urllib.request import Request, urlopen
sys.stdin.readline()
base = os.environ['GOOGLE_GEMINI_BASE_URL']
with urlopen(Request(base + '/v1beta/models/carbon:streamGenerateContent?alt=sse', b'{}')) as r:
    data = r.read().decode()
with open(sys.argv[1], 'w') as f:
    json.dump({'base': base, 'data': data, 'key': os.environ['GEMINI_API_KEY']}, f)
''')
    monkeypatch.setenv('GOOGLE_GEMINI_BASE_URL', upstream.url)
    monkeypatch.setenv('GEMINI_API_KEY', 'mock-only')
    args = SimpleNamespace(workspace=str(work), kind='gemini', model='gemini-4-carbon',
                           prompt='Continue.', conversation='preserved-native-sid',
                           command=[sys.executable, str(script), str(capture), '-p', 'Continue.'])
    assert LiveCLI(args).run() == 1  # Deliberate fake-native exit after one input.
    observed = json.loads(capture.read_text())
    assert observed['base'] != upstream.url
    assert observed['data'] == 'data: {}\n\n'
    assert observed['key'] == 'mock-only'
    assert os.environ['GOOGLE_GEMINI_BASE_URL'] == upstream.url


@pytest.mark.skipif(not os.environ.get('RSTATION_TEST_ANTIGRAVITY_BIN'), reason='Native CLI opt-in')
def test_native_comment_stream_and_same_conversation_resume(tmp_path, upstream):
    marker = tmp_path / 'native-tool.txt'
    def reply(path, body):
        parts = [{'text': 'SSE_OK'}]
        if len(upstream.calls) == 1:
            parts = [{'functionCall': {'name': 'run_command', 'args': {
                'CommandLine': 'printf 42 > native-tool.txt',
                'toolSummary': 'Local compatibility probe', 'WaitMsBeforeAsync': 1000}}}]
        data = {'candidates': [{'content': {'role': 'model', 'parts': parts}, 'finishReason': 'STOP'}],
                'usageMetadata': {'promptTokenCount': 10, 'candidatesTokenCount': 2}}
        wire = b': PING\r\n\r\ndata: ' + json.dumps(data).encode() + b'\r\n\r\n'
        return 200, {'Content-Type': 'text/event-stream'}, [wire[:3], wire[3:]]
    upstream.reply = reply
    prepare_profile(tmp_path, True, 'gemini-4-carbon')
    env = dict(os.environ, HOME=str(tmp_path / '.home'), XDG_CONFIG_HOME=str(tmp_path / '.home/.config'),
               GEMINI_API_KEY='mock-only', GOOGLE_GEMINI_BASE_URL=upstream.url, NO_PROXY='*')
    command = [os.environ['RSTATION_TEST_ANTIGRAVITY_BIN'], '--model', 'gemini-api://gemini-4-carbon',
               '--agent', 'rstation-researcher', '--output-format', 'stream-json', '--print-timeout', '0',
               '--dangerously-skip-permissions', '-p', 'Write 42 to native-tool.txt, then reply SSE_OK.']
    conversation = None
    with native_environment('gemini', {'gemini_sse_compat': True}, env) as child_env:
        for turn in range(2):
            result = subprocess.run(command + (['--conversation', conversation] if conversation else []),
                                    cwd=tmp_path, env=child_env, capture_output=True, text=True, timeout=30)
            (tmp_path / f'turn-{turn}.jsonl').write_text(result.stdout)
            events = [json.loads(line) for line in result.stdout.splitlines()]
            terminal = next(e['result'] for e in reversed(events) if e.get('event') == 'result')
            assert result.returncode == 0, result.stderr
            assert terminal['status'] == 'SUCCESS'
            assert terminal['response'].strip() == 'SSE_OK'
            if turn:
                assert terminal['conversation_id'] == conversation
            conversation = terminal['conversation_id']
    bodies = [json.loads(body) for _, body, _ in upstream.calls]
    (tmp_path / 'mock-requests.json').write_text(json.dumps(bodies))
    assert marker.read_text() == '42'
    assert any('functionResponse' in json.dumps(body) for body in bodies)
    assert len(bodies[-1]['contents']) > len(bodies[0]['contents'])
