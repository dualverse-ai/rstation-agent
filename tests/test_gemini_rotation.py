import json
from types import SimpleNamespace
from pathlib import Path
import pytest
import gemini_failover as g

STREAM_RESET_ERROR = (
    'agent executor error: generating and executing: Error 400, Message: Generation ended without output. '
    'Gateway recovery is exhausted; this turn has failed (NATIVE_STREAM_RESET: phase=read, rst=2, frames=0, received=0B)., '
    'Status: INVALID_ARGUMENT, Details: [map[@type:type.googleapis.com/google.rpc.ErrorInfo '
    'domain:gemini-app2api reason:GENERATION_FAILED]]'
)


class Manager:
    probe=False
    def __init__(self):
        self.config={'live_input': True}
        self.active_sessions={}
        self.routes=[{'base_url':'https://'+h,'api_key':h} for h in ('a','b','c')]
        self.states={'w':{'token':'saved','launches':1,
                          'worker_control':{'session_id':'saved','provider_route':2}}}
    def worker(self,name):return {'kind':'gemini','model':'carbon'}
    def provider_pool(self,name):return self.routes
    def persist(self,name):pass


def test_same_session_all_routes_cooldown_and_recovery(tmp_path,monkeypatch):
    monkeypatch.setattr(g,'ROOT',tmp_path)
    m=Manager();s=m.states['w'];ids=[g.key_id(r) for r in m.routes]
    p=tmp_path/'log'
    p.write_text(json.dumps({'event':'result','result':{'status':'ERROR','error':'Error 503, temporarily unavailable'}}))
    session=SimpleNamespace(transcript_path=p)
    sequence=[]
    for launch in range(1, 5):
        s['launches'] = launch
        idx=g.choose(s,m.routes);sequence.append(idx);g.begin(s,m.routes,idx,'carbon')
        assert g.schedule(m,'w',session,SimpleNamespace(category='infra_transient'))
        assert s['token']=='saved'
        m.states['w']=s=json.loads(json.dumps(s))
    assert sequence==[0,0,1,2]
    assert s['gemini_rotation']['exhausted'] and s['next']>g.time.time()+290
    assert set(s['gemini_rotation']['observations'])==set(ids)
    g.begin(s,m.routes,0,'carbon')
    g.event_evidence(s, {'event':'result','result':{'conversation_id':'saved','status':'SUCCESS','response':'Done'}}, g.time.time())
    assert s['gemini_rotation']['exhausted']
    g.event_evidence(s, {'step_update':{'conversation_id':'saved','step_type':'tool','tool_name':'view_file','state':'DONE','tool_info':{'error':'no file'}}}, g.time.time())
    assert s['gemini_rotation']['exhausted']
    g.event_evidence(s, {'step_update':{'conversation_id':'saved','step_type':'tool','tool_name':'view_file','state':'DONE','tool_info':{'output':'data'}}}, g.time.time())
    assert not s['gemini_rotation']['exhausted']


def test_policy_and_refusal(tmp_path,monkeypatch):
    monkeypatch.setattr(g,'ROOT',tmp_path)
    m=Manager()
    (tmp_path/'gemini-routing.json').write_text(json.dumps({'enabled':[g.key_id(m.routes[1])]}))
    assert g.eligible(m,'w')==m.routes[1:2]
    p=tmp_path/'log';p.write_text(json.dumps({'event':'result','result':{'error':'safety refusal'}}))
    g.schedule(m,'w',SimpleNamespace(transcript_path=p),SimpleNamespace(category='infra_transient'))
    assert m.states['w']['blocked_reason']=='model_refusal'


def test_migrate_legacy_watchdog_only_when_identity_matches(tmp_path):
    m=Manager(); m.run=tmp_path
    state=m.states['w']
    state.update(launches=3078, blocked_reason='worker_control_failed',
                 worker_control={'session_id':'saved','provider_route':2},
                 worker_control_hold={'session_id':'saved','failure_category':'infra_transient'})
    transcript=tmp_path/'w/.runtime/launch_003078/transcript.jsonl'
    transcript.parent.mkdir(parents=True)
    transcript.write_text(json.dumps({'event':'result','result':{'status':'SUCCESS'}})+'\n'+
                          json.dumps({'type':'watchdog','action':'resume_native'}))
    assert g.guard(m,'w')
    assert state.get('worker_control_hold') is None and 'provider_route' not in state['worker_control']
    state.update(blocked_reason='worker_control_failed',worker_control_hold={'session_id':'other','failure_category':'infra_transient'})
    assert not g.guard(m,'w')
    assert state['blocked_reason']=='worker_control_conflict'


