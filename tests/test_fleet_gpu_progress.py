"""Advancing GPU work is separate from native/provider response evidence."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time

import pytest

import fleet_collect as collect
from fleet_dashboard import Store,health,family_summary,key_observation
from test_fleet_dashboard import row


def gemini_command(state='ACTIVE',index=42,command='synthetic command'):
 return {'step_update':{'step_type':'tool','step_index':index,'state':state,
                        'tool_name':'run_command','conversation_id':'session',
                        'tool_info':{'parameters':{'CommandLine':command}}}}


def test_training_step_only_accepts_numeric_step_records():
 assert collect.training_step(b'step=175 loss=3.2 dt=1100ms\nstep=250 loss=3.1\n')==250
 assert collect.training_step(b'Step 32/953 loss 1\n')==32
 for data in (b'heartbeat 123\n',b'copied text step=123\n',b'steps/sec=13\n',b'step=-1\n',
              b'step=12oops\n',b'loss=0.2\n',b'step=123',b'{"step":30}\n',
              b'{"step":true,"tokens":1,"loss":1,"seconds":1}\n'):
  assert collect.training_progress(data) is None


@pytest.mark.parametrize('kind,events',[
 ('gemini',[gemini_command(),gemini_command('DONE')]),
 ('codex',[{'type':'item.started','item':{'id':'tool','type':'command_execution'}},{'type':'item.completed','item':{'id':'tool'}}]),
 ('claude',[{'type':'assistant','message':{'content':[{'type':'tool_use','id':'tool','name':'Bash'}]}},{'type':'user','message':{'content':[{'type':'tool_result','tool_use_id':'tool'}]}}]),
])
def test_pending_native_tool_is_required(tmp_path,kind,events):
 path=tmp_path/'launch_000001/transcript.jsonl';path.parent.mkdir()
 path.write_text(json.dumps(events[0])+'\n')
 assert collect.pending_command(tmp_path,{'launches':1,'token':'session'},kind)
 with path.open('a') as f:f.write(json.dumps(events[1])+'\n')
 assert collect.pending_command(tmp_path,{'launches':1,'token':'session'},kind) is None


def wait_for(check):
 deadline=time.monotonic()+5
 while time.monotonic()<deadline:
  if value:=check():return value
  time.sleep(.01)
 raise AssertionError('Fixture did not become ready')


@pytest.fixture
def job_harness(tmp_path):
 install=tmp_path/'toolkit'
 work=install/'agent_data'/'run'/'workspace';runtime=work/'.runtime';runtime.mkdir(parents=True)
 transcript=runtime/'launch_000001/transcript.jsonl';transcript.parent.mkdir()
 jobs=runtime/'gpu-jobs';jobs.mkdir()
 helper=install/'main.py'
 helper.write_text("""import json, os, subprocess, sys
from pathlib import Path

def token(pid):
    return Path(f'/proc/{pid}/stat').read_text().rsplit(')',1)[1].split()[19]

with subprocess.Popen(sys.argv[5:]) as child:
    job = dict(pid=child.pid, token=token(child.pid), helper_pid=os.getpid(),
               helper_token=token(os.getpid()), gpus=[0])
    receipt = Path(os.environ['FLEET_TEST_RECEIPT'])
    receipt.with_suffix('.tmp').write_text(json.dumps(job))
    receipt.with_suffix('.tmp').rename(receipt)
    sys.exit(child.wait())
