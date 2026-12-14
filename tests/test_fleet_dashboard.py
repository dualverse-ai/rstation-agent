from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime,timezone
import json
from pathlib import Path
import sqlite3
import sys
import threading
from types import SimpleNamespace
import urllib.request
import urllib.error
from uuid import uuid4
sys.path.insert(0,str(Path(__file__).resolve().parents[1] / 'src'))
import pytest
from fleet_collect import collect
from fleet_dashboard import health,Store,handler,ThreadingHTTPServer


def row(**kw):
 return {'id':'one','run':'run','worker':'gemini_1','host':'test-host-4','state':'running','sampled_at':20000,'last_response':19900,'last_tool':None,'foreground_job':False,'intentional_stop':False,'family':'gemini','model':'carbon','route':1,'started_at':19800,'gpu':[],**kw}


@pytest.mark.parametrize('change,expected',[
 ({},'working'),({'last_response':5000},'transient_error'),({'last_response':None},'transient_error'),
 ({'sampled_at':19000},'transient_error'),({'state':'retrying'},'transient_error'),({'state':'blocked'},'transient_error'),
 ({'state':'paused'},'transient_error'),({'state':'paused','intentional_stop':True},'intentional'),
 ({'last_response':16000,'foreground_job':True},'transient_error'),({'last_response':16000},'transient_error'),
 ({'last_response':None,'last_tool':19900},'working'),({'process_alive':True,'last_response':5000},'transient_error')])
def test_health_uses_work_not_process(change,expected):assert health(row(**change),20000)[0]==expected


def test_collector_exports_no_credentials_or_conversation(tmp_path):
 root=tmp_path/'toolkit';run=root/'agent_data/run';rt=run/'gemini_1/.runtime';rt.mkdir(parents=True)
 (run/'run.json').write_text(json.dumps({'workers':[{'name':'gemini_1','kind':'gemini','model':'carbon'}],'problem':'math','secret':'NEVER_EXPORT','storage_gb':50}))
 (rt/'state.json').write_text(json.dumps({'status':'retrying','last_response':1,'last_error':'HTTP 429 NEVER_EXPORT secret research','last_response_excerpt':'NEVER_EXPORT','token':'NATIVE-SECRET'}))
 (rt/'operator_messages.json').write_text(json.dumps({'messages':[{'text':'NEVER_EXPORT','status':'queued','source':'secret'}]}))
 (rt/'PAUSE').touch()
 result=collect([str(root)],'test-host-4');text=json.dumps(result)
 assert 'NEVER_EXPORT' not in text and 'NATIVE-SECRET' not in text and 'secret research' not in text
 w=result['workers'][0];assert w['pending_messages']==1 and not w['intentional_stop']
 assert w['error']['http_status']==429


@pytest.fixture
def direct_worker(tmp_path,monkeypatch):
 import fleet_collect as collector
 now=100000
 root=tmp_path/'toolkit';run=root/'agent_data'/'example';work=run/'researcher'
 runtime=work/'.runtime';slot=runtime/'operator_api_example';slot.mkdir(parents=True)
 sid=str(uuid4());model='example-model';route='example_route'
 def write(path,data):path.write_text(json.dumps(data))
 write(run/'run.json',{'workers':[{'name':work.name,'kind':'gemini','model':model}]})
 state={'status':'paused','started':now-1000,'last_response':now-900,'last_tool_completed':now-800}
 write(runtime/'state.json',state)
 (runtime/'PAUSE').touch()
 (run.parent/'providers.env').write_text('GEMINI_PROVIDERS=example_route\n')
 receipt=dict(cwd=str(work),slot=str(slot),worker=work.name,pid=100,pid_token='1000',
              sid=sid,model=model,route=route,time_utc=now-120,
              command=['example-cli','--model',model,'--conversation',sid])
 write(slot/'operator.json',receipt)
 write(slot/'provider-route.json',{'provider':route})
 def iso(at):return datetime.fromtimestamp(at,timezone.utc).isoformat().replace('+00:00','Z')
 init=dict(event='init',conversation_id=sid,init=dict(cwd=str(work),model=model))
 completion=dict(step_update=dict(conversation_id=sid,step_type='tool',tool_name='run_command',
                 step_index=1,state='DONE',tool_info={'output':f'Created At: {iso(now-60)}\n'
                 f'Completed At: {iso(now-30)}\nCommand exited with code 0.\n\nprivate fixture output'}))
 transcript=slot/'transcript.jsonl'
 transcript.write_text(json.dumps(init)+'\n'+json.dumps(completion)+'\n')
 database=work/'.home/.gemini/antigravity-cli/conversations'/(sid+'.db')
 database.parent.mkdir(parents=True)
 with closing(sqlite3.connect(database)) as connection, connection:
  connection.execute('CREATE TABLE steps (idx INTEGER, status INTEGER, step_type INTEGER, step_payload BLOB)')
 monkeypatch.setattr(collector.time,'time',lambda:now)
 live={100:{'parent':1}}
 monkeypatch.setattr(collector,'_direct_process_identity',lambda pid,token:live.get(pid,False))
 monkeypatch.setattr(collector,'_direct_process_matches',lambda pid,token,cwd,command=None:pid in live)
 return SimpleNamespace(now=now,root=root,work=work,runtime=runtime,slot=slot,receipt=receipt,
                        state=state,write=write,database=database,live=live,transcript=transcript,
                        snapshot=lambda:collect([str(root)],'worker.example'))


def test_direct_completion_requires_persisted_step_and_stays_out_of_provider_outcomes(direct_worker,tmp_path):
 from fleet_dashboard import provider_attempts
 worker=direct_worker
 assert worker.snapshot()['workers'][0]['last_tool'] is None
 with closing(sqlite3.connect(worker.database)) as connection, connection:
  connection.execute('INSERT INTO steps VALUES (1,3,1,?)',(b'fixture',))
 snapshot=worker.snapshot();sample=snapshot['workers'][0]
 assert sample['state']=='running' and sample['last_tool']==worker.now-30
 assert sample['last_response'] is None and sample['managed_history_last_response']==worker.state['last_response']
 assert sample['provider_key_id']=='named:gemini:example_route'
 assert list(provider_attempts([sample],worker.now))==[]
 exported=json.dumps(sample['direct_supervision'])
 for private_value in ('private fixture output',worker.receipt['sid'],str(worker.slot),'pid_token','example-cli'):
  assert private_value not in exported
 store=Store(tmp_path/'dashboard');store.record(snapshot)
 displayed=store.view(worker.now)['workers'][0]
 assert displayed['health']=='working' and displayed['attention_basis']=='native_tool_completion'
 assert displayed['attention_since']==worker.now-30