@pytest.mark.parametrize(('diagnostic','reason'),[
    ('prohibited by safety policy','model_refusal'),
    ('native compaction failed',None)])
def test_gemini_blocks_without_worker_control(tmp_path,diagnostic,reason):
    m=Manager();m.run=tmp_path
    s=m.states['w'];s.pop('worker_control')
    g.begin(s,m.routes,0,'carbon')
    path=tmp_path/'transcript'
    path.write_text(json.dumps({'event':'result','result':{'status':'ERROR','error':diagnostic}}))
    assert g.schedule(m,'w',SimpleNamespace(transcript_path=path), SimpleNamespace(category='infra_transient'))
    assert s.get('blocked_reason') == reason
    if reason is None:
        assert s['status'] == 'retrying' and s['token'] == 'saved'
        assert s['next'] > g.time.time() + 290
    else:
        assert not g.guard(m, 'w')


def test_exhausted_stream_reset_uses_transport_rotation(tmp_path, monkeypatch):
    monkeypatch.setattr(g, 'ROOT', tmp_path)
    monkeypatch.setattr(g.time, 'time', lambda: 1000)
    m = Manager()
    m.run = tmp_path
    state = m.states['w']
    state.pop('worker_control')
    failure = SimpleNamespace(category='infra_transient', resume_token='saved')
    for launch, (index, next_index, delay) in enumerate(
            [(0, 0, 10), (0, 1, 10), (1, 2, 10), (2, 0, 300)], start=1):
        state['launches'] = launch
        session = g.latest_launch(m, 'w')
        path = session.transcript_path
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({'event': 'result', 'result': {
            'status': 'ERROR', 'finished_reason': 'error', 'response': '',
            'conversation_id': 'saved', 'error': STREAM_RESET_ERROR}}) + '\n')
        assert g.choose(state, m.routes) == index
        g.begin(state, m.routes, index, 'carbon')
        assert g.schedule(m, 'w', session, failure)
        rotation = state['gemini_rotation']
        assert rotation['observations'][rotation['key']]['http_status'] == 400
        assert rotation['await_idle'] and g.choose(state, m.routes) == next_index
        assert state['status'] == 'retrying' and state['token'] == 'saved'
        assert state['next'] == 1000 + delay
    assert rotation['exhausted']


@pytest.mark.parametrize(('result', 'reason'), [
    ({'status': 'SUCCESS'}, None),
    ({'conversation_id': None}, None),
    ({'conversation_id': ''}, 'session_identity_conflict'),
    ({'conversation_id': 'other'}, 'session_identity_conflict'),
    ({'error': 'Error 400: malformed field'}, None),
    ({'error': STREAM_RESET_ERROR.replace('frames=0', 'frames=1')}, None),
    ({'error': 'Error 400', 'response': STREAM_RESET_ERROR}, None),
])
def test_exhausted_stream_reset_requires_exact_native_error(tmp_path, result, reason):
    m = Manager()
    state = m.states['w']
    g.begin(state, m.routes, 0, 'carbon')
    event = dict(status='ERROR', conversation_id='saved', error=STREAM_RESET_ERROR)
    event.update(result)
    path = tmp_path/'transcript.jsonl'
    path.write_text(json.dumps({'event': 'result', 'result': event}))
    assert g.schedule(m, 'w', SimpleNamespace(transcript_path=path),
                      SimpleNamespace(category='infra_transient', resume_token='saved'))
    assert state.get('blocked_reason') == reason
    assert ('observations' in state['gemini_rotation']) == (reason is None)