""")
 python=install/'.venv/bin/python';python.parent.mkdir(parents=True);python.symlink_to(sys.executable)
 wrapper=work/'gpu-run'
 wrapper.write_text('#!/usr/bin/env bash\nexec '+shlex.join([str(python),str(helper),'_gpu',str(work.parent),work.name])+' "$@"\n')
 wrapper.chmod(0o755)
 root=os.getpid();state={'pid':root,'pid_token':collect.process_info(root)['token'],'launches':1,'token':'session'}
 with ExitStack() as cleanup:
  def launch(args,*,current=True,stdout=subprocess.PIPE,stderr=None,direct=False,command=None):
   receipt=jobs/f'{len(list(jobs.glob("*.json")))}.json'
   if command is None:
    command=shlex.join(['./gpu-run','--',*args])
    if not direct:command+='\nwait' if current else '\n:'
   if current:transcript.write_text(json.dumps(gemini_command(command=command))+'\n')
   shell=subprocess.Popen(['bash','-c',command],cwd=work,stdin=subprocess.PIPE,stdout=stdout,
                          stderr=stderr,start_new_session=True,
                          env=dict(os.environ,FLEET_TEST_RECEIPT=str(receipt)))
   def stop():
    shell.stdin.close()
    try:shell.wait(timeout=3)
    except subprocess.TimeoutExpired:
     import signal
     os.killpg(shell.pid,signal.SIGKILL)
     shell.wait()
    for stream in (shell.stdout,shell.stderr):
     if stream:stream.close()
   cleanup.callback(stop)
   return shell,receipt,wait_for(lambda:collect.read(receipt))
  yield work,state,transcript,launch


@pytest.fixture
def live_job(job_harness):
 work,state,transcript,launch=job_harness
 log=work/'experiment.log'
 with log.open('wb') as output:
  shell,receipt,job=launch([sys.executable,'-u','-c',"import sys;print('PRIVATE_LOG_TEXT');print('step=10 loss=2.0');\nfor line in sys.stdin: print('step='+line.strip()+' loss=1.0')"],stdout=output)
 def wait_step(step):
  wait_for(lambda:collect.training_step(log.read_bytes())==step)
 wait_step(10)
 return work,state,shell,log,receipt,job,transcript,wait_step


def test_live_descriptor_progress_keeps_response_age_and_provider_unknown(live_job,tmp_path):
 work,state,child,log,receipt,job,transcript,wait_step=live_job
 first=collect.gpu_progress_as_worker(work,state,'gemini')
 assert len(first)==1 and first[0]['step']==10
 assert all(v not in json.dumps(first) for v in ('PRIVATE_LOG_TEXT','experiment.log',str(work)))
 store=Store(tmp_path/'history')
 def record(at,samples):
  tools=collect.gemini_tool_observation(work/'.runtime',state)
  store.record({'host':'test-host-4','sampled_at':at,'workers':[row(sampled_at=at,last_response=100,last_tool=200,foreground_job=bool(samples),job_progress_samples=samples,provider_key_id='key',gemini_tool_observation=tools)]})
 record(20000,first)
 assert store.view(20000)['workers'][0]['health']=='transient_error'
 child.stdin.write(b'20\n');child.stdin.flush();wait_step(20)
 second=collect.gpu_progress_as_worker(work,state,'gemini')
 assert second[0]['id']==first[0]['id'] and second[0]['step']==20
 record(20120,second);snapshot=store.view(20120);worker=snapshot['workers'][0]
 assert worker['health']=='working' and worker['last_job_progress']==20120
 assert worker['last_response']==100 and worker['last_tool']==200
 assert 'job_progress_samples' not in worker and worker['history'][-1]=='working'
 assert family_summary([worker],20120)[0]['status']=='no_recent_response'
 assert key_observation('key',[worker],20120)['status']=='unknown'
 # Continued collection of unchanged counters must not refresh progress.
 for at in range(20240,20841,120):record(at,second)
 assert store.view(20840)['workers'][0]['health']=='transient_error'
 assert store.view(21141)['workers'][0]['health']=='transient_error'


@pytest.mark.parametrize('kind,event',[
 ('codex',{'type':'item.started','item':{'id':'tool','type':'command_execution'}}),
 ('claude',{'type':'assistant','message':{'content':[{'type':'tool_use','id':'tool','name':'Bash'}]}}),
])
def test_other_families_keep_original_descriptor_progress(live_job,kind,event):
 work,state,child,log,receipt,job,transcript,wait_step=live_job
 transcript.write_text(json.dumps(event)+'\n')
 first,=collect.gpu_progress_as_worker(work,state,kind)
 child.stdin.write(b'20\n');child.stdin.flush();wait_step(20)
 second,=collect.gpu_progress_as_worker(work,state,kind)
 assert first=={'id':second['id'],'step':10}
 assert second['step']==20


@pytest.mark.parametrize('change',['dead_token','foreign_parent','shell_as_helper','unrelated_tool','older_identical_tool',
                                  'no_gpu','completed_tool','parallel_commands','outside_log'])
def test_unverified_or_finished_job_cannot_claim_progress(live_job,tmp_path,change):
 work,state,child,log,receipt,job,transcript,wait_step=live_job
 if change=='dead_token':job['token']='wrong'
 if change=='foreign_parent':job.update(helper_pid=state['pid'],helper_token=state['pid_token'])
 if change=='shell_as_helper':
  job.update(pid=job['helper_pid'],token=job['helper_token'],
             helper_pid=child.pid,helper_token=collect.process_info(child.pid)['token'])
 if change=='unrelated_tool':transcript.write_text(json.dumps(gemini_command(command='sleep 900'))+'\n')
 if change=='older_identical_tool':
  command=json.loads(transcript.read_text())['step_update']['tool_info']['parameters']['CommandLine']
  events=[gemini_command(index=41,command=command),gemini_command('DONE',41,command),
          gemini_command(index=42,command=command)]
  transcript.write_text(''.join(json.dumps(event)+'\n' for event in events))
 if change=='no_gpu':job['gpus']=[]
 if change=='completed_tool':
  with transcript.open('a') as f:f.write(json.dumps(gemini_command('DONE'))+'\n')
 if change=='parallel_commands':
  with transcript.open('a') as f:f.write(json.dumps(gemini_command(index=43))+'\n')
  assert collect.gemini_tool_observation(work/'.runtime',state)=={'ambiguous_command':True}
 if change=='outside_log':
  moved=tmp_path/'outside.log';log.rename(moved);log.symlink_to(moved)
 receipt.write_text(json.dumps(job))
 assert collect.gpu_progress_as_worker(work,state,'gemini')==[]


@pytest.mark.parametrize('change',['new_job','reset_counter','host_gap','no_job','blocked','retrying','paused'])
def test_progress_does_not_hide_stalls_or_control_states(tmp_path,change):
 store=Store(tmp_path/'history')
 def record(at,step=10,ident='job',**kw):
  store.record({'host':'test-host-4','sampled_at':at,'workers':[row(sampled_at=at,last_response=100,foreground_job=True,job_progress_samples=[{'id':ident,'step':step}],**kw)]})
 record(20000);record(20120,20)
 assert store.view(20120)['workers'][0]['health']=='working'
 at=20240
 kwargs={}
 if change=='new_job':kwargs['ident']='other'
 elif change=='reset_counter':kwargs['step']=1
 elif change=='host_gap':at=21000;kwargs['step']=30
 elif change=='no_job':
  store.record({'host':'test-host-4','sampled_at':at,'workers':[row(sampled_at=at,last_response=100,foreground_job=False,job_progress_samples=[])]})
 else:kwargs['state']=change
 if change!='no_job':record(at,**kwargs)
 assert store.view(at)['workers'][0]['health']!='working'


def test_disappeared_advancing_job_cannot_credit_stationary_sibling(tmp_path):
 store=Store(tmp_path/'history')
 for at,values in [(20000,[('a',10),('b',10)]),(20120,[('a',20),('b',10)]),(20240,[('b',10)])]:
  store.record({'host':'test-host-4','sampled_at':at,'workers':[row(sampled_at=at,last_response=100,foreground_job=True,job_progress_samples=[{'id':k,'step':v} for k,v in values])]})
 assert store.view(20240)['workers'][0]['health']=='transient_error'


@pytest.mark.parametrize('lines',[
 ('step 00330 | loss 3.161591 | 1187ms | epoch 1',
  'step 00331 | loss 3.160000 | 1187ms | epoch 1',
  'step 00000 | loss 9.0 | 1187ms | epoch 1',
  'step 00332 | loss 3.160000 | 1187ms | epoch 1'),
 ('A3_mhc_logsk_12x512_s137_n953_lr1.5_h128_bs32_acc8_holdout step 250 loss 3.18837 1920.4 ms',
  'A3_mhc_logsk_12x512_s137_n953_lr1.5_h128_bs32_acc8_holdout step 251 loss 3.18837 1920.4 ms',
  'A3_mhc_logsk_12x512_s137_n953_lr1.5_h128_bs32_acc8_holdout step 0 loss 9.0 1920.4 ms',
  'A3_mhc_logsk_12x512_s137_n953_lr1.5_h128_bs32_acc8_holdout step 252 loss 3.18837 1920.4 ms'),
 ('arm_a step 250 loss 3.18837 1920.4 ms',
  'arm_a step 251 loss 3.18837 1920.4 ms',
  'arm_b step 251 loss 9.0 1920.4 ms',
  'arm_b step 252 loss 3.18837 1920.4 ms'),
])
def test_h6_text_replay_detects_reset_even_if_new_arm_has_passed_old_step(tmp_path,lines):
 store=Store(tmp_path/'history')
 data=b''
 def record(at,*indices):
  nonlocal data
  data+=b''.join(lines[i].encode()+b'\n' for i in indices)
  sample=dict(collect.training_progress(data),id='redirected-log',window_start=0)
  worker=row(sampled_at=at,foreground_job=True,gemini_tool_observation={'pending_command':'tool'},
             job_progress_samples=[sample])
  store.record({'host':'test-host-4','sampled_at':at,'workers':[worker]})
  return store.view(at)['workers'][0]
 assert record(20000,0)['last_job_progress'] is None
 advanced=record(20120,1)
 assert advanced['last_job_progress']==20120
 assert advanced['foreground_command_progress']['step'] in (331,251)
 reset=record(20240,2,3)
 assert reset['last_job_progress'] is None
 assert not reset['gemini_incidents']


@pytest.fixture
def phase2_trainer(job_harness):
 work,state,transcript,launch=job_harness
 script=work/'phase2/train_phase2.py';script.parent.mkdir()
 script.write_text("""import argparse, json, sys
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument('--out', type=Path, required=True)
args = parser.parse_args()
args.out.mkdir(parents=True, exist_ok=True)
metrics_path = args.out/'metrics.jsonl'
print('ready', flush=True)
for line in sys.stdin:
    with metrics_path.open('a') as output:
        output.write(json.dumps(dict(step=int(line), tokens=65536, loss=3.16, seconds=1.2)) + '\\n')
    print('written', flush=True)