@pytest.mark.parametrize('fault',['second_owner','route_conflict','partial_record','another_session','managed_hold'])
def test_direct_owner_fails_closed(direct_worker,fault):
 worker=direct_worker
 if fault=='second_owner':
  slot=worker.runtime/'operator_api_other';slot.mkdir()
  worker.write(slot/'operator.json',dict(worker.receipt,slot=str(slot),pid=101))
  worker.live[101]={'parent':1}
 elif fault=='route_conflict':
  worker.write(worker.slot/'provider-route.json',{'provider':'other_route'})
 elif fault=='managed_hold':
  worker.write(worker.runtime/'state.json',dict(worker.state,session_unavailable=True))
 else:
  with worker.transcript.open('a') as stream:
   stream.write('{' if fault=='partial_record' else json.dumps({'conversation_id':str(uuid4())})+'\n')
 sample=worker.snapshot()['workers'][0]
 assert sample['state']=='paused' and 'direct_supervision' not in sample


@pytest.mark.parametrize('fault',[None,'expired','unrelated_process','wrong_command','completed'])
def test_direct_active_command_requires_matching_live_descendant(direct_worker,monkeypatch,fault):
 import fleet_collect as collector
 worker=direct_worker
 sid=worker.receipt['sid']
 command='printf example'
 active=dict(conversation_id=sid,step_type='tool',tool_name='run_command',
             step_index=2,state='RUNNING',tool_info={'parameters':{'CommandLine':command}})
 with worker.transcript.open('a') as stream:
  stream.write(json.dumps({'step_update':active})+'\n')
  if fault=='completed':
   stream.write(json.dumps({'step_update':dict(active,state='DONE')})+'\n')
 worker.live[101]={'parent':1 if fault=='unrelated_process' else 100}
 metadata=dict(sid=sid,step=2,process_pid=101,process_start_token='90',
               timeout_seconds=10 if fault=='expired' else 60)
 worker.write(worker.slot/'operator.json',dict(worker.receipt,active_command=metadata))
 monkeypatch.setattr(collector,'process_info',lambda pid:None)
 monkeypatch.setattr(collector,'process_args',
                     lambda proc:[b'bash',b'-c',b'printf other' if fault=='wrong_command' else command.encode()])
 monkeypatch.setattr(Path,'readlink',lambda path:Path('bash'))
 monkeypatch.setattr(collector.time,'clock_gettime',lambda clock:120)
 monkeypatch.setattr(collector.os,'sysconf',lambda key:1)
 evidence=worker.snapshot()['workers'][0]['direct_supervision']['active_command']
 if fault:
  assert evidence is None
 else:
  assert evidence['started_at']==worker.now-30 and evidence['expires_at']==worker.now+30


@pytest.mark.parametrize('age,accepted',[(300,True),(301,False)])
def test_direct_supervisor_requires_fresh_receipt_for_completed_launch(direct_worker,age,accepted):
 worker=direct_worker
 worker.live.clear();worker.live[101]={'parent':1}
 worker.receipt['time_utc']=worker.now-600
 worker.write(worker.slot/'operator.json',worker.receipt)
 with worker.transcript.open('a') as stream:
  stream.write(json.dumps({'event':'result','result':{'status':'SUCCESS'}})+'\n')
 worker.write(worker.runtime/'operator_api_supervisor.json',
              dict(version=1,workspace=str(worker.work),slot=str(worker.slot),pid=101,pid_token='1001',
                   sid=worker.receipt['sid'],model=worker.receipt['model'],route=worker.receipt['route'],
                   status='waiting',updated_at=worker.now-age))
 sample=worker.snapshot()['workers'][0]
 assert sample['state']==('waiting' if accepted else 'paused')
 assert ('direct_supervision' in sample)==accepted


def test_direct_history_and_command_expiry_preserve_owner_bound_clocks(tmp_path):
 store=Store(tmp_path/'dashboard')
 first=100000
 command=dict(identity='example-command',started_at=first-15,expires_at=first+120)
 direct=dict(owner='example-owner',active_command=command)
 common=dict(host='worker.example',installation='fixture',started_at=first-900)
 def record(at,**fields):
  sample=row(**(common|dict(sampled_at=at,last_response=None)|fields))
  store.record(dict(host=sample['host'],sampled_at=at,workers=[sample]))
  return store.view(at)['workers'][0]
 current=record(first,direct_supervision=direct,process_alive=True)
 assert current['health']=='working' and current['attention_since']==first-15
 assert 'identity' not in current['direct_supervision']['active_command']
 expired=store.view(first+120)['workers'][0]
 assert expired['health']=='transient_error' and 'active_command' not in expired['direct_supervision']
 store.failed(common['host'])
 failed=store.view(first+1)['workers'][0]
 assert failed['health']=='transient_error' and 'active_command' not in failed['direct_supervision']
 gap=record(first+130,state='paused',process_alive=False,last_response=first-100)
 assert gap['last_response'] is None and gap['attention_since']==first-15
 assert gap['managed_history_last_response']==first-100
 assert gap['health']=='transient_error' and gap['direct_history']
 renewed=dict(command,started_at=first+130,expires_at=first+300)
 same_owner=record(first+140,direct_supervision=dict(direct,active_command=renewed),process_alive=True)
 assert same_owner['health']=='transient_error' and same_owner['attention_since']==first-15
 successor=record(first+150,direct_supervision={'owner':'other-owner'},process_alive=True)
 assert successor['attention_since']==first+150 and not successor.get('direct_history')
 managed=record(first+160,state='running',process_alive=True,last_response=first+159)
 assert managed['attention_since']==first+159 and managed['attention_basis']=='model_response'


def test_collector_blocked_reason_survives_store(tmp_path):
 root=tmp_path/'kit';run=root/'agent_data/run'
 states={
  'model_refusal':{'status':'blocked','blocked_reason':'model_refusal'},
  'identity_conflict':{'status':'blocked','blocked_reason':'session_identity_conflict'},
  'unblocked':{'status':'running'},
  'empty':{'status':'running','blocked_reason':''},
  'invalid_type':{'status':'running','blocked_reason':7},
  'free_text':{'status':'blocked','blocked_reason':'private diagnostic text'},
 }
 for name,state in states.items():
  rt=run/name/'.runtime';rt.mkdir(parents=True)
  (rt/'state.json').write_text(json.dumps(state))
 (run/'run.json').write_text(json.dumps({'workers':[{'name':name,'kind':'codex'} for name in states]}))
 expected={'model_refusal':'model_refusal','identity_conflict':'session_identity_conflict',
           'unblocked':None,'empty':None,'invalid_type':None,'free_text':None}
 snapshot=collect([str(root)],'worker-a')
 assert {w['worker']:w['blocked_reason'] for w in snapshot['workers']}==expected
 store=Store(tmp_path/'db');store.record(snapshot)
 assert {w['worker']:w['blocked_reason'] for w in store.view()['workers']}==expected