@pytest.mark.parametrize('condition', ['idle', 'jobs', 'hold', 'active', 'protected', 'wrong_sid'])
def test_guard_rearms_exhausted_stream_reset_once(tmp_path, monkeypatch, condition):
    import worker_control

    monkeypatch.setattr(g, 'ROOT', tmp_path)
    monkeypatch.setattr(worker_control, 'has_jobs', lambda work: condition == 'jobs')
    m = Manager()
    m.run = tmp_path
    state = m.states['w']
    state.pop('worker_control')
    state.update(launches=1, status='blocked', blocked_reason='gemini_unclassified_failure')
    g.begin(state, m.routes, 0, 'carbon')
    path = g.latest_launch(m, 'w').transcript_path
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({'event': 'result', 'result': {
        'status': 'ERROR', 'conversation_id': 'other' if condition == 'wrong_sid' else 'saved',
        'finished_reason': 'error', 'response': '', 'error': STREAM_RESET_ERROR}}) + '\n')
    if condition == 'hold':
        state['worker_control_hold'] = {'session_id': 'saved', 'failure_category': 'owner_hold'}
    elif condition == 'active':
        m.active_sessions['w'] = object()
    elif condition == 'protected':
        state['blocked_reason'] = 'model_refusal'

    assert g.guard(m, 'w') == (condition in ('idle', 'jobs'))
    if condition in ('idle', 'jobs'):
        rotation = state['gemini_rotation']
        assert not rotation.get('await_idle')
        assert state['status'] == 'retrying' and state['token'] == 'saved'
        assert state['retry_total'] == 1 and rotation['scheduled_launch'] == 1
        assert g.choose(state, m.routes) == 0
        monkeypatch.setattr(worker_control, 'has_jobs', lambda work: False)
        assert g.guard(m, 'w') and state['retry_total'] == 1
    else:
        assert state['status'] == 'blocked' and 'retry_total' not in state


@pytest.mark.parametrize('condition', [
    'recovered', 'wrong_sid', 'wrong_launch', 'foreign_step', 'structured',
    'refusal', 'result_error', 'malformed', 'missing', 'wrong_stderr', 'jobs',
    'hold', 'active', 'orphan', 'native_pid', 'pending_tool', 'wrong_adoption',
    'paused', 'stopped', 'session_unavailable', 'ordinary_success',
])
def test_reclassify_only_proven_idle_wrapper_failure(tmp_path, monkeypatch, condition):
    import os
    import live_watchdog
    from common import pid_token, save
    from test_recovered_gemini_turn import recovered, step

    manager = Manager()
    manager.run = tmp_path
    persisted = []
    manager.persist = persisted.append
    state = manager.states['w']
    state.pop('worker_control')
    state.update(launches=12, status='continuing', blocked_reason='gemini_unclassified_failure',
                 last_process_group=424242, resumes=3)
    g.begin(state, manager.routes, 0, 'carbon')
    rotation = state['gemini_rotation']
    rotation_before = dict(rotation)
    path = g.latest_launch(manager, 'w').transcript_path
    runtime = path.parent.parent
    path.parent.mkdir(parents=True)
    adoption = dict(backend='gemini', session_id='saved', expected_token='saved', expected_launches=12)
    if condition == 'wrong_adoption':
        adoption['session_id'] = 'foreign'
    save(runtime / 'session-adoption.json', adoption)
    events = recovered()
    events[1]['step_update']['text_delta'] = 'Earlier reply.\n'
    if condition != 'ordinary_success':
        events.insert(-1, step('agent_response', 8, text_delta='\n'))
    for event in events:
        (event['step_update'] if 'step_update' in event else event['result'])['conversation_id'] = 'saved'
    result = events[-1]['result']
    if condition == 'wrong_sid':
        result['conversation_id'] = 'foreign'
    elif condition == 'wrong_launch':
        rotation['launch'] = 11
    elif condition == 'foreign_step':
        events[-2]['step_update']['conversation_id'] = 'foreign'
    elif condition == 'structured':
        events[4]['step_update']['error'] = {'message': 'Synthetic failure'}
    elif condition == 'refusal':
        result['stop_reason'] = 'refusal'
    elif condition == 'result_error':
        result['error'] = 'Synthetic failure'
    elif condition == 'hold':
        state['worker_control_hold'] = {'session_id': 'saved', 'failure_category': 'owner_hold'}
    elif condition == 'active':
        manager.active_sessions['w'] = object()
    elif condition == 'native_pid':
        save(runtime / 'live_input.json', {'pid': os.getpid(), 'token': pid_token(os.getpid())})
    elif condition == 'pending_tool':
        events[3]['step_update'].update(step_type='tool', state='ACTIVE')
    elif condition == 'paused':
        (runtime / 'PAUSE').touch()
    elif condition == 'stopped':
        (tmp_path / 'STOP').touch()
    elif condition == 'session_unavailable':
        state['session_unavailable'] = True
    elif condition == 'jobs':
        save(runtime / 'gpu-jobs' / 'active.json', {'pid': os.getpid(), 'token': pid_token(os.getpid())})
    monkeypatch.setattr(live_watchdog, 'group_has_work', lambda *args: condition == 'orphan')
    if condition != 'missing':
        path.write_text(('malformed\n' if condition == 'malformed' else '') +
                        ''.join(json.dumps(event) + '\n' for event in events))
    path.with_name('stderr.txt').write_text(
        'unrelated failure\n' if condition == 'wrong_stderr' else
        'Live CLI stopped: RuntimeError: Gemini turn failed\n')

    assert g.guard(manager, 'w') == (condition == 'recovered')
    assert state['token'] == 'saved' and state['launches'] == 12
    assert state['resumes'] == (0 if condition in ('missing', 'session_unavailable') else 3)
    assert (runtime / 'session-adoption.json').exists()
    if condition == 'recovered':
        assert state['status'] == 'continuing' and 'blocked_reason' not in state
        assert rotation == {**rotation_before, 'reclassified_launch': 12}
        assert g.guard(manager, 'w') and persisted == ['w']
    elif condition in ('wrong_sid', 'refusal'):
        assert state['blocked_reason'] == ('model_refusal' if condition == 'refusal' else 'session_identity_conflict')
        assert persisted == ['w']
    elif condition in ('missing', 'session_unavailable'):
        assert state['status'] == 'retrying' and 'blocked_reason' not in state
    else:
        assert state['blocked_reason'] == 'gemini_unclassified_failure'
        assert not persisted


