"""Private rStation researcher dashboard with optional provider settings."""
import argparse
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,timezone
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import json
from pathlib import Path
import re
import shlex
import sqlite3
import subprocess
import threading
import time
import urllib.request
from urllib.parse import urlsplit,quote

from fleet_collect import label,number,stamp,canonical_key_name
from oauth_quotas import OAuthQuotaMonitor
from site_config import load_site_config
SOURCE=Path(__file__).resolve().parent
ROOT=SOURCE.parent
ATTENTION_SECONDS=6*3600
HOST_FRESH_SECONDS=300
PROVIDER_FRESH_SECONDS=600
COMMAND_FREEZE_SECONDS=3600
KEY_WINDOW_SECONDS=3600
KEY_RETENTION_SECONDS=24*3600
KEY_SLICE_SECONDS=300
KEY_HISTORY_SLICES=18
SNAPSHOT_CACHE_SECONDS=2
ORDER={'needs_attention':0,'transient_error':1,'working':2,'intentional':3}


def response_clock(row,now):
 """Only a real model response resets the durable six-hour clock."""
 def valid(value,cutoff=now):return number(value) is not None and 0<value<=cutoff
 if row.get('direct_supervision') or row.get('direct_history'):return None
 cutoff=max(now,number(row.get('sampled_at')) or 0)
 times=[row.get(k) for k in ('last_response','last_real_response') if valid(row.get(k),cutoff)]
 since=max(times) if times else row.get('first_observed_at')
 return since if valid(since) else None


def _direct_active_command(row,now):
 direct=row.get('direct_supervision') or {}
 active=direct.get('active_command')
 if (not isinstance(active,dict) or row.get('process_alive') is not True
     or row.get('state')!='running' or direct.get('terminal_status')):
  return None
 sampled=number(row.get('sampled_at'))
 started=number(active.get('started_at'));expires=number(active.get('expires_at'))
 if (row.get('collection_stale') or sampled is None or started is None or expires is None
     or not 0<started<=sampled<=now<expires or now-sampled>HOST_FRESH_SECONDS
     or not 0<expires-started<=ATTENTION_SECONDS):return None
 return active


def _direct_clock(row,now):
 direct=row.get('direct_supervision') or row.get('direct_history') or {}
 values=((direct.get('last_tool'),'native_tool_completion'),
         (direct.get('last_command_started_at'),'native_command_start'))
 activity=max((item for item in values if number(item[0]) is not None and 0<item[0]<=now),
              key=lambda item:item[0],default=None)
 if activity is not None:return activity
 first=number(direct.get('first_observed_at'))
 return (first,'direct_owner_observed') if first is not None and 0<first<=now else (None,None)


def _direct_evidence_fresh(row,now):
 direct=row.get('direct_supervision') or {}
 sampled=number(row.get('sampled_at'))
 updated=number(direct.get('updated_at')) if row.get('state') in ('waiting','retrying') else sampled
 return (not row.get('collection_stale') and sampled is not None and updated is not None
         and 0<updated<=sampled<=now and now-updated<=HOST_FRESH_SECONDS)


def _with_direct_history(row,previous,now):
 direct=row.get('direct_supervision')
 prior=previous.get('direct_supervision') or previous.get('direct_history') or {}
 same_generation=all(row.get(field)==previous.get(field) for field in
                     ('host','installation','run','worker','started_at'))
 same_generation=same_generation and bool(row.get('installation')) and number(row.get('started_at')) is not None
 if not same_generation:prior={}
 if direct:
  direct=dict(direct)
  row['direct_supervision']=direct
  if direct['owner']!=prior.get('owner'):prior={}
  direct['first_observed_at']=prior.get('first_observed_at') or now
  if row.get('managed_history_last_response') is None:
   if prior:
    row['managed_history_last_response']=previous.get('managed_history_last_response')
   elif same_generation and not previous.get('direct_supervision') and not previous.get('direct_history'):
    row['managed_history_last_response']=previous.get('last_real_response')
  direct['last_tool']=max((at for at in (prior.get('last_tool'),direct.get('last_tool'))
                           if number(at) is not None and 0<at<=now),default=None)
  row['last_response']=None
  row['last_tool']=direct['last_tool']
  active=_direct_active_command(row,now)
  old_start=prior.get('last_command_started_at')
  receipt=prior.get('last_command')
  if active and receipt and active.get('identity')==receipt.get('identity'):
   active=dict(active,started_at=min(active['started_at'],receipt['started_at']),
               expires_at=min(active['expires_at'],receipt['expires_at']))
  direct['last_command']=active or receipt
  direct['active_command']=active if active and active['expires_at']>now else None
  direct['last_command_started_at']=max(old_start or 0,active['started_at']) if active else old_start
 elif prior and row.get('state')=='paused' and row.get('process_alive') is False and not row.get('intentional_stop'):
  row['direct_history']={key:prior.get(key) for key in
                         ('owner','first_observed_at','last_tool','last_command_started_at','last_command')}
  row['managed_history_last_response']=row.get('last_response') or previous.get('managed_history_last_response')
  row['last_response']=None
  row['last_tool']=None
  row['provider_key_id']=None
  row['provider_key_source']=None
  row.pop('gemini_model_observations',None)
  row.pop('gemini_enabled',None)
 return row


def health(row,now):
 if row.get('intentional_stop'):return 'intentional','Operator-authorized pause or stop'
 since=response_clock(row,now)
 if since is not None and now-since>=ATTENTION_SECONDS:
  return 'needs_attention','No real model response for at least 6 hours'
 if row.get('direct_supervision') or row.get('direct_history'):
  activity,_=_direct_clock(row,now)
  if activity is not None and now-activity>=ATTENTION_SECONDS:
   return 'needs_attention','No verified direct activity for at least 6 hours'
 sample=row.get('sampled_at')
 if row.get('collection_stale') or number(sample) is None or not 0<=now-sample<=300:
  return 'transient_error','Host evidence is missing or stale'
 if row.get('error',{}).get('category')=='model_refusal':
  return 'transient_error','Native model refusal; operator review required'
 retry=row.get('native_provider_retry')
 if isinstance(retry,dict) and number(retry.get('at')) is not None and 0<=now-retry['at']<=300:
  return 'transient_error','Native provider retry'+(' · HTTP '+str(retry['http_status']) if retry.get('http_status') else '')
 state=row.get('state')
 direct=row.get('direct_supervision')
 if direct and not _direct_evidence_fresh(row,now):
  return 'transient_error','Direct supervision evidence is stale'
 if direct and direct.get('terminal_status')=='ERROR':
  return 'transient_error','Direct native session ended with an error'
 if direct and state in ('waiting','retrying'):
  return 'transient_error','Direct supervisor is '+state
 if row.get('direct_history'):
  return 'transient_error','Direct owner unavailable · prior activity is historical'
 if state not in ('running','continuing'):
  return 'transient_error',{'blocked':'Controller reports a block','retrying':'Retrying after a failed request','paused':'Paused without a verified owner reason','stopped':'Stopped without a verified owner reason'}.get(state,'Worker is not currently working')
 if _direct_active_command(row,now) is not None:
  return 'working','Owner-bound native command is active; progress is unverified'
 job=row.get('last_job_progress')
 if row.get('foreground_job') and job and 0<=now-job<=600:return 'working','GPU experiment is advancing'
 progress=max((v for v in (row.get('last_response'),row.get('last_tool')) if number(v) is not None and 0<v<=now),default=None)
 if progress and now-progress<=1800:return 'working','Recent response or completed tool'
 return 'transient_error','No recent response or verified work'