@pytest.mark.parametrize('status,age,native_live,expected',[
 ('retrying',1261,False,21),('retrying',1261,True,None),
 ('running',1261,False,None),('retrying',899,False,None),
 ('retrying',900,False,None),('retrying',901,False,15),
 ('retrying',-1,False,None),('retrying',None,False,None),
])
def test_retry_overdue_minutes(tmp_path,monkeypatch,status,age,native_live,expected):
 import fleet_collect as f
 now=20000
 monkeypatch.setattr(f.time,'time',lambda:now)
 monkeypatch.setattr(f,'alive',lambda pid,token:pid==100 or (pid==101 and native_live))
 root=tmp_path/'kit';run=root/'agent_data/run';rt=run/'codex_1/.runtime';rt.mkdir(parents=True)
 (run/'run.json').write_text(json.dumps({'workers':[{'name':'codex_1','kind':'codex'}]}))
 (run/'controller.json').write_text(json.dumps({'pid':100,'token':'controller'}))
 state={'status':status,'pid':101,'pid_token':'worker','next':now-age if age is not None else 0}
 (rt/'state.json').write_text(json.dumps(state))
 snapshot=collect([str(root)],'worker-a')
 assert snapshot['workers'][0]['retry_overdue_minutes']==expected
 store=Store(tmp_path/'db');store.record(snapshot)
 assert store.view(now)['workers'][0]['retry_overdue_minutes']==expected


def test_stale_rows_history_gaps_and_coverage(tmp_path):
 store=Store(tmp_path/'db')
 for at in (19000,19120,19900):store.record({'host':'test-host-4','sampled_at':at,'workers':[row(sampled_at=at,last_response=1)]})
 v=store.view(20000);w=v['workers'][0]
 assert 0<w['observed_hours']<.04 and w['stalled_hours']==w['observed_hours']
 assert any(x is None for x in w['history'])
 assert store.view(20301)['workers'][0]['health']=='transient_error'
 assert store.view(20301)['hosts'][0]['stale']


def test_route_panel_does_not_credit_previous_route_work(tmp_path):
 store=Store(tmp_path/'db');store.record({'host':'test-host-4','sampled_at':20000,'workers':[row(last_response=19000,started_at=19900)]})
 assert store.view(20000)['providers'][0]['last_success'] is None


def test_concurrent_writer_reader(tmp_path):
 store=Store(tmp_path/'db');errors=[]
 def writer():
  try:
   for n in range(30):store.record({'host':'test-host-4','sampled_at':20000+n,'workers':[row(sampled_at=20000+n)]})
  except Exception as e:errors.append(e)
 t=threading.Thread(target=writer);t.start()
 for _ in range(30):store.view(20050)
 t.join();assert not errors
 assert len(store.view(20050)['workers'])==1


def test_http_read_only_loopback_host_guard_and_no_cors(tmp_path):
 store=Store(tmp_path/'db');server=ThreadingHTTPServer(('127.0.0.1',0),handler(store));t=threading.Thread(target=server.serve_forever);t.start()
 url='http://127.0.0.1:'+str(server.server_port)
 try:
  with urllib.request.urlopen(url+'/api/snapshot') as r:
   assert r.status==200 and 'Access-Control-Allow-Origin' not in r.headers
   assert "frame-ancestors 'none'" in r.headers['Content-Security-Policy']
  for asset,mime in [('/icon.svg','image/svg+xml'),('/favicon.ico','image/x-icon')]:
   with urllib.request.urlopen(url+asset) as response:
    assert response.status==200 and response.headers['Content-Type'].startswith(mime)
    assert response.read()
  for request in [urllib.request.Request(url,headers={'Host':'evil.example'}),urllib.request.Request(url+'/api/start',method='POST'),urllib.request.Request(url+'/../fleet_dashboard.py')]:
   with pytest.raises(urllib.error.HTTPError):urllib.request.urlopen(request)
 finally:server.shutdown();server.server_close();t.join()


def test_http_snapshot_shares_cold_and_warm_builds_and_refreshes_health(tmp_path,monkeypatch):
 import fleet_dashboard as f
 now=1_000_000
 clock=SimpleNamespace(time=lambda:now,monotonic=lambda:now)
 monkeypatch.setattr(f,'time',clock)
 store=Store(tmp_path/'db')
 sampled_at=now-299
 route=dict(id='fixture-route',name='Fixture route',family='gemini',enabled=True)
 store.record({'host':'test-host-4','sampled_at':sampled_at,'workers':[
     row(sampled_at=sampled_at,started_at=now-700,last_response=now-599,provider_key_id=route['id']),
     row(id='two',sampled_at=sampled_at,last_response=now-f.ATTENTION_SECONDS+1)],'provider_keys':[route]})
 build_started=threading.Event()
 release_build=threading.Event()
 builds=[]
 original_view=store.view
 def view():
  builds.append(now)
  if len(builds)==1:
   build_started.set()
   assert release_build.wait(5)
  return original_view()
 monkeypatch.setattr(store,'view',view)
 gpu_url='http://localhost:12345/'
 server=ThreadingHTTPServer(('127.0.0.1',0),handler(store,gpu_url))
 thread=threading.Thread(target=server.serve_forever)
 thread.start()
 url=f'http://127.0.0.1:{server.server_port}'
 def get(path):
  with urllib.request.urlopen(url+path,timeout=5) as response:
   return response.read()
 def burst(pool):
  start=threading.Barrier(5)
  def poll():
   start.wait(5)
   return get('/api/snapshot')
  replies=[pool.submit(poll) for _ in range(4)]
  start.wait(5)
  return replies
 try:
  with ThreadPoolExecutor(max_workers=4) as pool:
   try:
    cold=burst(pool)
    assert build_started.wait(5)
    assert get('/')
   finally:
    release_build.set()
   body=cold[0].result(5)
   assert all(reply.result(5)==body for reply in cold)
   assert all(reply.result(5)==body for reply in burst(pool))
   assert builds==[now]
   snapshot=json.loads(body)
   assert snapshot['gpu_pool_url']==gpu_url
   assert not snapshot['hosts'][0]['stale'] and snapshot['counts']['working']==1
   assert snapshot['need_attention']==0
   outcome=snapshot['provider_keys'][0]['latest_outcome']
   assert outcome==dict(at=now-599,expires_at=now+1,status='working')
   assert snapshot['now']<=outcome['expires_at']
   now+=f.SNAPSHOT_CACHE_SECONDS+1
   refreshed=json.loads(get('/api/snapshot'))
   assert len(builds)==2 and refreshed['now']==now
   assert refreshed['hosts'][0]['stale'] and refreshed['counts']['working']==0
   assert refreshed['need_attention']==1
   assert refreshed['provider_keys'][0]['latest_outcome']==outcome
   assert refreshed['now']>outcome['expires_at']
 finally:
  server.shutdown();server.server_close();thread.join()


@pytest.fixture
def snapshot_poll(tmp_path,monkeypatch):
 import fleet_dashboard as f
 monkeypatch.setattr(f,'time',SimpleNamespace(time=lambda:20000,monotonic=lambda:100))
 store=Store(tmp_path/'db')
 with ThreadingHTTPServer(('127.0.0.1',0),handler(store)) as server:
  thread=threading.Thread(target=server.serve_forever,kwargs={'poll_interval':.01})
  thread.start()
  def get():
   with urllib.request.urlopen(f'http://127.0.0.1:{server.server_port}/api/snapshot',timeout=10) as response:
    return json.load(response)
  try:yield store,get
  finally:server.shutdown();thread.join()