""")
 def start(out,*,current=True,direct=False,truncated=False,extra_command=False):
  args=[sys.executable,'-u','phase2/train_phase2.py','--out',str(out)]
  command=None
  if truncated:
   suffix='\nwait\n:' if extra_command else '\nwait'
   command=shlex.join(['./gpu-run','--',*args]).ljust(667-len(suffix))+suffix
  metrics,_,job=launch(args,current=current,direct=direct,command=command)
  if direct:assert job['helper_pid']==metrics.pid
  assert metrics.stdout.readline()==b'ready\n'
  path=work/out/'metrics.jsonl'
  def write(step):
   metrics.stdin.write(f'{step}\n'.encode());metrics.stdin.flush()
   assert metrics.stdout.readline()==b'written\n'
   assert all(fd.readlink()!=path for fd in Path('/proc',str(job['pid']),'fd').iterdir())
  return metrics,path,write
 return work,state,transcript,start


@pytest.mark.parametrize('direct',[False,True])
def test_h6_jsonl_progress_from_explicit_out_with_file_closed(phase2_trainer,tmp_path,direct):
 work,state,transcript,start=phase2_trainer
 _,path,write=start('private-run',direct=direct)
 store=Store(tmp_path/'history')
 def record(at,step):
  write(step)
  samples=collect.gpu_progress_as_worker(work,state,'gemini')
  assert len(samples)==1 and samples[0]['step']==step
  assert all(value not in json.dumps(samples) for value in (path.name,path.parent.name,str(work)))
  worker=row(sampled_at=at,foreground_job=True,job_progress_samples=samples,
             gemini_tool_observation=collect.gemini_tool_observation(work/'.runtime',state))
  store.record(dict(host='test-host-4',sampled_at=at,workers=[worker]))
  return samples[0],store.view(at)['workers'][0]
 first,worker=record(20000,10)
 assert worker['last_job_progress'] is None
 second,worker=record(20120,11)
 assert second['id']==first['id'] and worker['last_job_progress']==20120


@pytest.mark.parametrize('change',['missing','outside','symlink','stale','ambiguous','unrelated_tool',
                                  'wrong_filename','text','invalid_schema','malformed_tail'])
def test_h6_out_refuses_untrusted_metrics(phase2_trainer,change):
 work,state,transcript,start=phase2_trainer
 out=work.parent/'other-workspace' if change in ('outside','symlink') else Path('run')
 if change=='symlink':
  out.mkdir()
  (work/'run').symlink_to(out,target_is_directory=True)
  out=Path('run')
 _,path,write=start(out)
 if change!='missing':write(10)
 if change=='missing':
  (work/'metrics.jsonl').write_text('{"step":2,"tokens":1,"loss":1,"seconds":1}\n')
 if change=='ambiguous':start(out,current=False)
 if change=='unrelated_tool':start(Path('other-run'))
 if change=='stale':os.utime(path,(1,1))
 if change=='wrong_filename':path.rename(path.with_name('other.jsonl'))
 if change=='text':path.write_text('step=999 loss=1\n')
 if change=='invalid_schema':path.write_text('{"step":10,"tokens":true,"loss":3,"seconds":1}\n')
 if change=='malformed_tail':
  with path.open('a') as stream:stream.write('{"step":11,"step":12,"tokens":1,"loss":3,"seconds":1}\n')
 assert collect.gpu_progress_as_worker(work,state,'gemini')==[]


def test_h6_out_is_bound_to_the_live_trainer_lifetime(phase2_trainer):
 work,state,transcript,start=phase2_trainer
 first_process,path,write=start('run')
 write(10)
 first,=collect.gpu_progress_as_worker(work,state,'gemini')
 # EOF ends the trainer and its tool while leaving the bounded output on disk.
 first_process.stdin.close()
 first_process.wait(timeout=3)
 time.sleep(0.03)
 _,_,write=start('run')
 assert collect.gpu_progress_as_worker(work,state,'gemini')==[]
 write(12)
 second,=collect.gpu_progress_as_worker(work,state,'gemini')
 assert second['id']!=first['id']


def test_h6_exec_helper_must_match_pending_tool_arguments(phase2_trainer):
 work,state,transcript,start=phase2_trainer
 _,_,write=start('original',direct=True)
 write(10)
 transcript.write_text(transcript.read_text().replace('--out original','--out other'))
 assert collect.gpu_progress_as_worker(work,state,'gemini')==[]


def test_unreadable_verified_output_cannot_credit_unrelated_workspace_log(live_job,monkeypatch):
 work,state,*_=live_job
 (work/'unrelated.jsonl').write_text('{"step":900,"tokens":1,"loss":1,"seconds":1}\n')
 attempted=[]
 def denied(work,relative,uid,expected,*,structured=False):
  attempted.append(relative.name)
  raise PermissionError
 monkeypatch.setattr(collect,'read_job_output',denied)
 assert collect.gpu_progress_as_worker(work,state,'gemini')==[]
 assert attempted==['experiment.log']


def test_redirected_wrapper_does_not_inherit_finished_subprocess_progress(job_harness):
 work,state,transcript,launch=job_harness
 path=work/'queue.log'
 script="""import subprocess, sys