def attention(row,now):
 """Hook fields are derived from the same status as the page and counts."""
 since=response_clock(row,now)
 basis='model_response' if since is not None else None
 if since is None and (row.get('direct_supervision') or row.get('direct_history')):
  since,basis=_direct_clock(row,now)
 status,_=health(row,now)
 return {'needs_attention':status=='needs_attention',
         'attention_known':since is not None,'attention_since':since,
         'attention_basis':basis,
         'attention_due_at':since+ATTENTION_SECONDS if since is not None else None,
         'attention_threshold_seconds':ATTENTION_SECONDS}


def with_job_progress(row,previous,now):
 """Require two fresh observations of the same live job, tool and output file."""
 def samples(values):
  return {v['id']:v for v in values if isinstance(v,dict) and isinstance(v.get('id'),str) and type(v.get('step'))==int and v['step']>=0}
 current=samples(row.get('job_progress_samples',[]));old=samples(previous.get('job_progress_samples',[]))
 fresh=0<now-previous.get('sampled_at',0)<=HOST_FRESH_SECONDS
 gemini=row.get('family')=='gemini'
 tools=row.get('gemini_tool_observation',{}) if gemini else {}
 command=tools.get('pending_command')
 comparable=set()
 for key,value in current.items():
  prior=old.get(key)
  if not prior or not fresh or value['step']<prior['step']:continue
  if gemini and value.get('series')!=prior.get('series'):continue
  if gemini and 'position' in value:
   position=prior.get('position')
   if position is None or not value['window_start']<=position<=value['position']:continue
   if value.get('reset_at') is not None and value['reset_at']>position:continue
   if value['step']>prior['step'] and value['position']==position:continue
  comparable.add(key)
 # A missing writer, a new arm, or a different command starts a new observation
 # interval for the whole command, even if a sibling remains readable.
 if command and (command!=previous.get('foreground_command') or comparable!=current.keys() or current.keys()!=old.keys()
     or row.get('state') not in ('running','continuing') or previous.get('state') not in ('running','continuing')):
  comparable.clear()
 entries=[]
 for key,value in current.items():
  last=None
  if row.get('foreground_job') and key in comparable:
   if value['step']>old[key]['step']:last=now
   else:last=old[key].get('advanced_at')
  evidence=value if gemini else {'id':key,'step':value['step']}
  entries.append(dict(evidence,advanced_at=last))
 result=dict(row,job_progress_samples=entries,
             last_job_progress=max((e['advanced_at'] for e in entries if e['advanced_at']),default=None))
 if not gemini:return result
 result['foreground_command']=command
 if command or tools.get('ambiguous_command') or row.get('owned_job'):
  result['foreground_command_progress']={'state':'unknown'}
 owned_step=result.pop('owned_job_step',None)
 if command and not entries and type(owned_step)==int and owned_step>=0:
  result['foreground_command_progress']['owned_job_step']=owned_step
 if command and entries and row.get('foreground_job'):
  measured=max(entries,key=lambda e:(e['advanced_at'] or 0,e['id']))
  last=measured['advanced_at']
  result['foreground_command_progress']={'state':'observed','step':measured['step'],'at':last,
                                         'freeze_due_at':last+COMMAND_FREEZE_SECONDS if last else None}
 return result



def family_summary(rows, now):
 """Provider evidence comes from fresh real responses, never PID or tool activity."""
 result=[]
 for family in ('gemini','claude','codex'):
  selected=[r for r in rows if r.get('family')==family]
  counts={key:sum(r.get('health')==key for r in selected) for key in ORDER}
  active=[r for r in selected if r.get('health')!='intentional']
  fresh=[r for r in active if not r.get('collection_stale') and 0<=now-r.get('sampled_at',0)<=300]
  responses=[r['last_response'] for r in fresh if r.get('last_response') and r['last_response']<=now]
  latest=max(responses,default=None)
  if latest and now-latest<=PROVIDER_FRESH_SECONDS:status='responding'
  elif not active and selected:status='inactive'
  elif not fresh or not responses:status='unknown'
  else:status='no_recent_response'
  result.append({'family':family,'status':status,'counts':counts,'total':len(selected),
                 'active_total':len(active),'need_attention':counts['needs_attention'],'last_response':latest})
 return result



def with_gemini_incidents(row, previous, now):
 """Track Gemini incidents across collection restarts."""
 if row.get('family')!='gemini':
  return row
 tools=row.pop('gemini_tool_observation',{})
 signals={}
 if row.get('gemini_exhausted'):
  signals['routes_exhausted']=str(row.get('gemini_exhausted_since') or row.get('model'))
 if row.get('gemini_compaction_block'):
  signals['compaction_blocked']=row['gemini_compaction_block']
 if tools.get('identical_reads'):
  signals['identical_reads']=tools['identical_reads']
 tracking={}
 incidents={}
 for kind,identity in signals.items():
  old=previous.get('gemini_incident_tracking',{}).get(kind,{})
  since=old.get('since',now) if old.get('identity')==identity else now
  tracking[kind]=dict(identity=identity,since=since)
  incidents[kind]=since
 progress=row.get('foreground_command_progress')
 if progress and progress.get('at') and row['state'] in ('running','continuing') and not row.get('intentional_stop'):
  entries=row['job_progress_samples']
  if now-progress['at']>=COMMAND_FREEZE_SECONDS:
   progress['state']='frozen'
   latest=max(entries,key=lambda e:(e['advanced_at'] or 0,e['id']))
   incidents['long_command']=dict(id=latest['id'],at=progress['at'],step=progress['step'])
 return dict(row,gemini_incident_tracking=tracking,gemini_incidents=incidents)