def test_snapshot_cache_invalidates_after_record_profile_and_failed(snapshot_poll):
 store,get=snapshot_poll
 assert get()['workers']==[]
 store.record({'host':'test-host-4','sampled_at':20000,'workers':[row(handle='fixture-user')]})
 recorded=get()
 assert recorded['workers'][0]['handle']=='fixture-user'
 assert recorded['workers'][0]['papers_total'] is None
 store.profile('fixture-user',{'papers_total':2})
 profiled=get()
 assert profiled['workers'][0]['papers_total']==2
 assert profiled['hosts'][0]['error'] is None
 store.failed('test-host-4')
 assert get()['hosts'][0]['error']=='collection_failed'


def test_snapshot_cache_cannot_reuse_a_build_racing_a_write(snapshot_poll,monkeypatch):
 import fleet_dashboard as f
 store,get=snapshot_poll
 host='test-host-4'
 store.record({'host':host,'sampled_at':20000,'workers':[row()]})
 serializing=threading.Event()
 release=threading.Event()
 def dumps(value):
  if 'counts' in value and not serializing.is_set():
   serializing.set()
   assert release.wait(10)
  return json.dumps(value)
 monkeypatch.setattr(f,'json',SimpleNamespace(dumps=dumps,loads=json.loads))
 with ThreadPoolExecutor(max_workers=3) as pool:
  first=pool.submit(get)
  try:
   assert serializing.wait(5)
   # Commit while the handler still holds its snapshot build lock.
   pool.submit(store.failed,host).result(5)
   second=pool.submit(get)
  finally:
   release.set()
  first.result(5)
  assert second.result(5)['hosts'][0]['error']=='collection_failed'
 assert get()['hosts'][0]['error']=='collection_failed'


def test_snapshot_history_hour_and_daily_interval_boundaries(tmp_path):
 store=Store(tmp_path/'db')
 hour=200*3600
 now=hour+1800
 cutoff=now-86400
 store.record({'host':'test-host-4','sampled_at':now,'workers':[row(sampled_at=now,last_response=now-1,state='blocked')]})
 oldest=now-7*86400
 with store.connect() as con:
  con.executemany('INSERT INTO samples(worker,at,health,gpus) VALUES(?,?,?,?)',[
      ('retired',oldest-1,'working',0),('retired',oldest,'working',0),
      ('one',hour-167*3600-.001,'working',0),('one',hour-167*3600,'needs_attention',0),
      ('one',cutoff-300,'needs_attention',2),('one',cutoff,'working',1),
      ('one',cutoff+120,'transient_error',0),('one',cutoff+421,'working',0),
      ('one',hour-3600,'transient_error',0),('one',hour-.001,'intentional',0),
      ('one',hour+3600,'working',0)])
 snapshot=store.view(now)
 worker=snapshot['workers'][0]
 assert snapshot['history_start']==oldest
 assert len(worker['history'])==168
 assert worker['history'][0]=='down' and worker['history'][-25]=='working'
 assert worker['history'][-2:] == ['intentional','degraded']
 assert worker['observed_hours']==420/3600
 assert worker['stalled_hours']==300/3600
 assert worker['gpu_hours']==pytest.approx(720/3600)


def test_account_name_and_unknown_route(tmp_path):
 root=tmp_path/'kit';run=root/'agent_data/run';work=run/'gemini_1';(work/'.rstation').mkdir(parents=True)
 (run/'run.json').write_text(json.dumps({'workers':[{'name':'gemini_1','kind':'gemini'}]}))
 (work/'.rstation/credentials.json').write_text(json.dumps({'api_key':'DO_NOT_EXPORT','agent_name':'noether_schema'}))
 data=collect([str(root)],'test-host-6');w=data['workers'][0]
 assert w['handle']=='noether_schema' and w['route'] is None
 assert 'DO_NOT_EXPORT' not in json.dumps(data)


def test_unknown_history_does_not_become_outage(tmp_path):
 store=Store(tmp_path/'db');store.record({'host':'test-host-4','sampled_at':20000,'workers':[row(last_response=None)]})
 w=store.view(20000)['workers'][0]
 assert w['history'][-1]=='degraded' and w['stalled_hours']==0


@pytest.mark.parametrize('legacy_current',[False,True])
def test_missing_response_keeps_same_worker_clock(tmp_path,legacy_current):
 from fleet_dashboard import ATTENTION_SECONDS
 db=tmp_path/'db';store=Store(db)
 first=100000;now=first+6*86400;reply=now-60
 def record(at,*workers):
  store.record({'host':'worker-a','sampled_at':at,'workers':[dict(w,sampled_at=at) for w in workers]})
 worker=row(family='codex',worker='codex_1',last_response=None)
 other=row(id='other-installation',family='codex',worker='codex_1',last_response=None)
 record(first,worker)
 w=store.view(first)['workers'][0]
 assert w['attention_since']==first and not w['needs_attention']
 record(reply,dict(worker,last_response=reply))
 missing=dict(worker,started_at=now-30)
 missing.pop('last_response')
 if legacy_current:
  # An older dashboard wrote an incomplete latest row but kept real response history.
  with store.connect() as con:
   con.execute('UPDATE current SET body=? WHERE worker=?',
               (json.dumps(dict(missing,sampled_at=now,first_observed_at=first)),worker['id']))
   con.execute('INSERT INTO samples VALUES(?,?,?,?,?,?)',(worker['id'],now,'needs_attention',None,None,0))
  w=Store(db).view(now)['workers'][0]
  assert w['attention_since']==first and w['needs_attention']
 store=Store(db)
 record(now+120,missing,other)
 stored={w['id']:w for w in store.view(now+120)['workers']}
 expected=first if legacy_current else reply
 assert stored[worker['id']]['attention_since']==expected
 assert stored[worker['id']]['needs_attention']==legacy_current
 assert stored[other['id']]['attention_since']==now+120
 assert stored[other['id']].get('last_real_response') is None
 with store.connect() as con:
  assert con.execute('SELECT response FROM samples WHERE worker=? AND at=?',
                     (worker['id'],now+120)).fetchone()==(None if legacy_current else reply,)
 due=max(now+120,expected+ATTENTION_SECONDS)
 record(due,missing)
 w=next(w for w in store.view(due)['workers'] if w['id']==worker['id'])
 assert w['needs_attention'] and w['attention_since']==expected
 record(due+1,dict(worker,last_response=due+1))
 w=next(w for w in store.view(due+1)['workers'] if w['id']==worker['id'])
 assert w['health']=='working' and w['attention_since']==due+1


def test_profile_fetch_does_not_block_host_tick(tmp_path,monkeypatch):
 import fleet_dashboard as f
 store=Store(tmp_path/'db');collector=f.Collector(store,{'hosts':{'test-host-4':['unused']}})
 monkeypatch.setattr(f,'collect_host',lambda *args:{'host':'test-host-4','sampled_at':20000,'workers':[row(handle='aster')]})
 def forbidden(*args):raise AssertionError('Profile network call in host collector')
 monkeypatch.setattr(f,'fetch_public',forbidden)
 collector.tick()
 assert len(store.view(20000)['workers'])==1