@pytest.mark.parametrize('condition', [
    'recovered', 'pending_prior_tool', 'prior_foreign_sid', 'failed_prior_result',
    'duplicate_marker', 'marker_before_result', 'malformed_prior_line',
    'final_marker', 'final_error', 'final_structured_error', 'final_pending_tool',
    'final_partial', 'final_mismatch', 'final_foreign_sid', 'final_truncated',
])
def test_wrapper_reclassification_reads_complete_multi_turn_journal(tmp_path, condition):
    from test_recovered_gemini_turn import recovered, step

    def bind(event):
        payload = event.get('step_update', event.get('result'))
        payload['conversation_id'] = 'saved'
        return {'event': 'step_update', **event} if 'step_update' in event else event

    def result(text):
        return {'event': 'result', 'result': {'status': 'SUCCESS', 'response': text}}

    marker = {'type': 'turn.completed'}
    prior = [
        bind(step('user_input', 1)),
        bind(step('tool', 2, state='ACTIVE')),
        bind(step('tool', 2)),
        bind(step('agent_response', 3, text_delta='Prior turn.')),
        bind(result('Prior turn.')),
        marker,
    ]
    current = recovered()
    current[1]['step_update']['text_delta'] += '\n'
    current.insert(-1, step('agent_response', 8, text_delta='\n'))
    for event in current[:-1]:
        event['step_update']['step_index'] += 3
    current = [bind(event) for event in current]

    if condition == 'pending_prior_tool':
        prior.pop(2)
    elif condition == 'prior_foreign_sid':
        prior[4]['result']['conversation_id'] = 'other'
    elif condition == 'failed_prior_result':
        prior[4]['result']['status'] = 'ERROR'
    elif condition == 'duplicate_marker':
        prior.append(marker)
    elif condition == 'marker_before_result':
        prior.insert(-2, prior.pop())
    elif condition == 'final_marker':
        current.append(marker)
    elif condition == 'final_error':
        current.append(bind(step('error_message', 12)))
    elif condition == 'final_structured_error':
        current[4]['step_update']['error'] = {'message': 'Synthetic failure'}
    elif condition == 'final_pending_tool':
        current.insert(-1, bind(step('tool', 12, state='ACTIVE')))
    elif condition == 'final_partial':
        current[-2]['step_update']['state'] = 'ACTIVE'
    elif condition == 'final_mismatch':
        current[-1]['result']['response'] = 'Only some of the text.'
    elif condition == 'final_foreign_sid':
        current[-1]['result']['conversation_id'] = 'other'

    transcript = tmp_path / 'transcript.jsonl'
    journal = ''.join(json.dumps(event) + '\n' for event in prior + current)
    if condition == 'malformed_prior_line':
        journal = '{malformed}\n' + journal
    elif condition == 'final_truncated':
        journal = journal[:-1]
    transcript.write_text(journal)
    transcript.with_name('stderr.txt').write_text('Live CLI stopped: RuntimeError: Gemini turn failed\n')
    assert g.recovered_wrapper_turn(SimpleNamespace(transcript_path=transcript), 'saved') == (
        condition == 'recovered')