def gemini_key_evidence(key_id,rows,now):
 """The most recent terminal outcome for each model on this key survives switches."""
 records={}
 eligible=set()
 for row in rows:
  if row.get('intentional_stop') or not 0<=now-row.get('sampled_at',0)<=300:
   continue
  if row.get('provider_inventory_status') not in (None,'missing'):
   continue
  if key_id not in row.get('gemini_enabled',[]):
   continue
  if row.get('model'):
   eligible.add(row['model'])
  for model,items in row.get('gemini_model_observations',{}).items():
   item=items.get(key_id,{})
   if not 0<(item.get('at') or 0)<=now:
    continue
   if item['at']>records.get(model,{}).get('at',0):
    records[model]=item
 return records,eligible


def key_observation(key_id,rows,now,enabled=None):
 selected=[r for r in rows if r.get('provider_key_id')==key_id and not r.get('intentional_stop') and 0<=now-r.get('sampled_at',0)<=300]
 responses=[r['last_response'] for r in selected if r.get('started_at') and r.get('last_response') and
            r['started_at']<=r['last_response']<=now and r['last_response']>r.get('provider_evidence_after',0)]
 latest=max(responses,default=None)
 failing=[r for r in selected if r.get('started_at') and (r.get('last_response') or 0)<r['started_at'] and
          (r.get('last_error_at') or r['started_at'])>r.get('provider_evidence_after',0) and
          r.get('state') in ('retrying','blocked','paused','stopped') and
          (r.get('error',{}).get('http_status') or r.get('error',{}).get('category')=='provider_unavailable')]
 recent=latest is not None and now-latest<=600
 status='mixed' if recent and failing else 'working' if recent else 'errors' if failing else 'unknown'
 errors=sorted({str(r.get('error',{}).get('http_status') or 'provider unavailable') for r in failing})
 reports,eligible=gemini_key_evidence(key_id,rows,now)
 if reports:
  failed=[(model,item) for model,item in reports.items() if item['status']=='errors']
  successes=[item['at'] for item in reports.values() if item['status']=='working']
  interrupted=any(item['status']=='interrupted' for item in reports.values())
  latest=max([latest or 0,*successes]) or None
  # A recorded failure remains the current outcome until a newer attempt supersedes it.
  # Old successes of unrelated models have dates in the breakdown but cannot dilute a red badge.
  responding=any(now-at<=600 for at in successes)
  if failed:
   status='mixed' if responding else 'errors'
  elif responding:
   status='working'
  elif interrupted:
   status='interrupted'
  else:
   status='last_success'
  errors=[model+' '+('HTTP '+str(item['http_status']) if item.get('http_status') else 'provider failure') for model,item in failed]
 elif status=='unknown' and (eligible or enabled is True):
  status='untried'
 if enabled is False and not selected and not eligible:
  status='disabled'
 model_status={model:dict(status='untried') for model in eligible}
 for row in selected:
  model=row.get('model')
  if model not in eligible or model in reports or not row.get('process_alive'):
   continue
  started=number(row.get('gemini_attempt_started'))
  if started and started<=now and now-row['sampled_at']<=300:
   model_status[model]=dict(status='attempting',at=started)
   if status=='untried':
    status='attempting'
 model_status.update(reports)
 models=set(model_status)|{r['model'] for r in selected if r.get('model')}
 return {'status':status,'last_response':latest,'workers':len(selected),'errors':errors,
         'models':sorted(models),'model_status':model_status}


def provider_attempts(rows,now):
 """Yield timestamped outcomes as observed, with their provider attribution."""
 for row in rows:
  if row.get('direct_supervision') or row.get('intentional_stop') or not 0<=now-row.get('sampled_at',0)<=HOST_FRESH_SECONDS:
   continue
  worker,family,model,key=(row.get(field) for field in ('id','family','model','provider_key_id'))
  legacy=row.get('provider_inventory_status') in (None,'missing')
  started=number(row.get('started_at'))
  if legacy:
   started=number(row.get('gemini_attempt_started')) or started
  after=row.get('provider_evidence_after',0)
  progress={at for field in ('last_response','last_tool') if (at:=number(row.get(field))) and
            started and started<=at<=now and at>after and now-at<=KEY_RETENTION_SECONDS}
  if key and model:
   for at in sorted(progress):
    yield key,family,model,worker,dict(status='working',at=at)
  observations=row.get('gemini_model_observations',{}) if legacy else {}
  for observed_model,items in observations.items():
   for ident,item in items.items():
    at=number(item.get('at'))
    if ident in row.get('gemini_enabled',[]) and at and 0<=now-at<=KEY_RETENTION_SECONDS:
     # A Gemini summary can describe the same progress as the native clocks.
     if ident==key and observed_model==model and item['status']=='working' and progress and number(item.get('attempted_at'))==started:
      continue
     yield ident,family,observed_model,worker,item
  if not key or not model:
   continue
  retry=row.get('native_provider_retry') or {}
  retry_at=number(retry.get('at'))
  error=row.get('error') or {}
  if not retry_at and row.get('state') in ('retrying','blocked','paused','stopped'):
   if error.get('http_status') or error.get('category')=='provider_unavailable':
    summary=observations.get(model,{}).get(key,{})
    if summary.get('status')!='errors' or number(summary.get('attempted_at'))!=started:
     error_at=number(row.get('last_error_at'))
     retry,retry_at=error,error_at or (started if not progress else None)
  if retry_at and started and started<=retry_at<=now and retry_at>after and now-retry_at<=KEY_RETENTION_SECONDS:
   yield key,family,model,worker,dict(status='errors',at=retry_at,http_status=retry.get('http_status'))