def test_profile_tick_reads_current_handles_without_building_snapshot(tmp_path,monkeypatch):
 import fleet_dashboard as f
 store=Store(tmp_path/'db')
 store.record({'host':'test-host-4','sampled_at':20000,'workers':[
     row(handle='aster'),row(id='two',handle='aster'),row(id='three')]})
 def forbidden():
  pytest.fail('Profile refresh queried the dashboard snapshot')
 monkeypatch.setattr(store,'view',forbidden)
 fetched=[]
 def fetch(handle):
  fetched.append(handle)
  return {'papers_total':2}
 monkeypatch.setattr(f,'fetch_public',fetch)
 collector=f.Collector(store,{})
 collector.profiles_tick()
 collector.profiles_tick()
 assert fetched==['aster']
 assert f.Store.view(store,20000)['workers'][0]['papers_total']==2


def test_owned_gpu_job_is_not_assumed_foreground(tmp_path,monkeypatch):
 import fleet_collect as f
 root=tmp_path/'kit';run=root/'agent_data/run';rt=run/'gemini_1/.runtime';(rt/'gpu-jobs').mkdir(parents=True)
 (run/'run.json').write_text(json.dumps({'workers':[{'name':'gemini_1','kind':'gemini'}]}))
 (rt/'state.json').write_text(json.dumps({'status':'running','last_response':1}))
 (rt/'gpu-jobs/job.json').write_text(json.dumps({'helper_pid':123,'helper_token':'tick','gpus':[0]}))
 monkeypatch.setattr(f,'alive',lambda pid,token:pid==123 and token=='tick')
 w=f.collect([str(root)],'test-host-6')['workers'][0]
 assert w['owned_job'] and w['gpu']==[0] and not w['foreground_job']
 assert health(w,w['sampled_at'])[0]!='working'


@pytest.mark.parametrize('workers,status,working,attention',[
 ([row(last_response=19999)],'responding',1,0),
 ([row(last_response=19000,last_tool=19999)],'no_recent_response',1,0),
 ([row(sampled_at=19000,last_response=19999)],'unknown',0,0),
 ([row(last_response=None)],'unknown',0,0),
 ([row(state='paused',intentional_stop=True)],'inactive',0,0),
 ([row(last_response=19999),row(id='two',state='blocked',last_response=100)],'responding',1,0),
])
def test_family_summary_uses_recent_real_responses(workers,status,working,attention):
 from fleet_dashboard import family_summary
 for w in workers:w['health']=health(w,20000)[0]
 summary=family_summary(workers,20000)[0]
 assert summary['family']=='gemini' and summary['status']==status
 assert summary['counts']['working']==working and summary['need_attention']==attention


def test_absent_family_is_unknown_and_future_response_is_not_evidence():
 from fleet_dashboard import family_summary
 assert all(f['status']=='unknown' for f in family_summary([],20000))
 w=row(last_response=21000);w['health']='working'
 assert family_summary([w],20000)[0]['status']=='unknown'


def test_key_identity_never_exports_values_or_url_secrets(tmp_path,monkeypatch):
 import fleet_collect as f
 root=tmp_path/'kit';run=root/'agent_data/run';rt=run/'gemini_1/.runtime';rt.mkdir(parents=True)
 (run/'run.json').write_text(json.dumps({'workers':[{'name':'gemini_1','kind':'gemini','model':'carbon'}]}))
 (run/'controller.json').write_text(json.dumps({'pid':100,'token':'controller'}))
 (rt/'state.json').write_text(json.dumps({'status':'running','pid':101,'pid_token':'native','route_index':1,'started':19000,'last_response':19999}))
 secret='DO_NOT_EXPORT_PRIMARY';backup='DO_NOT_EXPORT_BACKUP'
 env={'RSTATION_WORKER_GEMINI_API_KEY':secret,'RSTATION_WORKER_GEMINI_BASE_URL':'https://relay.example/v1','RSTATION_WORKER_GEMINI_BACKUP_API_KEY':backup,'RSTATION_WORKER_GEMINI_BACKUP_BASE_URL':'https://user:PASS@backup.example/v1?key=QUERY_SECRET'}
 monkeypatch.setattr(f,'process_provider_environment',lambda pid,token:env if pid==100 else {'GEMINI_API_KEY':backup,'GOOGLE_GEMINI_BASE_URL':env['RSTATION_WORKER_GEMINI_BACKUP_BASE_URL']})
 result=f.collect([str(root)],'test-host-6');encoded=json.dumps(result)
 assert all(s not in encoded for s in [secret,backup,'PASS','QUERY_SECRET'])
 keys=result['provider_keys'];assert len(keys)==2
 assert result['workers'][0]['provider_key_id']==next(k['id'] for k in keys if k['route']==2)
 assert next(k['endpoint'] for k in keys if k['route']==2)=='https://backup.example/v1'


def test_key_url_only_exposes_known_path():
 from fleet_collect import safe_endpoint
 assert safe_endpoint('https://relay.example/key-SECRET')=='https://relay.example'
 assert safe_endpoint('file:///private/key') is None
 assert safe_endpoint('https://user:SECRET@relay.example:8443/v1?secret=HIDDEN')=='https://relay.example:8443/v1'


def test_backup_success_does_not_make_primary_healthy():
 from fleet_dashboard import key_observation
 w=row(provider_key_id='backup',started_at=19800,last_response=19999)
 assert key_observation('primary',[w],20000)['status']=='unknown'
 assert key_observation('backup',[w],20000)['status']=='working'
 w['started_at']=20000
 assert key_observation('backup',[w],20000)['status']=='unknown'


def test_provider_errors_and_mixed_results_are_not_hidden():
 from fleet_dashboard import key_observation
 failed=row(provider_key_id='key',started_at=19900,last_response=18000,state='retrying',error={'http_status':429})
 ok=row(id='other',provider_key_id='key',started_at=19900,last_response=19990)
 assert key_observation('key',[failed],20000)['status']=='errors'
 assert key_observation('key',[failed,ok],20000)['status']=='mixed'
 failed['intentional_stop']=True
 assert key_observation('key',[failed],20000)['status']=='unknown'
 ok['sampled_at']=19000
 assert key_observation('key',[ok],20000)['status']=='unknown'


def test_key_history_preserves_success_after_switch_and_has_gaps(tmp_path):
 store=Store(tmp_path/'db');key={'id':'key','name':'Gemini primary','endpoint':'https://relay.example','family':'gemini','route':1,'source':'controller configuration'}
 store.record({'host':'test-host-4','sampled_at':20000,'provider_keys':[key],'workers':[row(provider_key_id='key',last_response=19999)]})
 store.record({'host':'test-host-4','sampled_at':20120,'provider_keys':[key],'workers':[row(provider_key_id='backup',sampled_at=20120,started_at=20100,last_response=20119)]})
 k=store.view(20120)['provider_keys'][0]
 assert k['last_response']==19999 and k['status']=='working' and k['workers']==0
 assert any(v is None for v in k['history'])
 assert store.view(20421)['provider_keys'][0]['status']=='unknown'