@pytest.mark.parametrize('primary_status', [503, 400, 499], ids=['http503', 'empty400', 'unknown'])
def test_backup_native_file_read_after_primary_failure_and_restart(tmp_path, monkeypatch, primary_status):
    """Use the real controller lifecycle and a disposable CLI with local HTTP endpoints."""
    import http.server
    import threading
    import sys
    from test_antigravity import config, environment, drain
    from test_gemini_outage import EMPTY
    from common import read, save
    from main import prepare_workspaces
    from recovery import ResearchManager
    monkeypatch.setattr(g,'ROOT',tmp_path)
    accounts=[]
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.path == '/v1beta/models/gemini-4-neon:streamGenerateContent'
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            assert body['generationConfig']['thinkingConfig'] == {'thinkingLevel': 'XHIGH'}
            accounts.append(self.server.status)
            self.send_response(self.server.status)
            self.end_headers()
            self.wfile.write(b'view_file')
        def log_message(self,*args): pass
    servers=[]
    for status in (primary_status,200,503):
        server=http.server.ThreadingHTTPServer(('127.0.0.1',0),Handler)
        server.status=status
        threading.Thread(target=server.serve_forever,daemon=True).start()
        servers.append(server)
    try:
        c=config(tmp_path);env=environment(tmp_path); worker='gemini_1'
        c['gemini_context_tokens']=300000
        urls=[f'http://127.0.0.1:{server.server_port}' for server in servers]
        env.update(RSTATION_WORKER_GEMINI_BASE_URL=urls[0],
                   RSTATION_WORKER_GEMINI_BACKUP_API_KEY='b;c',
                   RSTATION_WORKER_GEMINI_BACKUP_BASE_URL=';'.join(urls[1:]))
        Path(env['ANTIGRAVITY_BIN_PATH']).write_text('#!'+sys.executable+'\n'
            + f'EMPTY = {EMPTY!r}\n' + """
import json, os, pathlib, sys, urllib.request, urllib.error
def emit(event): print(json.dumps(event), flush=True)
sid='test-saved'
if pathlib.Path('sample-launched').exists():
    assert sys.argv[sys.argv.index('--conversation')+1]==sid
pathlib.Path('sample-launched').touch()
emit({'event':'init','conversation_id':sid})
try:
    url = os.environ['GOOGLE_GEMINI_BASE_URL']+'/v1beta/models/gemini-4-neon:streamGenerateContent'
    body = b'{"generationConfig":{"thinkingConfig":{"thinkingBudget":-1}}}'
    assert urllib.request.urlopen(urllib.request.Request(url, body)).read()==b'view_file'
except urllib.error.HTTPError as exc:
    error = {400: EMPTY, 499: 'Error 400: Novel relay protocol failure'}.get(exc.code, 'HTTP '+str(exc.code))
    emit({'event':'result','result':{'conversation_id':sid,'status':'ERROR',
                                   'finished_reason':'error','response':'','error':error}})
    sys.exit(1)
answer=pathlib.Path('sample').read_text()
emit({'step_update':{'conversation_id':sid,'step_type':'tool','state':'DONE','tool_name':'view_file','tool_info':{'output':answer}}})
emit({'event':'result','result':{'conversation_id':sid,'status':'SUCCESS','response':answer}})
""")
        save(tmp_path/'run.json',c);prepare_workspaces(tmp_path,c)
        (tmp_path/worker/'sample').write_text('blue skua')
        for i in range(3):
            m=ResearchManager(tmp_path,c,env)
            try:
                m.states[worker]['next']=0
                assert m.launch_cli_job(worker)
                drain(m)
                assert m.states[worker]['token']=='test-saved'
                if i < 2 and primary_status in (400, 499):
                    state = m.states[worker]
                    assert state['status'] == 'retrying' and state['next'] > g.time.time()
                    assert state['gemini_outage']['launch'] == 1
                    assert state['retry_total'] == i + 1
            finally:m.close()
        state=read(tmp_path/worker/'.runtime/state.json')
        assert accounts==[primary_status,primary_status,200]
        assert state['last_response_excerpt']=='blue skua'
        assert 'gemini_outage' not in state and state['spawn'] == 1
        rot=state['gemini_rotation']
        assert rot['model_observations'][rot['model']][rot['enabled'][0]]['http_status']==(400 if primary_status == 499 else primary_status)
        assert rot['observations'][rot['enabled'][1]]['status']=='working'
        assert not rot['exhausted']
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()