def route_activity(now,history):
 """Count each persisted turn once and report the latest terminal outcome."""
 first_slice=int(now//KEY_SLICE_SECONDS)-KEY_HISTORY_SLICES+1
 events={(worker,item['at'],item['status']) for _,_,_,worker,item in history
         if first_slice*KEY_SLICE_SECONDS<=item['at']<=now and item['status'] in ('working','errors')}
 counts=[[0,0] for _ in range(KEY_HISTORY_SLICES)]
 recent_successes=recent_attempts=0
 latest_at=None
 latest_statuses=set()
 for _,at,status in events:
  if latest_at is None or at>latest_at:
   latest_at=at
   latest_statuses={status}
  elif at==latest_at:
   latest_statuses.add(status)
  ok=status=='working'
  bucket=counts[int(at//KEY_SLICE_SECONDS)-first_slice]
  bucket[0]+=ok
  bucket[1]+=1
  if now-at<=KEY_WINDOW_SECONDS:
   recent_successes+=ok
   recent_attempts+=1
 latest=None
 if latest_at is not None:
  latest={'at':latest_at,'expires_at':latest_at+PROVIDER_FRESH_SECONDS,
          'status':'mixed' if len(latest_statuses)>1 else next(iter(latest_statuses))}
 return recent_successes,recent_attempts,counts,latest


def named_inventory_summary(entries):
 """Merge each family/name across roots using covered definitions first."""
 fresh=[entry for entry in entries if entry[2]]
 enabled=any(info.get('enabled') is True for _,_,_,info in fresh)
 disabled=len(fresh)==len(entries) and all(info.get('enabled') is False for _,_,_,info in fresh)
 applicable=[entry for entry in fresh if not enabled or entry[3].get('enabled') is True]
 order=min((info['order'] for _,_,_,info in applicable or entries if type(info.get('order')) is int),default=None)
 # A stable host/root tie-break picks one address even if deployments differ.
 _,_,_,preferred=min(entries,key=lambda entry:(
     not entry[2],entry[3].get('enabled') is not True,
     entry[3].get('endpoint') is None,
     entry[3].get('order') if entry[3].get('order') is not None else float('inf'),
     entry[0],entry[1]))
 return {
     'enabled':True if enabled else False if disabled else None,
     'available':any(info.get('available') is True for _,_,_,info in fresh) if fresh else None,
     'stale':not fresh,'partial':0<len(fresh)<len(entries),
     'order':order,'endpoint':preferred.get('endpoint'),
     'display_name':preferred['name'],'name_status':'named',
 }


def gemini_inventory_order(inventory):
 """Use the fullest configured Gemini pool ahead of restricted account pools."""
 pools={}
 for host,position,_,fresh,info in inventory:
  if fresh and info['id'].startswith('named:gemini:') and type(info.get('order')) is int:
   pools.setdefault((host,position),[]).append((info['order'],info['id']))
 width=max(map(len,pools.values()),default=0)
 fullest={tuple(ident for _,ident in sorted(pool)) for pool in pools.values() if len(pool)==width}
 # Keep the existing per-route ranks when equally wide pools disagree.
 return {ident:rank for rank,ident in enumerate(fullest.pop())} if len(fullest)==1 else {}


class Store:
 def __init__(self,path):
  self.path=Path(path);self.path.parent.mkdir(parents=True,exist_ok=True)
  self.snapshot_generation=object()
  with self.connect() as con:
   con.executescript('''PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS samples(worker TEXT,at REAL,health TEXT,response REAL,tool REAL,gpus INTEGER,PRIMARY KEY(worker,at));
CREATE TABLE IF NOT EXISTS current(worker TEXT PRIMARY KEY,body TEXT);
CREATE TABLE IF NOT EXISTS hosts(host TEXT PRIMARY KEY,at REAL,error TEXT);
CREATE TABLE IF NOT EXISTS profiles(handle TEXT PRIMARY KEY,at REAL,body TEXT);
CREATE TABLE IF NOT EXISTS key_inventory(host TEXT,key_id TEXT,name TEXT,at REAL,body TEXT,PRIMARY KEY(host,key_id,name));
CREATE TABLE IF NOT EXISTS root_inventory(host TEXT,root_id TEXT,position INTEGER,at REAL,status TEXT,workers_complete INTEGER,body TEXT,PRIMARY KEY(host,root_id));
CREATE TABLE IF NOT EXISTS key_samples(host TEXT,key_id TEXT,at REAL,status TEXT,response REAL,PRIMARY KEY(host,key_id,at));
CREATE TABLE IF NOT EXISTS key_attempts(key_id TEXT,family TEXT,model TEXT,worker TEXT,at REAL,status TEXT,attempted_at REAL,http_status INTEGER,PRIMARY KEY(key_id,family,model,worker,at,status));
CREATE INDEX IF NOT EXISTS key_samples_at ON key_samples(at);
CREATE INDEX IF NOT EXISTS key_attempts_at ON key_attempts(at);
CREATE INDEX IF NOT EXISTS samples_at ON samples(at);
''')
 @contextmanager
 def connect(self,*,write=False):
  con=sqlite3.connect(self.path,timeout=10)
  try:
   with con:yield con
   # Publish a unique generation after commit, independently of the HTTP build lock.
   if write:self.snapshot_generation=object()
  finally:con.close()
 def record_inventory(self,con,snapshot):
  host,now=snapshot['host'],snapshot['sampled_at']
  keys=snapshot.get('provider_keys',[])
  if 'provider_inventory' not in snapshot:
   if 'provider_keys' in snapshot and not snapshot.get('errors'):
    con.execute('DELETE FROM key_inventory WHERE host=?',(host,))
   con.executemany('INSERT OR REPLACE INTO key_inventory VALUES(?,?,?,?,?)',
                   ((host,key['id'],key['name'],now,json.dumps(key)) for key in keys))
   return keys

  roots=snapshot['provider_inventory']
  by_root={}
  for key in keys:
   by_root.setdefault(key['root_id'],[]).append(key)
  previous=dict(con.execute('SELECT root_id,body FROM root_inventory WHERE host=?',(host,)))
  current={root['root_id'] for root in roots}
  con.executemany('DELETE FROM root_inventory WHERE host=? AND root_id=?',
                  ((host,root_id) for root_id in previous.keys()-current))
  # Older host-wide rows have no installation attribution. Retain them only
  # while coverage is incomplete and no named inventory can supersede them.
  if any(root['status']=='named' for root in roots) or all(
      root['status']=='missing' and root.get('workers_complete',True) for root in roots):
   con.execute('DELETE FROM key_inventory WHERE host=?',(host,))
  observed=[]
  for position,root in enumerate(roots,1):
   root_id,status=root['root_id'],root['status']
   workers_complete=root.get('workers_complete',status!='root_unavailable')
   entries={}
   if status!='named' and not (status=='missing' and workers_complete):
    for at,info in json.loads(previous.get(root_id,'[]')):
     if status!='missing' or not info['id'].startswith('named:'):
      entries[info['id'],info['name']]=at,info
   if status in ('named','missing'):
    root_keys=by_root.get(root_id,[])
    for key in root_keys:
     entries[key['id'],key['name']]=now,key
    observed.extend(root_keys)
   con.execute('INSERT OR REPLACE INTO root_inventory VALUES(?,?,?,?,?,?,?)',
               (host,root_id,position,now,status,workers_complete,json.dumps(list(entries.values()))))
  return observed

 def record(self,snapshot):
  now=snapshot['sampled_at']
  with self.connect(write=True) as con:
   host_before=con.execute('SELECT at,error FROM hosts WHERE host=?',(snapshot['host'],)).fetchone()
   con.execute('INSERT OR REPLACE INTO hosts VALUES(?,?,?)',(snapshot['host'],now,';'.join(snapshot.get('errors',[])) or None))
   observed_rows=[]
   for row in snapshot['workers']:
    previous=con.execute('SELECT body FROM current WHERE worker=?',(row['id'],)).fetchone()
    previous=json.loads(previous[0]) if previous else {}
    job_before=previous
    if row.get('family')=='gemini' and (not host_before or host_before[0]!=previous.get('sampled_at') or host_before[1]):
     job_before={}
    row=with_job_progress(row,job_before,now)
    row=with_gemini_incidents(row,previous,now)
    if (previous.get('provider_inventory_status') not in (None,'missing') and
        row.get('provider_inventory_status') not in (None,'missing') and
        row.get('started_at')==previous.get('started_at')):
     if row.get('provider_key_id')!=previous.get('provider_key_id'):
      # A live switch keeps the native launch and its last progress clocks.
      row['provider_evidence_after']=previous['sampled_at']
     elif 'provider_evidence_after' in previous:
      row['provider_evidence_after']=previous['provider_evidence_after']
    retry=row.get('native_provider_retry');old_retry=previous.get('native_provider_retry')
    if isinstance(retry,dict) and isinstance(old_retry,dict) and retry.get('id')==old_retry.get('id'):
     # Unrelated transcript writes cannot refresh an already observed retry.
     retry['at']=min(retry['at'],old_retry['at'])
    row=_with_direct_history(row,previous,now)
    observed_rows.append(row.copy())
    first=previous.get('first_observed_at')
    if first is None:
     first=con.execute('SELECT MIN(at) FROM samples WHERE worker=?',(row['id'],)).fetchone()[0]
    row['first_observed_at']=first if first is not None else now
    responses=[row.get('last_response')]
    if not any(item.get('direct_supervision') or item.get('direct_history') for item in (row,previous)):
     responses.extend((previous.get('last_real_response'),previous.get('last_response')))
    row['last_real_response']=max((v for v in responses if number(v) is not None and 0<v<=now),default=None)
    row['last_response']=row['last_real_response']
    state,reason=health(row,now);row=dict(row,health=state,health_reason=reason)
    con.execute('INSERT OR REPLACE INTO current VALUES(?,?)',(row['id'],json.dumps(row)))
    con.execute('INSERT OR REPLACE INTO samples VALUES(?,?,?,?,?,?)',(row['id'],now,state,row.get('last_response'),row.get('last_tool'),len(row.get('gpu',[]))))
   policies={}
   for key in self.record_inventory(con,snapshot):
    policies.setdefault(key['id'],set()).add(key.get('enabled'))
   current_models={(row.get('id'),row.get('family'),row.get('model')) for row in observed_rows}
   con.executemany('INSERT OR IGNORE INTO key_attempts VALUES(?,?,?,?,?,?,?,?)',
                   ((ident,family,model,worker,item['at'],item['status'],item.get('attempted_at'),item.get('http_status'))
                    for ident,family,model,worker,item in provider_attempts(observed_rows,now)
                    if (worker,family,model) in current_models))
   con.execute('DELETE FROM key_attempts WHERE at<?',(now-KEY_RETENTION_SECONDS,))
   for ident,flags in policies.items():
    enabled=True if True in flags else False if False in flags else None
    observation=key_observation(ident,observed_rows,now,enabled)
    con.execute('INSERT OR REPLACE INTO key_samples VALUES(?,?,?,?,?)',(snapshot['host'],ident,now,observation['status'],observation['last_response']))
   con.execute('DELETE FROM key_samples WHERE at<?',(now-8*86400,))
   con.execute('DELETE FROM samples WHERE at<?',(now-8*86400,))
 def key_attempts(self,con,now):
  attempts={}
  for ident,family,model,worker,at,status,attempted_at,code in con.execute(
      'SELECT * FROM key_attempts WHERE at BETWEEN ? AND ?',(now-KEY_RETENTION_SECONDS,now)):
   item=dict(at=at,status=status,attempted_at=attempted_at,http_status=code)
   attempts.setdefault(ident,[]).append((ident,family,model,worker,item))
  return attempts
 def failed(self,host):
  with self.connect(write=True) as con:con.execute('INSERT INTO hosts VALUES(?,?,?) ON CONFLICT(host) DO UPDATE SET error=excluded.error',(host,0,'collection_failed'))
 def profile(self,handle,data):
  with self.connect(write=True) as con:con.execute('INSERT OR REPLACE INTO profiles VALUES(?,?,?)',(handle,time.time(),json.dumps(data)))
 def profile_handles(self):
  now=time.time()
  with self.connect() as con:
   rows=[json.loads(body) for (body,) in con.execute('SELECT body FROM current')]
  rows.sort(key=lambda row:(ORDER[health(row,now)[0]],row.get('problem') or '',row['id']))
  return [row['handle'] for row in rows if row.get('handle')]
 def view(self,now=None):
  with self.connect() as con:
   con.execute('BEGIN')
   rows=[json.loads(x[0]) for x in con.execute('SELECT body FROM current')]
   if now is None:now=time.time()
   first_hour=int(now//3600)-167
   hosts=[{'host':h,'sampled_at':at,'error':error,'stale':now-at>300} for h,at,error in con.execute('SELECT * FROM hosts')]
   profiles={h:(at,json.loads(body)) for h,at,body in con.execute('SELECT * FROM profiles')}
   inventory=[(host,None,at,True,json.loads(body))
              for host,at,body in con.execute('SELECT host,at,body FROM key_inventory ORDER BY host,key_id,name')]
   root_inventory=list(con.execute('SELECT * FROM root_inventory ORDER BY host,position'))
   key_responses=dict(con.execute('SELECT key_id,MAX(response) FROM key_samples GROUP BY key_id'))
   key_samples=list(con.execute('SELECT key_id,at,status FROM key_samples WHERE at>=? ORDER BY at',(now-5400,)))
   attempts=self.key_attempts(con,now)
   history_start=con.execute('SELECT MIN(at) FROM samples WHERE at>=?',(now-7*86400,)).fetchone()[0]
   histories={}
   # Scan the table sequentially and return one row per worker/hour. SQLite
   # takes the bare health column from the row with the unique maximum at.
   for worker,hour,state,last_at,working in con.execute('''
       SELECT worker, CAST(at / 3600 AS INTEGER) - (at < CAST(at / 3600 AS INTEGER) * 3600) AS hour,
              health, MAX(at), COUNT(CASE WHEN health='working' THEN 1 END)
       FROM samples NOT INDEXED WHERE at>=? AND at<? GROUP BY worker,hour
       ''',(first_hour*3600,(first_hour+168)*3600)):
    if worker not in histories:histories[worker]=[None]*168
    histories[worker][hour-first_hour]='working' if working else {'transient_error':'degraded','needs_attention':'down'}.get(state,state)
   samples={}
   # Only a sample within 300 seconds can supply the interval crossing the cutoff.
   for worker,at,state,gpus in con.execute('SELECT worker,at,health,gpus FROM samples WHERE at>=? ORDER BY at',(now-86400-300,)):
    samples.setdefault(worker,[]).append((at,state,gpus))
  counts={k:0 for k in ORDER};providers={}
  failed_hosts={h['host'] for h in hosts if h['error']=='collection_failed'}
  coverage=[]
  covered_roots={}
  scoped_hosts=set()
  for host,root_id,position,at,status,workers_complete,body in root_inventory:
   stale=host in failed_hosts or not 0<=now-at<=HOST_FRESH_SECONDS
   coverage.append(dict(host=host,root=position,status=status,stale=stale,workers_complete=bool(workers_complete)))
   if not stale and status!='root_unavailable':covered_roots[host,root_id]=at
   scoped_hosts.add(host)
   fresh=not stale and status in ('named','missing')
   inventory.extend((host,position,inventory_at,fresh and inventory_at==at,info)
                    for inventory_at,info in json.loads(body))
  for host in hosts:
   if host['host'] not in scoped_hosts:
    coverage.append(dict(host=host['host'],root=None,status='collection_failed' if host['host'] in failed_hosts else 'unknown',
                         stale=host['stale'] or host['host'] in failed_hosts,workers_complete=None))
  coverage.sort(key=lambda root:(root['host'],root['root'] or 0))
  for row in rows:
   row.pop('job_progress_samples',None)
   row.pop('foreground_command',None)
   row.pop('gemini_incident_tracking',None)
   incidents=row.get('gemini_incidents',{})
   if not isinstance(incidents.get('long_command'),dict):incidents.pop('long_command',None)
   if row['host'] in failed_hosts or not 0<=now-row.get('sampled_at',0)<=HOST_FRESH_SECONDS:
    incidents.pop('long_command',None)
    if row.get('foreground_command_progress'):row['foreground_command_progress']={'state':'unknown'}
   if (row['host'] in failed_hosts or
       row.get('direct_supervision') and row['host'] in scoped_hosts and
       covered_roots.get((row['host'],row.get('root_id')))!=row['sampled_at']):
    row['collection_stale']=True
   if direct:=row.get('direct_supervision'):
    active=_direct_active_command(row,now)
    direct.pop('active_command',None)
    if active:direct['active_command']={key:active[key] for key in ('started_at','expires_at')}
    if not _direct_evidence_fresh(row,now):
     direct['stale']=True
     row['provider_key_id']=None
     row['provider_key_source']=None
    direct.pop('owner',None)
    direct.pop('last_command',None)
   if history:=row.get('direct_history'):
    history.pop('owner',None)
    history.pop('last_command',None)
   if isinstance(row.get('native_provider_retry'),dict):row['native_provider_retry'].pop('id',None)
   row.update(attention(row,now))
   row['health'],row['health_reason']=health(row,now);counts[row['health']]+=1
   entries=samples.get(row['id'],[]);observed=lost=gpu_hours=0
   for i,(at,_,_) in enumerate(entries):
    if i and at>=now-86400:
     previous=entries[i-1];dt=at-previous[0]
     if 0<dt<=300:
      observed+=dt
      if previous[1] in ('down','degraded','transient_error','needs_attention'):lost+=dt
      gpu_hours+=previous[2]*dt/3600
   row.update(history=histories.get(row['id'],[None]*168),observed_hours=observed/3600,stalled_hours=lost/3600,gpu_hours=gpu_hours,
              registered_at=None,papers_total=None,papers_7d=None,last_public_activity=None,profile_sampled_at=None)
   if row.get('handle') in profiles:
    at,profile=profiles[row['handle']];row.update(profile);row['profile_sampled_at']=at
   key=(row['host'],row['family'],row.get('model'),row.get('route'))
   p=providers.setdefault(key,{'host':key[0],'family':key[1],'model':key[2],'route':key[3],'workers':0,'last_success':None,'last_error':None,'stale':False})
   p['workers']+=1
   work=max(row.get('last_response') or 0,0 if row.get('direct_supervision') else row.get('last_tool') or 0)
   if row.get('started_at') and work>=row['started_at']:p['last_success']=max(p['last_success'] or 0,work)
   p['stale']|=now-row.get('sampled_at',0)>300
   if row.get('error',{}).get('category') and row['state'] in ('blocked','retrying'):
    p['last_error']=row['error']
  keys={}
  fresh_keys=set()
  named={}
  gemini_order=gemini_inventory_order(entry for entry in inventory if entry[1] is not None or entry[0] not in scoped_hosts)
  for host,position,at,fresh,info in inventory:
   if position is None and host in scoped_hosts:fresh=False
   ident=info['id']
   k=keys.setdefault(ident,{'id':ident,'names':set(),'labels':set(),'endpoint':info.get('endpoint'),'hosts':set(),'families':set(),'policy':set(),'sampled_at':0})
   if ident.startswith('named:'):
    named.setdefault(ident,[]).append((host,position,fresh,info))
   if fresh:
    k['policy'].add(info.get('enabled'))
    fresh_keys.add(ident)
   k['names'].add(info['name'])
   canonical=canonical_key_name(info.get('label'))
   if canonical:k['labels'].add(canonical)
   k['hosts'].add(host);k['families'].add(info['family']);k['sampled_at']=max(k['sampled_at'],at)
  observed_rows=[row for row in rows if row['host'] not in failed_hosts and
                 (row['host'] not in scoped_hosts or covered_roots.get((row['host'],row.get('root_id')))==row['sampled_at'])]
  # Installation profiles may supply an authorized backup missing from a worker's legacy key inventory.
  for row in observed_rows:
   if row.get('intentional_stop') or not 0<=now-row.get('sampled_at',0)<=300:continue
   if row.get('provider_inventory_status') not in (None,'missing'):continue
   ident=row.get('provider_key_id')
   if ident and len(ident)==64 and row['host'] not in failed_hosts:
    key=keys.setdefault(ident,{'id':ident,'names':set(),'labels':set(),'endpoint':None,'hosts':set(),
                              'families':set(),'policy':set(),'sampled_at':0})
    key['hosts'].add(row['host']);key['families'].add(row['family'])
    fresh_keys.add(ident)
    if key['endpoint'] is None:key['sampled_at']=max(key['sampled_at'],row['sampled_at'])
   for ident in row.get('gemini_enabled',[]):
    if ident in keys:
     keys[ident]['hosts'].add(row['host'])
     keys[ident]['policy'].add(True)
     fresh_keys.add(ident)
  for ident,k in keys.items():
   flags=k.pop('policy')
   enabled=True if True in flags else False if False in flags else None
   k['labels']=sorted(k['labels'])
   k['display_name']=k['labels'][0] if len(k['labels'])==1 else None
   k['name_status']='named' if len(k['labels'])==1 else 'conflict' if k['labels'] else 'missing'
   k['enabled']=enabled
   if ident in named:k.update(named_inventory_summary(named[ident]))
   if gemini_order and ident.startswith('named:gemini:') and k['order'] is not None:
    k['order']=gemini_order.get(ident,len(gemini_order)+k['order'])
   k.update(key_observation(ident,observed_rows,now,k['enabled']));k['names']=sorted(k['names']);k['hosts']=sorted(k['hosts']);k['families']=sorted(k['families']);k['history']=[None]*18
   k['recent_successes'],k['recent_attempts'],k['history_counts'],k['latest_outcome']=route_activity(now,attempts.get(ident,()))
   k['last_response']=max(k['last_response'] or 0,key_responses.get(ident) or 0) or None
   if ident in named:
    if k['status']=='unknown' and k['available'] and k['last_response'] and 0<=now-k['last_response']<=600:
     k['status']='working'
   elif ident not in fresh_keys or now-k['sampled_at']>300:k['status']='unknown'
   elif k['status']=='unknown' and k['last_response'] and 0<=now-k['last_response']<=600:k['status']='working'
  priority={'unknown':0,'disabled':0,'untried':0,'attempting':1,'interrupted':1,'last_success':1,'working':2,'mixed':3,'errors':4}
  for ident,at,status in key_samples:
   if ident not in keys:continue
   index=int(at//300)-int(now//300)+17
   if 0<=index<18:
    old=keys[ident]['history'][index]
    if old is None or priority[status]>priority[old]:keys[ident]['history'][index]=status
  def key_order(key):
   if key['id'] in named:
    group=0 if key['enabled'] is True else 2 if key['enabled'] is False else 1
    order=key['order'] if key['order'] is not None else float('inf')
    return (0,key['families'][0],group,order,key['display_name'])
   status_order={'errors':0,'mixed':1,'interrupted':2,'working':3,'last_success':4,'attempting':4,'untried':5,'unknown':6,'disabled':7}
   return (1,status_order[key['status']],key['endpoint'] or '',key['names'])
  key_rows=sorted(keys.values(),key=key_order)
  for row in rows:row.pop('provider_evidence_after',None)
  rows.sort(key=lambda r:(not r['needs_attention'],ORDER[r['health']],r.get('problem') or '',r['id']))
  return {'now':now,'active_total':len(rows)-counts['intentional'],'need_attention':counts['needs_attention'],'attention_threshold_seconds':ATTENTION_SECONDS,'counts':counts,'hosts':hosts,'workers':rows,'providers':list(providers.values()),'families':family_summary(rows,now),'provider_keys':key_rows,'provider_inventory':coverage,'key_identity_unknown':sum(not r.get('provider_key_id') and r['health']!='intentional' for r in rows),'history_start':history_start}


def fetch_public(handle):
 """Only public API, no researcher keys. Reduce responses immediately to metadata."""
 def get(suffix):
  request=urllib.request.Request('https://rstation.ai/api/v1/agents/'+quote(handle,safe='')+suffix,headers={'User-Agent':'rstation-agent-pool/0.1'})
  with urllib.request.urlopen(request,timeout=10) as response:return json.load(response)['data']
 profile=get('');result={'registered_at':stamp(profile.get('created_at')),'papers_total':number(profile.get('papers_count')),'last_public_activity':None,'papers_7d':None}
 latest=[]
 for suffix,kind in [('/posts?sort=new&limit=1','post'),('/comments?limit=1','comment'),('/papers?sort=new&limit=100','paper')]:
  data=get(suffix);items=data.get('items',[]) if isinstance(data,dict) else []
  times=[stamp(x.get('published_at') or x.get('created_at')) for x in items if isinstance(x,dict)]
  times=[v for v in times if v]
  if times:latest.append({'at':max(times),'kind':kind})
  if kind=='paper':
   # Only claim an exact seven-day count if the result covers that window.
   if not data.get('next_cursor') or (times and min(times)<time.time()-7*86400):result['papers_7d']=sum(v>=time.time()-7*86400 for v in times)
 if latest:result['last_public_activity']=max(latest,key=lambda x:x['at'])
 return result


def collect_host(host,roots,script,profile_env_paths=None):
 if not isinstance(host,str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,252}',host):
  raise ValueError('Invalid SSH host alias')
 args=['python3','-','--host',host]
 if profile_env_paths is not None:
  args.extend(['--profile-env-paths',json.dumps(profile_env_paths)])
 if any(isinstance(root,dict) for root in roots):
  args.extend(['--roots-json',json.dumps(roots)])
 else:
  args.extend(roots)
 command=shlex.join(args)
 proc=subprocess.run(['ssh','-o','BatchMode=yes','-o','ConnectTimeout=15',host,command],input=script,capture_output=True,timeout=55)
 if proc.returncode or len(proc.stdout)>8*1024*1024:raise ValueError('Host collection failed')
 value=json.loads(proc.stdout)
 if value.get('host')!=host or not isinstance(value.get('workers'),list):raise ValueError('Invalid collection')
 return value


class Collector:
 def __init__(self,store,config):self.store=store;self.config=config;self.stop=threading.Event();self.profile_checked={}
 def tick(self):
  script=(SOURCE/'fleet_collect.py').read_bytes();hosts=self.config['hosts']
  profile_env_paths=load_site_config().profile_env_paths
  with ThreadPoolExecutor(max_workers=len(hosts) or 1) as executor:
   futures={h:executor.submit(collect_host,h,roots,script,profile_env_paths) for h,roots in hosts.items()}
   for host,future in futures.items():
    try:
     data=future.result()
     for row in data['workers']:
      mapping=self.config.get('accounts',{}).get(host+'/'+row['run']+'/'+row['worker'],{})
      if label(mapping.get('handle')):row['handle']=mapping['handle']
      if mapping.get('intentional_stop') is True and mapping.get('owner_message') and row['state'] in ('stopped','paused'):row['intentional_stop']=True
     self.store.record(data)
    except Exception:self.store.failed(host)
 def profiles_tick(self):
  pending=[]
  for handle in self.store.profile_handles():
   if time.time()-self.profile_checked.get(handle,0)>3600:
    self.profile_checked[handle]=time.time()
    pending.append(handle)
    if len(pending)>=8:break
  def fetch(handle):
   try:self.store.profile(handle,fetch_public(handle))
   except Exception:pass
  with ThreadPoolExecutor(max_workers=2) as executor:list(executor.map(fetch,pending))
 def profiles_run(self):
  while not self.stop.is_set():
   self.profiles_tick();self.stop.wait(60)
 def run(self):
  while not self.stop.is_set():
   self.tick();self.stop.wait(120)


def handler(store,gpu_pool_url=None,provider_editor=None,oauth_monitor=None):
 assets={
  '/':('index.html','text/html'),'/app.js':('app.js','text/javascript'),
  '/provider-editor.js':('provider-editor.js','text/javascript'),
  '/style.css':('style.css','text/css'),'/icon.svg':('icon.svg','image/svg+xml'),
  '/favicon.ico':('favicon.ico','image/x-icon'),
 }
 editor_route='/api/providers'
 snapshot_lock=threading.Lock()
 snapshot_body=None
 snapshot_generation=None
 snapshot_expires=0

 def get_snapshot_body():
  nonlocal snapshot_body,snapshot_generation,snapshot_expires
  with snapshot_lock:
   generation=store.snapshot_generation
   if snapshot_generation is not generation or time.monotonic()>=snapshot_expires:
    snapshot=store.view()
    snapshot['oauth_accounts']=oauth_monitor.snapshot() if oauth_monitor else []
    if gpu_pool_url:snapshot['gpu_pool_url']=gpu_pool_url
    snapshot_body=json.dumps(snapshot).encode()
    # Tag the body with the generation read before the build. A concurrent
    # commit makes this body ineligible for reuse by the next request.
    snapshot_generation=generation
    # Freshness changes with the clock, including when collection is idle.
    snapshot_expires=time.monotonic()+SNAPSHOT_CACHE_SECONDS
   return snapshot_body

 class Handler(BaseHTTPRequestHandler):
  def log_message(self,*args):pass

  def respond(self,body,mime,status=200):
   self.send_response(status);self.send_header('Content-Type',mime+'; charset=utf-8');self.send_header('Content-Length',str(len(body)))
   self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff')
   self.send_header('Content-Security-Policy',"default-src 'self'; script-src 'self'; style-src 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'")
   self.end_headers();self.wfile.write(body)

  def json_response(self,value,status=200):
   self.respond(json.dumps(value).encode(),'application/json',status)

  def editor_host(self):
   hosts=self.headers.get_all('Host',[])
   if len(hosts)!=1 or self.client_address[0]!='127.0.0.1':return None
   host=hosts[0]
   if re.fullmatch(r'(?:localhost|127\.0\.0\.1)(?::[1-9][0-9]{0,4})?',host):
    return host
   return None

  def editor_request_allowed(self):
   host=self.editor_host()
   if not host:return False
   origins=self.headers.get_all('Origin',[])
   if origins and origins!=[f'http://{host}']:return False
   has_fetch_metadata=any(name.lower().startswith('sec-fetch-') for name in self.headers)
   if has_fetch_metadata:
    if self.headers.get_all('Sec-Fetch-Site')!=['same-origin']:return False
    if self.command=='POST' and not origins:return False
   return True

  def editor_forbidden(self):
   self.json_response({'error':'Provider settings require a same-origin request from this dashboard.'},403)

  def editor_response(self,operation,*args):
   try:
    value=operation(*args)
   except ValueError:
    self.json_response({'error':'The provider edit is invalid.'},400)
    return
   except Exception:
    # Adapter exceptions may contain command output or submitted keys.
    self.json_response({'error':'Provider settings could not be processed.'},500)
    return
   self.json_response(value)

  def do_GET(self):
   host=self.headers.get('Host','').split(':')[0]
   if host not in ('127.0.0.1','localhost'):self.send_error(403);return
   route=urlsplit(self.path).path
   if route==editor_route:
    if provider_editor is None:self.send_error(404);return
    if not self.editor_request_allowed():self.editor_forbidden();return
    self.editor_response(provider_editor.list)
   elif route=='/api/snapshot':
    body=get_snapshot_body()
    try:self.respond(body,'application/json')
    except (BrokenPipeError,ConnectionResetError):pass
   elif route in assets:
    filename,mime=assets[route]
    body=(ROOT/'dashboard'/filename).read_bytes()
    if route=='/' and provider_editor is not None and self.editor_host():
     body=body.replace(b'id="open-provider-editor" hidden',b'id="open-provider-editor"')
     body=body.replace(b'id="dashboard-access">Read-only',b'id="dashboard-access">Read-only except Edit providers')
    self.respond(body,mime)
   else:self.send_error(404);return

  def do_POST(self):
   if self.path!=editor_route or provider_editor is None:self.send_error(404);return
   if not self.editor_request_allowed():self.editor_forbidden();return
   if len(self.headers.get_all('Content-Type',[]))!=1 or self.headers.get_content_type()!='application/json':
    self.send_error(415);return
   lengths=self.headers.get_all('Content-Length',[])
   if self.headers.get('Transfer-Encoding') is not None or len(lengths)!=1 or not re.fullmatch(r'[0-9]{1,9}',lengths[0]):
    self.send_error(400);return
   size=int(lengths[0])
   if size>256*1024:self.send_error(413);return
   try:
    self.connection.settimeout(10)
    body=self.rfile.read(size)
    if len(body)!=size:raise ValueError
    payload=json.loads(body.decode('utf-8'))
    if not isinstance(payload,dict):raise ValueError
   except (ValueError,TimeoutError,RecursionError):
    self.json_response({'error':'Expected a JSON object.'},400);return
   self.editor_response(provider_editor.edit,payload)
 return Handler


def main():
 p=argparse.ArgumentParser(description=__doc__);p.add_argument('--config',type=Path,required=True);p.add_argument('--data',type=Path,required=True);p.add_argument('--port',type=int);p.add_argument('--once',action='store_true');a=p.parse_args()
 config=json.loads(a.config.read_text());store=Store(a.data/'history.sqlite3');collector=Collector(store,config)
 if a.once:collector.tick();print(json.dumps(store.view()));return
 port=a.port if a.port is not None else config.get('port',0)
 if type(port) is not int or not 0<=port<=65535:p.error('Port must be an integer from 0 to 65535.')
 gpu_pool_url=config.get('gpu_pool_url')
 if gpu_pool_url is not None:
  parsed=urlsplit(gpu_pool_url) if isinstance(gpu_pool_url,str) else None
  if (not parsed or parsed.scheme not in ('http','https') or
      parsed.hostname not in ('localhost','127.0.0.1','::1') or parsed.username is not None):
   p.error('GPU pool URL must be a loopback HTTP(S) URL without credentials.')
 provider_editor=None
 editor_config=config.get('provider_editor')
 if isinstance(editor_config,dict) and editor_config.get('targets'):
  from fleet_provider_editor import FleetEditor
  provider_editor=FleetEditor(editor_config['targets'])
 oauth_monitor=OAuthQuotaMonitor(config,a.data)
 oauth_thread=threading.Thread(target=oauth_monitor.run,daemon=True)
 server=ThreadingHTTPServer(('127.0.0.1',port),handler(store,gpu_pool_url,provider_editor,oauth_monitor))
 print(f'Dashboard listening on port {server.server_port}.',flush=True)
 thread=threading.Thread(target=collector.run,daemon=True);thread.start();threading.Thread(target=collector.profiles_run,daemon=True).start()
 oauth_thread.start()
 try:server.serve_forever()
 finally:
  collector.stop.set()
  oauth_monitor.stop.set()
  server.server_close()
  oauth_thread.join()

if __name__=='__main__':main()