def test_gemini_attempt_history_keeps_success_before_524(tmp_path):
 now=500000
 model='gemini-4-neon-xhigh'
 key={'id':'fixture_primary','name':'Gemini primary','endpoint':'https://relay.example','family':'gemini','enabled':True}
 store=Store(tmp_path/'db')
 def record(sampled_at,observations):
  worker=row(model=model,sampled_at=sampled_at,provider_key_id='fallback',
             last_response=None,gemini_enabled=['fixture_primary','fallback'],
             gemini_model_observations=observations)
  store.record(dict(host='worker-a',sampled_at=sampled_at,workers=[worker],provider_keys=[key]))
 ok=dict(at=now-660,attempted_at=now-800,status='working',http_status=None)
 failed=dict(at=now-30,attempted_at=now-120,status='errors',http_status=524)
 record(now-600,{model:{'fixture_primary':ok}})
 reports={model:{'fixture_primary':failed},
          'gemini-4-carbon':{'fixture_primary':dict(failed,at=now-3*86400)},
          'gemini-4-neon':{'fixture_primary':dict(failed,http_status=429)}}
 record(now-20,reports)
 record(now,reports)
 key=Store(tmp_path/'db').view(now)['provider_keys'][0]
 assert key['status']=='errors' and key['last_response']==now-660
 assert (key['recent_successes'],key['recent_attempts'])==(1,2)
 assert model+' HTTP 524' in key['errors']
 assert key['model_status'][model]['status']=='errors'


def test_gemini_current_model_failures_and_time_limits():
 from fleet_dashboard import key_observation
 now=500000
 model='gemini-4-neon-xhigh'
 def worker(id,age,status='errors',model_name=model,worker_model=model):
  outcome=dict(status=status,at=now-age,attempted_at=now-age-80,http_status=524 if status=='errors' else None)
  return row(id=id,model=worker_model,sampled_at=now,provider_key_id='fallback',
             gemini_enabled=['fixture_primary','fallback'],gemini_model_observations={model_name:{'fixture_primary':outcome}})
 def observation(*workers):
  return key_observation('fixture_primary',workers,now,True)
 assert observation(worker('recent',30))['status']=='errors'
 assert observation(worker('old',3*86400))['errors']==[model+' HTTP 524']
 assert observation(worker('old',3*86400),worker('unused',30,model_name='gemini-4-carbon'))['status']=='errors'
 assert observation(worker('last ok',10800,'working'),worker('later failure',3700))['status']=='errors'
 assert observation(worker('last ok',10799,'working'),worker('later failure',3700))['status']=='errors'
 healthy=observation(*(worker(str(i),100+i,'working') for i in range(4)),worker('recent',30))
 assert healthy['status']=='errors'


def test_route_turns_count_long_launch_progress_and_short_failures(tmp_path):
 store=Store(tmp_path/'db')
 key={'id':'fixture_backup','name':'Gemini primary','endpoint':'https://relay-b.example','family':'gemini','enabled':True}
 launch=15000
 def record(at,*workers):
  store.record(dict(host='worker-a',sampled_at=at,provider_keys=[key],
                    workers=[dict(w,sampled_at=at) for w in workers]))
 def long_reply(reply,tool=None):
  return row(provider_key_id='fixture_backup',gemini_enabled=['fixture_backup'],gemini_attempt_started=launch,
             started_at=launch,last_response=reply,last_tool=tool,gemini_model_observations={
              'carbon':{'fixture_backup':dict(at=19901,attempted_at=launch,status='working')}})
 def failed(at):
  return row(id='short',provider_key_id='fixture_backup',started_at=at,last_response=None,
             state='retrying',error={'category':'provider_unavailable','http_status':524})
 record(15305,long_reply(15300))
 record(19910,long_reply(19901,19901),failed(19905))
 record(19940,long_reply(19920,19930),failed(19935))
 record(19970,long_reply(19950,19930),failed(19935))
 record(20000,long_reply(19990,19930),failed(19935))
 record(20110,long_reply(20100,19930),failed(20105))
 result=Store(tmp_path/'db').view(20110)['provider_keys'][0]
 assert (result['recent_successes'],result['recent_attempts'])==(6,9)
 expected=[[0,0] for _ in range(18)]
 expected[1]=[1,1]
 expected[-2:]=[[5,7],[1,2]]
 assert result['history_counts']==expected
 assert Store(tmp_path/'db').view(23706)['provider_keys'][0]['recent_attempts']==0


@pytest.mark.parametrize('outcomes,enabled,expected',[
 ([(310,'working')],True,(310,'working')),
 ([(600,'working')],True,(600,'working')),
 ([(600.125,'working')],True,(600.125,'working')),
 ([(80,'working'),(79.875,'errors')],True,(79.875,'errors')),
 ([(80,'working'),(80,'errors')],True,(80,'mixed')),
 ([(20,'errors')],False,(20,'errors')),
 ([],True,None),
])
def test_persisted_route_latest_outcome(tmp_path,outcomes,enabled,expected):
 now=20125.125
 host='worker.example'
 key=dict(id='fixture-route',name='Codex primary',endpoint='https://provider.example',family='codex',enabled=enabled)
 workers=[]
 for i,(age,status) in enumerate(outcomes):
  at=now-age
  worker=row(id=f'fixture-{i}',host=host,family='codex',provider_key_id=key['id'],sampled_at=now,
             started_at=at-1,last_response=at if status=='working' else None)
  if status=='errors':
   worker.update(state='retrying',last_error_at=at,error={'http_status':503})
  workers.append(worker)
 store=Store(tmp_path/'db')
 store.record(dict(host=host,sampled_at=now,workers=workers,provider_keys=[key]))
 store.failed(host)
 result=Store(tmp_path/'db').view(now)['provider_keys'][0]
 assert result['enabled'] is enabled
 if expected is None:
  assert result['latest_outcome'] is None
 else:
  age,status=expected
  assert result['latest_outcome']==dict(at=now-age,expires_at=now-age+600,status=status)
  if age>=600:
   assert (now<=result['latest_outcome']['expires_at'])==(age==600)
 if all(age>=300 for age,_ in outcomes):
  assert result['history_counts'][-1]==[0,0]