@pytest.mark.parametrize('output', ['Error: no such file', 'Command exited with code 2', '{"exitCode":1}',
                                    {'error':'no permission'}, {'success': False}])
def test_done_tool_with_failed_output_is_not_recovery(output):
    assert not g.successful_tool({'step_type':'tool','state':'DONE',
                                 'tool_info':{'name':'run_command','output':output}})


@pytest.mark.skipif(not __import__('os').environ.get('RSTATION_TEST_ANTIGRAVITY_BIN'), reason='requires native agy')
def test_real_agy_fails_primary_then_reads_with_backup(tmp_path, monkeypatch):
    import http.server
    import os
    import secrets
    import threading
    import time
    from common import save
    from main import prepare_workspaces
    from recovery import ResearchManager
    from test_antigravity import config
    monkeypatch.setattr(g,'ROOT',tmp_path)
    worker='gemini_1'
    sample=tmp_path/worker/'sample.txt'
    secret=secrets.token_hex(12)
    returned=[]
    class API(http.server.BaseHTTPRequestHandler):
        def log_message(self,*args): pass
        def do_POST(self):
            body=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            functions=[f['name'] for t in body.get('tools',[]) for f in t.get('functionDeclarations',[])]
            if functions and self.server.fails:
                code=400
                payload=json.dumps({'error':{'code':400,'message':'API key not valid. Please pass a valid API key.',
                                             'status':'INVALID_ARGUMENT'}}).encode()
                content_type='application/json'
            else:
                code=200
                responses=[p['functionResponse'] for turn in body.get('contents',[]) for p in turn.get('parts',[]) if 'functionResponse' in p]
                if functions and not any(r.get('name') in ('view_file','read_file') for r in responses):
                    name=next(n for n in functions if n in ('read_file','view_file'))
                    args={'StartLine':1,'EndLine':1}
                    if name == 'read_file':
                        args['Path']=str(sample)
                    else:
                        args.update(AbsolutePath=str(sample),toolSummary='Read fixture',toolAction='Reading fixture')
                    parts=[{'functionCall':{'name':name,'args':args}}]
                elif functions and any(secret in json.dumps(r) for r in responses):
                    parts=[{'text':secret}]
                    returned.append(True)
                else: parts=[{'text':'fixture title'}]
                response={'candidates':[{'content':{'role':'model','parts':parts},'finishReason':'STOP'}],
                          'usageMetadata':{'promptTokenCount':100,'candidatesTokenCount':10}}
                streaming='streamGenerateContent' in self.path
                payload=(('data: '+json.dumps(response)+'\n\n') if streaming else json.dumps(response)).encode()
                content_type='text/event-stream' if streaming else 'application/json'
            self.send_response(code)
            self.send_header('Content-Type',content_type)
            self.send_header('Content-Length',str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
    servers=[]
    for fails in (True,False):
        server=http.server.ThreadingHTTPServer(('127.0.0.1',0),API)
        server.fails=fails
        threading.Thread(target=server.serve_forever,daemon=True).start()
        servers.append(server)
    try:
        urls=[f'http://127.0.0.1:{srv.server_port}' for srv in servers]
        env={'PATH':os.environ['PATH'],'ANTIGRAVITY_BIN_PATH':os.environ['RSTATION_TEST_ANTIGRAVITY_BIN'],
             'RSTATION_WORKER_GEMINI_API_KEY':'fixture-first','RSTATION_WORKER_GEMINI_BASE_URL':urls[0],
             'RSTATION_WORKER_GEMINI_BACKUP_API_KEY':'fixture-second','RSTATION_WORKER_GEMINI_BACKUP_BASE_URL':urls[1]}
        c=config(tmp_path);c.update(gemini_context_tokens=300000,model_api_proxy='direct')
        save(tmp_path/'run.json',c);prepare_workspaces(tmp_path,c)
        sample.write_text(secret)
        tokens=[];indexes=[]
        for i in range(3):
            m=ResearchManager(tmp_path,c,env)
            try:
                m.states[worker]['next']=0
                assert m.launch_cli_job(worker)
                indexes.append(m.states[worker]['route_index'])
                deadline=time.monotonic()+35
                while m.active_sessions and time.monotonic()<deadline:
                    m.poll_cli_jobs(); time.sleep(.05)
                assert not m.active_sessions
                state=m.states[worker]
                tokens.append(state['token'])
                assert state['status']==('retrying' if i<2 else 'continuing')
            finally:m.close()
        assert tokens[0] and len(set(tokens))==1
        assert indexes==[0,0,1] and returned
        assert state['last_response_excerpt'].rstrip('\n')==secret
        rotation=state['gemini_rotation']
        assert rotation['observations'][rotation['enabled'][0]]['http_status']==400
        assert rotation['observations'][rotation['enabled'][1]]['status']=='working'
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()


@pytest.mark.parametrize('mismatch',['sid','launch','unrelated','none'])
def test_legacy_invalid_tool_result_rearms_exact_launch_once(tmp_path,mismatch):
    m=Manager();m.run=tmp_path
    state=m.states['w'];state.pop('worker_control')
    state.update(launches=3079,blocked_reason='gemini_unclassified_failure')
    g.begin(state,m.routes,0,'carbon')
    rot=state['gemini_rotation']
    message='agent executor error: generating and executing: Error 400, Message: INVALID_TOOL_RESULT, Status: INVALID_ARGUMENT, Details: []'
    result={'conversation_id':'other' if mismatch=='sid' else 'saved','status':'ERROR',
            'error':'Error 400: invalid argument' if mismatch=='unrelated' else message}
    path=tmp_path/'w/.runtime/launch_003079/transcript.jsonl'
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({'event':'result','result':result}))
    if mismatch=='launch':rot['launch']=3078
    assert g.guard(m,'w') == (mismatch in ('none', 'unrelated'))
    if mismatch in ('sid', 'launch'):
        assert state['blocked_reason']==('session_identity_conflict' if mismatch == 'sid' else 'gemini_unclassified_failure')
        assert 'observations' not in rot
        return
    assert rot['next_key']==g.key_id(m.routes[1 if mismatch == 'none' else 0])
    assert rot['observations'][g.key_id(m.routes[0])]['http_status']==400
    assert state['status']=='retrying' and state['token']=='saved'
    assert g.guard(m,'w') and state['retry_total']==1