child = subprocess.Popen([sys.executable, '-u', '-c',
    'import sys; print("step 00330 | loss 3.161591 | 1187ms | epoch 1");sys.stdin.readline()'],
    stdin=subprocess.PIPE)
print('ready', file=sys.stderr, flush=True)
sys.stdin.readline()
child.stdin.close()
child.wait()
print('finished', file=sys.stderr, flush=True)
sys.stdin.readline()
"""
 with path.open('wb') as output:
  queue,_,_=launch([sys.executable,'-u','-c',script],stdout=output,stderr=subprocess.PIPE)
 assert queue.stderr.readline()==b'ready\n'
 wait_for(lambda:path.stat().st_size)
 first=collect.gpu_progress_as_worker(work,state,'gemini')
 assert len(first)==1 and first[0]['step']==330
 queue.stdin.write(b'\n');queue.stdin.flush()
 assert queue.stderr.readline()==b'finished\n'
 second=collect.gpu_progress_as_worker(work,state,'gemini')
 assert len(second)==1 and second[0]['id']!=first[0]['id']


@pytest.mark.parametrize('change',[None,'truncate','split_fds','wrong_argv','expansion','wrong_executable',
                                  'script_symlink','log_symlink','replaced_log','hardlink',
                                  'duplicate_shell','shared_log','other_driver_log','detached_receipt'])
def test_exec_bash_append_binds_shell_and_receipt_to_one_workspace_log(job_harness,change):
 work,state,transcript,launch=job_harness
 script='lab/queue.sh';log='lab/results/queue.log'
 path=work/log;path.parent.mkdir(parents=True)
 trainer="import sys; print('step=10');\nfor line in sys.stdin: print('step='+line.strip())"
 body=shlex.join(['./gpu-run','--',sys.executable,'-u','-c',trainer])
 if change=='other_driver_log':body="echo step=10\n"+body+' >> lab/other.log 2>&1'
 body+='\nwait\n'
 (work/script).write_text(body)
 declared=f'exec bash {script} >> {log} 2>&1'
 command=declared
 if change=='truncate':command=declared.replace('>>','>')
 if change=='split_fds':command=declared.replace('2>&1','2>lab/error.log')
 if change=='wrong_argv':command=declared.replace('exec bash','exec -a other bash')
 if change=='expansion':command=declared.replace('lab/queue.sh','lab/*.sh');declared=command
 if change=='wrong_executable':
  import shutil
  shutil.copy('/usr/bin/bash',work/'bash')
  command=declared.replace('exec bash','exec -a bash ./bash')
 shell,receipt,job=launch([],command=command)
 wait_for(lambda:collect.training_step(path.read_bytes())==10)
 transcript.write_text(json.dumps(gemini_command(command=declared))+'\n')
 if change=='script_symlink':
  (work/script).rename(work/'lab/renamed.sh');(work/script).symlink_to('renamed.sh')
 if change in ('log_symlink','replaced_log'):
  moved=path.with_name('renamed.log');path.rename(moved)
  if change=='log_symlink':path.symlink_to(moved.name)
  else:path.write_text('step=999\n')
 if change=='hardlink':os.link(path,path.with_name('alias.log'))
 if change=='duplicate_shell':launch([],current=False,command=command)
 if change=='shared_log':
  (work/'lab/other.sh').write_text(body)
  launch([],current=False,command=command.replace(script,'lab/other.sh'))
 if change=='detached_receipt':
  job['helper_token']='wrong';receipt.write_text(json.dumps(job))
 first=collect.gpu_progress_as_worker(work,state,'gemini')
 if change:
  assert first==[]
 else:
  assert collect.process_args(Path('/proc',str(shell.pid)))==[b'bash',script.encode()]
  assert len(first)==1 and first[0]['step']==10
  shell.stdin.write(b'20\n');shell.stdin.flush()
  wait_for(lambda:collect.training_step(path.read_bytes())==20)
  second,=collect.gpu_progress_as_worker(work,state,'gemini')
  assert second['id']==first[0]['id'] and second['step']==20


@pytest.mark.parametrize('change',[None,'hidden_shell_operation','different_prefix','multiple_tools',
                                  'multiple_trainers','foreign_receipt','wrong_width','no_trainer'])
def test_truncated_native_command_reports_only_independent_owned_step(phase2_trainer,tmp_path,change):
 work,state,transcript,start=phase2_trainer
 (work/'.runtime/state.json').write_text(json.dumps(dict(state,status='running',last_response=100)))
 (work.parent/'run.json').write_text(json.dumps({'workers':[{'name':work.name,'kind':'gemini'}]}))
 if change!='no_trainer':
  shell,_,write=start('owned-run',truncated=True,extra_command=change=='hidden_shell_operation')
  line=collect.process_args(Path('/proc',str(shell.pid)))[2]
  assert len(line)==667
 else:
  (work/'metrics.jsonl').write_text('{"step":999,"tokens":1,"loss":1,"seconds":1}\n')
  line=b'sleep 1'+b' '*660
 if change=='different_prefix':line=b'sleep 1'+b' '*660
 display=line[:511 if change=='wrong_width' else 512].decode()+'…'
 transcript.write_text(json.dumps(gemini_command(command=display))+'\n')
 if change=='multiple_tools':
  with transcript.open('a') as stream:stream.write(json.dumps(gemini_command(index=43))+'\n')
 if change=='multiple_trainers':
  _,_,write_other=start('other-run',current=False);write_other(999)
 if change=='foreign_receipt':
  receipt,=(work/'.runtime/gpu-jobs').glob('*.json');job=collect.read(receipt)
  job.update(pid=job['helper_pid'],token=job['helper_token'],helper_pid=shell.pid,
             helper_token=collect.process_info(shell.pid)['token'])
  receipt.write_text(json.dumps(job))
 store=Store(tmp_path/'history')
 for sampled_at,step in [(20000,10),(20120,11),(21800,12)]:
  if change!='no_trainer':write(step)
  snapshot=collect.collect([work.parents[2]],'test-host-4')
  worker,=snapshot['workers']
  assert not worker['foreground_job'] and worker['job_progress_samples']==[]
  assert all(value not in json.dumps(snapshot,ensure_ascii=False) for value in ('owned-run','other-run','train_phase2.py','…'))
  snapshot['sampled_at']=worker['sampled_at']=sampled_at
  store.record(snapshot)
  result,=store.view(sampled_at)['workers']
  expected={'state':'unknown'}
  if change in (None,'hidden_shell_operation','different_prefix'):expected['owned_job_step']=step
  assert result['foreground_command_progress']==expected
  assert result['last_job_progress'] is None and 'long_command' not in result['gemini_incidents']
  assert result['health']==('needs_attention' if sampled_at==21800 else 'transient_error')
 result,=store.view(22200)['workers']
 assert result['foreground_command_progress']=={'state':'unknown'}