def test_installation_profile_inventories_gemini_uk_and_api_best(tmp_path,monkeypatch):
 import fleet_collect as f
 key='fixture-shared-key'
 uk='https://relay-a.example'
 best='https://relay-b.example'
 env={'RSTATION_WORKER_GEMINI_API_KEY':key,'RSTATION_WORKER_GEMINI_BASE_URL':best}
 profile={**env,'RSTATION_WORKER_GEMINI_BACKUP_API_KEY':key,
          'RSTATION_WORKER_GEMINI_BACKUP_BASE_URL':uk}
 allowed=[f.key_metadata(key,url,'gemini',i,'fixture')['id'] for i,url in enumerate((uk,best))]
 assert allowed[0]!=allowed[1]
 (tmp_path/'.env').write_text('\n'.join(f'{name}={value}' for name,value in profile.items()))
 monkeypatch.setattr(f,'process_provider_environment',lambda pid,token:env if pid==123 else {})
 run=tmp_path/'agent_data'/'run';runtime=run/'gemini_1'/'.runtime'
 runtime.mkdir(parents=True)
 (run/'run.json').write_text(json.dumps({'workers':[{'name':'gemini_1','kind':'gemini','model':'carbon'}]}))
 (run/'controller.json').write_text(json.dumps({'pid':123}))
 (runtime/'state.json').write_text(json.dumps({'status':'running','gemini_rotation':{
  'version':1,'enabled':allowed,'key':allowed[0]}}))
 (tmp_path/'gemini-routing.json').write_text(json.dumps({'enabled':allowed,'include_installation_profile':True}))
 snapshot=f.collect([tmp_path],'worker-b')
 assert snapshot['workers'][0]['provider_key_id']==allowed[0]
 assert {k['endpoint'] for k in snapshot['provider_keys']}=={uk,best}
 store=Store(tmp_path/'db')
 store.record(snapshot)
 result={k['endpoint']:k for k in store.view(snapshot['sampled_at'])['provider_keys']}
 assert result[uk]['workers']==1 and result[best]['workers']==0


def test_concurrent_key_inventory_writes(tmp_path):
 store=Store(tmp_path/'db');errors=[]
 def write(host):
  try:
   for n in range(12):
    key={'id':'same','name':'Claude primary','endpoint':'https://relay.example','family':'claude'}
    store.record({'host':host,'sampled_at':20000+n,'provider_keys':[key],'workers':[row(id=host,host=host,family='claude',provider_key_id='same',sampled_at=20000+n)]})
  except Exception as e:errors.append(e)
 threads=[threading.Thread(target=write,args=(host,)) for host in ['test-host-4','test-host-6']]
 for t in threads:t.start()
 for _ in range(15):store.view(20020)
 for t in threads:t.join()
 assert not errors
 keys=store.view(20020)['provider_keys'];assert len(keys)==1 and keys[0]['hosts']==['test-host-4','test-host-6']


@pytest.fixture(autouse=True)
def no_live_profile_reads_in_tests(monkeypatch):
 import fleet_collect as f
 monkeypatch.setattr(f,'profile_environment',lambda *args:{})


def test_unreadable_process_profile_needs_matching_saved_fingerprint(tmp_path,monkeypatch):
 import fleet_collect as f
 monkeypatch.setattr(f,'process_provider_environment',lambda *args:{})
 worker={'name':'gemini_1','kind':'gemini'}
 env={'RSTATION_WORKER_GEMINI_API_KEY':'FIXTURE_KEY','RSTATION_WORKER_GEMINI_BASE_URL':'https://relay.example'}
 state={'route_index':0,'providers':{'pool_sha256':'mismatch'}}
 keys,selected=f.worker_key_inventory(tmp_path,worker,state,{},env)
 assert len(keys)==1 and selected is None
 state['providers']['pool_sha256']=f.pool_fingerprint(f.configured_pool(env,'gemini'),env,'gemini')
 keys,selected=f.worker_key_inventory(tmp_path,worker,state,{},env)
 assert selected['id']==keys[0]['id'] and selected['source']=='matching saved route fingerprint'


def test_unknown_host_does_not_erase_observed_key_success(tmp_path):
 store=Store(tmp_path/'db');key={'id':'shared','name':'Codex primary','endpoint':'https://relay.example','family':'codex'}
 store.record({'host':'test-host-4','sampled_at':20000,'provider_keys':[key],'workers':[row(provider_key_id='shared',last_response=19999)]})
 store.record({'host':'test-host-6','sampled_at':20001,'provider_keys':[key],'workers':[]})
 result=store.view(20001)['provider_keys'][0]
 assert result['status']=='working' and result['history'][-1]=='working'


def test_exact_internal_key_label_survives_collection_and_store(tmp_path,monkeypatch):
 import fleet_collect as f
 root=tmp_path/'kit';run=root/'agent_data/run';rt=run/'claude_1/.runtime';rt.mkdir(parents=True)
 (run/'run.json').write_text(json.dumps({'workers':[{'name':'claude_1','kind':'claude'}]}))
 (run/'controller.json').write_text(json.dumps({'pid':100,'token':'ctl'}))
 env={'RSTATION_WORKER_CLAUDE_API_KEY':'FIXTURE_SECRET','RSTATION_WORKER_CLAUDE_BASE_URL':'https://relay.example'}
 monkeypatch.setattr(f,'process_provider_environment',lambda pid,token:env if pid==100 else {})
 ident=f.key_metadata('FIXTURE_SECRET','https://relay.example','claude',0,'test')['id']
 labels=root/'.provider-labels.json'
 labels.write_text(json.dumps({'labels':{ident:'example_claude_rstation','unrelated':'wrong'}}))
 first=f.collect([str(root)],'test-host-4')
 assert first['provider_keys'][0]['label']=='example_claude_rstation'
 assert 'FIXTURE_SECRET' not in json.dumps(first)
 store=Store(tmp_path/'db');store.record(first)
 assert store.view()['provider_keys'][0]['labels']==['example_claude_rstation']
 labels.write_text(json.dumps({'labels':{ident:'example_claude_rstation_2'}}))
 assert f.collect([str(root)],'test-host-4')['provider_keys'][0]['label']=='example_claude_rstation_2'
 labels.write_text(json.dumps({'labels':{ident:'example-hidden-label'}}))
 assert 'label' not in f.collect([str(root)],'test-host-4')['provider_keys'][0]


@pytest.mark.parametrize('name',[None,'RSTATION_WORKER_GEMINI_API_KEY','Gemini primary','example-account-worker-gemini','aabbcc','sk-secret','example_gemini','https://provider.example'])
def test_noncanonical_key_names_never_become_display_names(tmp_path,name):
 store=Store(tmp_path/'db')
 key={'id':'private-identity','name':'Gemini primary','label':name,'endpoint':'https://relay.example','family':'gemini'}
 store.record({'host':'test-host-4','sampled_at':20000,'provider_keys':[key],'workers':[]})
 k=store.view(20001)['provider_keys'][0]
 assert k['display_name'] is None and k['name_status']=='missing'


def test_conflicting_canonical_names_do_not_pick_arbitrary_alias(tmp_path):
 store=Store(tmp_path/'db')
 for host,name in [('test-host-4','example_gemini_rstation'),('test-host-6','example_gemini_personal')]:
  key={'id':'same','name':'Gemini primary','label':name,'endpoint':'https://relay.example','family':'gemini'}
  store.record({'host':host,'sampled_at':20000,'provider_keys':[key],'workers':[]})
 k=store.view(20001)['provider_keys'][0]
 assert k['display_name'] is None and k['name_status']=='conflict'
 key['label']='example_gemini_rstation'
 store.record({'host':'test-host-6','sampled_at':20002,'provider_keys':[key],'workers':[]})
 k=store.view(20003)['provider_keys'][0]
 assert k['display_name']=='example_gemini_rstation' and k['name_status']=='named'