@pytest.mark.parametrize(('http','message','category','outcome'),[
    (400,'{"error":"模型已停用，请选择其他模型"}','infra_transient','rotate'),
    (404,'models/carbon is not found for API version v1beta, or is not supported for generateContent. Call ListModels to see the list of available models and their supported methods.','infra_transient','rotate'),
    (404,'{"error":{"message":"Model carbon not found"}}','infra_transient','rotate'),
    (404,'models/different-model not found','infra_transient','retry'),
    (404,'session not found','session_unavailable','retry'),
    (404,'model safety refusal','model_refusal','model_refusal'),
    (404,'tool result mentions model not found','infra_transient','retry')])
def test_model_unavailable_is_a_route_failure_only(tmp_path,http,message,category,outcome):
    m=Manager(); m.run=tmp_path
    state=m.states['w']; state.update(launches=3424)
    g.begin(state,m.routes,0,'carbon')
    path=tmp_path/'transcript.jsonl'
    result=dict(status='ERROR',conversation_id='saved',
                error=f'agent executor error: generating and executing: Error {http}, Message: {message}, Status: {http} Bad Request, Details: []')
    path.write_text(json.dumps({'event':'result','result':result}))
    assert g.schedule(m,'w',SimpleNamespace(transcript_path=path),SimpleNamespace(category=category,resume_token='saved'))
    rot=state['gemini_rotation']
    if outcome in ('rotate', 'retry'):
        assert rot['next_key']==g.key_id(m.routes[1 if outcome == 'rotate' else 0])
        assert rot['observations'][g.key_id(m.routes[0])]['http_status']==http
        assert state['token']=='saved' and rot['model']=='carbon'
    else:
        assert state['blocked_reason']==outcome and 'observations' not in rot