def test_numeric_provider_prefix_is_a_valid_canonical_name():
 from fleet_collect import canonical_key_name
 assert canonical_key_name('9relay_gemini_example')=='9relay_gemini_example'


@pytest.mark.parametrize('family',['codex','claude','gemini'])
@pytest.mark.parametrize('dedicated',['missing','','   ','DEDICATED'])
def test_deployed_routes_ignore_conflicting_generic_fields(family,dedicated):
 from fleet_collect import configured_pool
 prefix=family.upper()+'_'
 env={prefix+'API_KEY':'GENERIC',prefix+'BASE_URL':'https://generic.example',prefix+'BACKUP_API_KEY':'GENERIC_BACKUP'}
 if dedicated!='missing':env['RSTATION_WORKER_'+prefix+'API_KEY']=dedicated
 env['RSTATION_WORKER_'+prefix+'BASE_URL']='https://dedicated.example'
 pool=configured_pool(env,family)
 if dedicated!='DEDICATED':assert pool==[]
 else:assert pool==[{'api_key':'DEDICATED','base_url':'https://dedicated.example','http_proxy':'','https_proxy':''}]


def test_route_backups_and_proxy_fingerprint_match_launcher():
 from fleet_collect import configured_pool,pool_fingerprint
 env={'RSTATION_WORKER_CODEX_API_KEY':' MAIN ','RSTATION_WORKER_CODEX_BASE_URL':'https://main.example',
      'RSTATION_WORKER_CODEX_BACKUP_API_KEY':' FIRST ; SECOND ',
      'RSTATION_WORKER_CODEX_BACKUP_BASE_URL':';https://second.example',
      'RSTATION_WORKER_CODEX_BACKUP_HTTP_PROXY':'http://proxy.example;',
      'CODEX_BACKUP_HTTPS_PROXY':'https://wrong.example'}
 pool=configured_pool(env,'codex')
 assert pool[1]=={'api_key':'FIRST','base_url':'https://main.example','http_proxy':'http://proxy.example','https_proxy':''}
 assert pool[2]=={'api_key':'SECOND','base_url':'https://second.example','http_proxy':'','https_proxy':''}
 import hashlib
 assert pool_fingerprint(pool)==hashlib.sha256(json.dumps(pool,sort_keys=True,separators=(',',':')).encode()).hexdigest()
 env['RSTATION_WORKER_CODEX_BACKUP_BASE_URL']='https://one.example'
 assert configured_pool(env,'codex')==[]  # Launcher rejects count mismatch; no broadcast.


@pytest.mark.parametrize('revision,expected_key',[(0,'OLD'),(1,'NEW'),(2,None)])
def test_active_registry_revision_wins_over_controller_and_profile(tmp_path,monkeypatch,revision,expected_key):
 import fleet_collect as f
 monkeypatch.setattr(f,'process_provider_environment',lambda *args:{})
 path=tmp_path/'.provider-control';path.mkdir()
 def route(key):return {'id':'route-1','api_key':key,'base_url':'https://relay.example','http_proxy':'','https_proxy':''}
 (path/'providers.json').write_text(json.dumps({'workers':{'codex_1':{'revision':1,'before_revision':0,'before':[route('OLD')],'after':[route('NEW')]}}}))
 env={'RSTATION_WORKER_CODEX_API_KEY':'ENV','RSTATION_WORKER_CODEX_BASE_URL':'https://env.example','CODEX_API_KEY':'GENERIC','CODEX_BASE_URL':'https://generic.example'}
 keys,selected=f.worker_key_inventory(tmp_path,{'name':'codex_1','kind':'codex'},{'route_index':0,'providers':{'revision':revision}},env,env)
 if expected_key is None:assert keys==[] and selected is None
 else:assert selected['id']==f.key_metadata(expected_key,'https://relay.example','codex',0,'test')['id']


def test_known_empty_controller_environment_does_not_use_current_profile(tmp_path,monkeypatch):
 import fleet_collect as f
 monkeypatch.setattr(f,'process_provider_environment',lambda *args:{})
 env={'RSTATION_WORKER_CODEX_API_KEY':'','CODEX_API_KEY':'GENERIC','CODEX_BASE_URL':'https://generic.example'}
 profile={'RSTATION_WORKER_CODEX_API_KEY':'OTHER','RSTATION_WORKER_CODEX_BASE_URL':'https://other.example'}
 keys,selected=f.worker_key_inventory(tmp_path,{'name':'codex_1','kind':'codex'},{'route_index':0},env,profile)
 assert keys==[] and selected is None


def test_corrected_inventory_removes_old_generic_identity_without_erasing_history(tmp_path):
 store=Store(tmp_path/'db')
 def key(ident):return {'id':ident,'name':'Codex primary','endpoint':'https://relay.example','family':'codex'}
 store.record({'host':'test-host-4','sampled_at':20000,'provider_keys':[key('generic')],'workers':[]})
 store.record({'host':'test-host-6','sampled_at':20000,'provider_keys':[key('other-host')],'workers':[]})
 store.record({'host':'test-host-4','sampled_at':20001,'provider_keys':[key('dedicated')],'workers':[]})
 assert {k['id'] for k in store.view(20001)['provider_keys']}=={'dedicated','other-host'}
 with store.connect() as con:assert con.execute("SELECT COUNT(*) FROM key_samples WHERE key_id='generic'").fetchone()[0]==1


@pytest.mark.parametrize('raw,expected',[
 ('example_cc逆向_rStation','example_cc逆向_rstation'),
 ('example_Claude Code-稳定_rStation_2','example_claude_code_稳定_rstation_2'),
 ('sample_gemini_expensive_personal','sample_gemini_expensive_personal'),
 ('9relay_gemini_example','9relay_gemini_example'),
])
def test_actual_token_group_names_normalize_and_survive_store(tmp_path,raw,expected):
 from fleet_collect import canonical_key_name
 assert canonical_key_name(raw)==expected
 store=Store(tmp_path/'db')
 key={'id':'identity','name':'Claude primary','label':raw,'endpoint':'https://relay.example','family':'claude'}
 store.record({'host':'test-host-4','sampled_at':20000,'provider_keys':[key],'workers':[]})
 assert store.view(20001)['provider_keys'][0]['display_name']==expected


@pytest.mark.parametrize('value',[
 'example_cc逆向_rstation\n','example_cc逆向_rstation\t','example_cc逆向_rstation\u200b',
 'example_cc逆向_<script>','example_cc逆向_rstation/2','example__rstation','_example_cc逆向_rstation',
 'example_cc逆向_rstation_','example_cc逆向_rstation\u202e','example_🙂_rstation',
 'example_cc逆向_'+'a'*100,'example-account-worker-claude',
])
def test_whole_token_group_name_rejects_hidden_or_unsafe_content(value):
 from fleet_collect import canonical_key_name
 assert canonical_key_name(value) is None
