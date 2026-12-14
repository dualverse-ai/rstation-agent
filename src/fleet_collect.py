"""Read-only host collector. Output contains allowlisted operational metadata only."""
import argparse
from contextlib import closing
from datetime import datetime
import hashlib
from itertools import islice
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
import unicodedata
from urllib.parse import urlsplit

STATES={'running','waiting','retrying','blocked','paused','stopped','continuing','starting','sleeping','not_started','unknown'}
ERRORS={'provider_unavailable','model_refusal','session_unavailable','infra_transient','local_launch_error','route_selection_conflict','session_adoption_failed','worker_control_failed','provider_session_conflict'}
PROVIDER_FAMILIES=('gemini','claude','codex')
PROVIDER_NAME=re.compile(r'[A-Za-z0-9_]{1,40}')
PROVIDER_DEFINITION=re.compile(r'(GEMINI|CLAUDE|CODEX)_([A-Za-z0-9_]{1,40})_(?:API_KEY|BASE_URL)')
PROVIDER_FILE_LIMIT=1024*1024


def read(path,*,strict=False):
 try:
  if path.stat().st_size>8*1024*1024:raise ValueError('JSON metadata is too large')
  value=json.loads(path.read_text())
  if not isinstance(value,dict):raise ValueError('Expected JSON metadata object')
  return value
 except (OSError,ValueError,RecursionError):
  if strict:raise
  return {}


def label(value):return value if isinstance(value,str) and re.fullmatch(r'[A-Za-z0-9_.:/@+-]{1,160}',value) else None

def canonical_key_name(value):
 # Inputs must already distinguish provider, token group and purpose with underscores.
 if not isinstance(value,str) or len(value)>100 or value.count('_')<2:return None
 if value.startswith(('RSTATION_','PERSONAL_','STATION_','CODEX_','CLAUDE_','GEMINI_','GOOGLE_')):return None
 name=unicodedata.normalize('NFC',re.sub(r'[- ]+','_',value.casefold()))
 parts=name.split('_')
 if len(name)>100 or not re.fullmatch(r'[a-z0-9]+',parts[0]):return None
 if any(not part or any(not (unicodedata.category(c).startswith('L') or unicodedata.category(c)=='Nd') for c in part) for part in parts[1:]):return None
 return name


def number(value):return value if type(value) in (int,float) and math.isfinite(value) and value>=0 else None

def stamp(value):
 if number(value) is not None:return value
 try:return datetime.fromisoformat(value.replace('Z','+00:00')).timestamp() if isinstance(value,str) else None
 except ValueError:return None


def alive(pid,token):
 if not pid or not token:return False
 try:
  row=Path('/proc',str(int(pid)),'stat').read_text().rsplit(')',1)[1].split()
  return row[0] not in ('Z','X') and row[19]==str(token)
 except (OSError,ValueError,IndexError):return False


def error(state):
 category=state.get('last_failure_category')
 for key in ('worker_control_hold','session_adoption','worker_control'):
  category=state.get(key,{}).get('failure_category') or category
 if state.get('local_launch_error'):category='local_launch_error'
 if state.get('blocked_reason')=='model_refusal':category='model_refusal'
 if category=='model_refusal':return {'category':category,'http_status':None}
 if category not in ERRORS:category='unknown' if state.get('last_error') or state.get('blocked_reason') else None
 # Never emit provider text; extract only an HTTP status number.
 match=re.search(r'\b(?:HTTP(?:/\d(?:\.\d)?)?\s+|Error\s*:?\s*)(429|4\d\d|5\d\d)\b',str(state.get('last_error',''))[:4000],re.I)
 return {'category':category,'http_status':int(match[1]) if match else None}


# This code is embedded in the single read-only host collector.

def process_provider_environment(pid,token):
 """Inspect only an identified rStation process; secret values never leave the host."""
 if not alive(pid,token):return {}
 allowed={prefix+family+'_'+backup+field for prefix in ('','RSTATION_WORKER_') for family in ('CODEX','CLAUDE','GEMINI') for backup in ('','BACKUP_') for field in ('API_KEY','BASE_URL','HTTP_PROXY','HTTPS_PROXY')}
 allowed.update(('ANTHROPIC_API_KEY','ANTHROPIC_BASE_URL','GOOGLE_GEMINI_BASE_URL'))
 try:
  raw=Path('/proc',str(int(pid)),'environ').read_bytes()
  if len(raw)>1024*1024:return {}
  values={}
  for item in raw.split(b'\0'):
   name,sep,value=item.partition(b'=')
   name=name.decode('ascii',errors='ignore')
   if sep and name in allowed:values[name]=value.decode('utf-8',errors='replace')
  return values if alive(pid,token) else {}
 except (OSError,ValueError):return {}


def safe_endpoint(value):
 try:
  p=urlsplit(value)
  if p.scheme not in ('https','http') or not p.hostname:return None
  host=p.hostname
  if not re.fullmatch(r'[A-Za-z0-9.:-]{1,253}',host):return None
  if ':' in host:host='['+host+']'
  # Omit userinfo, query, fragment, and arbitrary path segments that may be tokens.
  path=p.path if p.path in ('','/','/v1','/v1/','/v1beta','/v1beta/','/api','/api/','/anthropic','/anthropic/') else ''
  return p.scheme+'://'+host+(':'+str(p.port) if p.port else '')+path.rstrip('/')
 except (TypeError,ValueError):return None


def provider_hostname(value):
 """Extract hostname only from an HTTP(S) provider address."""
 if not value.startswith(('http://','https://')):
  return None
 try:
  hostname=urlsplit(value).hostname
  if hostname and re.fullmatch(r'[A-Za-z0-9.:-]{1,253}',hostname):
   return hostname
 except ValueError:
  pass
 return None


def provider_file_settings(text):
 """Match launcher providers.env parsing while running as a standalone collector."""
 settings={}
 for line in text.splitlines():
  line=line.strip()
  if not line or line.startswith('#') or '=' not in line:
   continue
  key,_,value=line.partition('=')
  value=value.strip()
  if len(value)>1 and value[0]==value[-1] and value[0] in "\"'":
   value=value[1:-1]
  settings[key.strip()]=value
 return settings


def named_provider_id(family,name):
 if family in PROVIDER_FAMILIES and isinstance(name,str) and PROVIDER_NAME.fullmatch(name):
  return f'named:{family}:{name}'
 return None


def named_provider_attribution(runtime,state,family,active):
 launch=state.get('launches')
 if active and family in PROVIDER_FAMILIES and type(launch)==int and launch>0:
  path=runtime/f'launch_{launch:06d}'/'provider-route.json'
  try:
   if not stat.S_ISREG(path.lstat().st_mode):return None,None
   route=read(path,strict=True)
  except FileNotFoundError:
   pass
  except (OSError,ValueError,RecursionError):
   return None,None
  else:
   ident=named_provider_id(family,route.get('provider'))
   return ident,'native provider route' if ident else None
 ident=named_provider_id(family,state.get('launch_route_id'))
 return ident,'named launch record' if ident else None


def named_provider_inventory(path,coverage_root):
 try:
  if not coverage_root.is_dir():
   return 'root_unavailable',[]
 except OSError:
  return 'root_unavailable',[]

 try:
  info=path.stat()
 except FileNotFoundError:
  # A dangling link is a read failure, so it cannot activate the legacy fallback.
  try:
   return ('read_error' if path.is_symlink() else 'missing'),[]
  except OSError:
   return 'read_error',[]
 except OSError:
  return 'read_error',[]
 if not stat.S_ISREG(info.st_mode) or info.st_size>PROVIDER_FILE_LIMIT:
  return 'read_error',[]
 try:
  with path.open('rb') as stream:
   raw=stream.read(PROVIDER_FILE_LIMIT+1)
  if len(raw)>PROVIDER_FILE_LIMIT:
   return 'read_error',[]
  settings=provider_file_settings(raw.decode('utf-8'))
 except (OSError,UnicodeError):
  return 'read_error',[]

 definitions={family:{} for family in PROVIDER_FAMILIES}
 for key in settings:
  if match:=PROVIDER_DEFINITION.fullmatch(key):
   family,name=match.groups()
   definitions[family.lower()][name]=None

 inventory=[]
 for family in PROVIDER_FAMILIES:
  prefix=family.upper()+'_'
  listed={}
  for part in settings.get(prefix+'PROVIDERS','').split(','):
   name=part.strip()
   if PROVIDER_NAME.fullmatch(name):
    listed.setdefault(name,None)
  order={name:i for i,name in enumerate(listed)}
  for name in listed|definitions[family]:
   endpoint=provider_hostname(settings.get(prefix+name+'_BASE_URL','').strip())
   available=bool(endpoint and settings.get(prefix+name+'_API_KEY','').strip())
   if available or name in order:
    inventory.append({'id':named_provider_id(family,name),'name':name,'family':family,
                      'endpoint':endpoint,'available':available,
                      'enabled':name in order if available else None,'order':order.get(name)})
 return 'named',inventory


def key_metadata(key,endpoint,family,index,source):
 endpoint=safe_endpoint(endpoint)
 if not isinstance(key,str) or not key or not endpoint or family not in ('codex','claude','gemini'):return None
 ident=hashlib.sha256((endpoint+'\0'+key).encode()).hexdigest()
 return {'id':ident,'name':family.capitalize()+' '+('primary' if index==0 else 'backup '+str(index)),
         'endpoint':endpoint,'family':family,'route':index+1,'source':source}


def configured_pool(env,family):
 """Mirror launcher routes: dedicated fields only, no generic fallback."""
 prefix='RSTATION_WORKER_'+family.upper()+'_'
 def value(field):return env.get(prefix+field,'') or ''
 fields=('api_key','base_url','http_proxy','https_proxy')
 primary={f:value(f.upper()).strip() for f in fields}
 if not primary['api_key'] or not primary['base_url']:return []
 backups={f:[v.strip() for v in value('BACKUP_'+f.upper()).split(';')] if value('BACKUP_'+f.upper()) else [] for f in fields}
 count=len(backups['api_key'])
 if any(not k for k in backups['api_key']):return []
 if any(v and len(v)!=count for v in backups.values()):return []
 pool=[primary]
 for i in range(count):
  route={f:values[i] if values else '' for f,values in backups.items()}
  route['base_url']=route['base_url'] or primary['base_url']
  pool.append(route)
 return pool


def validate_profile_env_paths(paths):
 if not isinstance(paths,list) or any(
  not isinstance(path,str) or not path.strip() or '\0' in path for path in paths
 ):
  raise ValueError('Expected a list of nonempty profile environment paths')
 return tuple(paths)


def profile_environment(root,paths=None,failures=None):
 """Read literal rStation-purpose assignments; never execute or source shell code."""
 if paths is None:paths=('.env','.internal/provider.env')
 paths=(Path(root)/(Path(path).expanduser() if path=='~' or path.startswith('~/') else Path(path))
        for path in paths)
 return read_profile_environment(paths,failures=failures) if failures is not None else read_profile_environment(paths)


def read_profile_environment(paths,*,failures=None):
 import shlex
 result={}
 for path in paths:
  try:
   if path.stat().st_size>1024*1024:raise ValueError('Legacy profile is too large')
   lines=path.read_text().splitlines()
  except FileNotFoundError:
   continue
  except (OSError,ValueError):
   if failures is not None:failures.append('profile_unavailable')
   continue
  for line in lines:
   match=re.match(r'\s*(?:export\s+)?((?:RSTATION_WORKER_)?(?:CODEX|CLAUDE|GEMINI)_(?:BACKUP_)?(?:API_KEY|BASE_URL|HTTP_PROXY|HTTPS_PROXY))=(.*)$',line)
   if not match:continue
   try:parts=shlex.split(match[2],comments=True)
   except ValueError:continue
   if len(parts)!=1 or '$' in parts[0] or '`' in parts[0]:continue
   result[match[1]]=parts[0]
 return result


def pool_fingerprint(pool,env=None,family=None):
 return hashlib.sha256(json.dumps(pool,sort_keys=True,separators=(',',':')).encode()).hexdigest()

def worker_key_inventory(run,worker,state,controller_env,profile_env=None):
 family=worker.get('kind');pool=configured_pool(controller_env,family) if family in ('codex','claude','gemini') else []
 registry=read(run/'.provider-control/providers.json');record=registry.get('workers',{}).get(worker['name'])
 source='controller configuration'
 expected=state.get('providers',{}).get('pool_sha256') or state.get('worker_control',{}).get('pool_sha256') or state.get('session_adoption',{}).get('provider_route',{}).get('pool_sha256')
 verified=bool(pool) and (not expected or pool_fingerprint(pool)==expected)
 if not controller_env and profile_env:
  pool=configured_pool(profile_env,family) if family in ('codex','claude','gemini') else []
  source='configured profile; connection unverified'
  expected=state.get('providers',{}).get('pool_sha256') or state.get('worker_control',{}).get('pool_sha256') or state.get('session_adoption',{}).get('provider_route',{}).get('pool_sha256')
  verified=bool(pool and expected and pool_fingerprint(pool,profile_env,family)==expected)
  if verified:source='matching saved route fingerprint'
 if isinstance(record,dict):
  revision=state.get('providers',{}).get('revision',0)
  if revision==record.get('revision'):pool=record.get('after',[]);source='active provider revision';verified=True
  elif revision==record.get('before_revision'):pool=record.get('before',[]);source='active provider revision';verified=True
  else:pool=[];verified=False
  pool=[{k:v for k,v in r.items() if k!='id'} for r in pool if isinstance(r,dict)]
  if expected and pool_fingerprint(pool)!=expected:verified=False
 result=[]
 for i,r in enumerate(pool):
  if not isinstance(r,dict):continue
  meta=key_metadata(r.get('api_key'),r.get('base_url'),family,i,source)
  if meta:result.append(meta)
 selected=None;index=state.get('route_index')
 if verified and type(index)==int and 0<=index<len(pool):selected=key_metadata(pool[index].get('api_key'),pool[index].get('base_url'),family,index,source)
 native=process_provider_environment(state.get('pid'),state.get('pid_token'))
 names={'codex':('CODEX_API_KEY','CODEX_BASE_URL'),'claude':('ANTHROPIC_API_KEY','ANTHROPIC_BASE_URL'),'gemini':('GEMINI_API_KEY','GOOGLE_GEMINI_BASE_URL')}
 if family in names and native:
  key_name,url_name=names[family];actual=key_metadata(native.get(key_name),native.get(url_name),family,index if type(index)==int else 0,'live worker connection')
  if actual:selected=actual;result.append(actual)
 return result,selected


def process_info(pid):
 try:
  fields=Path('/proc',str(int(pid)),'stat').read_text().rsplit(')',1)[1].split()
  if fields[0] in ('Z','X'):return None
  return {'parent':int(fields[1]),'token':fields[19]}
 except (OSError,ValueError,IndexError):return None


DIRECT_SID=re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')
DIRECT_TRANSCRIPT_LIMIT=16*1024*1024


def _direct_process_identity(pid,token):
 """Distinguish a live matching process, an exited process and an unreadable PID."""
 if type(pid) is not int or pid<=0 or not isinstance(token,str) or not token.isdecimal():
  return None
 try:
  fields=Path('/proc',str(pid),'stat').read_text().rsplit(')',1)[1].split()
  if fields[19]!=token:return None
  if fields[0] in ('Z','X'):return False
  return {'parent':int(fields[1])}
 except (FileNotFoundError,ProcessLookupError):return False
 except (OSError,ValueError,IndexError):return None


def _direct_file(path,limit):
 fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
 with os.fdopen(fd,'rb') as stream:
  info=os.fstat(stream.fileno())
  if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or info.st_size>limit:
   raise ValueError('Invalid direct supervision file')
  data=stream.read(limit+1)
  if len(data)>limit:raise ValueError('Direct supervision file is too large')
  return data


def _direct_json(path):
 value=json.loads(_direct_file(path,128*1024))
 if not isinstance(value,dict):raise ValueError('Expected direct supervision object')
 return value


def _direct_provider(slot,receipt,configured=None):
 route=receipt.get('route',receipt.get('provider'))
 if route is None and configured is not None:route=configured.get('direct_provider')
 if not isinstance(route,str) or not PROVIDER_NAME.fullmatch(route):return None
 if configured is not None and configured.get('direct_provider',route)!=route:return None
 if receipt.get('selected_route',route)!=route:return None
 try:recorded=_direct_json(slot/'provider-route.json').get('provider')
 except FileNotFoundError:recorded=route
 return route if recorded==route else None


def _direct_command_line(step):
 info=step.get('tool_info')
 parameters=info.get('parameters') if isinstance(info,dict) else None
 if isinstance(parameters,str):
  try:parameters=json.loads(parameters)
  except (ValueError,RecursionError):return None
 command=parameters.get('CommandLine') if isinstance(parameters,dict) else None
 if isinstance(command,str) and 0<len(command)<=32768 and not command.endswith('…') and '\0' not in command:
  return command


def _direct_transcript(slot,work,sid,model,started,now):
 """Read bounded native evidence and retain only completion metadata."""
 data=_direct_file(slot/'transcript.jsonl',DIRECT_TRANSCRIPT_LIMIT)
 if not data.endswith(b'\n'):return None
 initialized=False
 done={};active={};commands={};terminal=None;finished=set()
 utc=r'([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?Z)'
 for raw in data.split(b'\n')[:-1]:
  event=json.loads(raw)
  if not isinstance(event,dict) or terminal is not None:return None
  step=event.get('step_update');result=event.get('result')
  for item in (event,step,result):
   if isinstance(item,dict) and item.get('conversation_id',sid)!=sid:return None
  if event.get('event')=='init':
   init=event.get('init')
   if (initialized or event.get('conversation_id')!=sid or not isinstance(init,dict)
       or init.get('cwd')!=str(work) or init.get('model')!=model):return None
   initialized=True
  if not initialized:return None
  if event.get('event')=='result':
   terminal=result.get('status') if isinstance(result,dict) else None
   if terminal not in ('SUCCESS','ERROR'):return None
  if not isinstance(step,dict):continue
  if step.get('step_type')=='user_input':
   finished.update(active);active.clear()
  if step.get('step_type')!='tool':continue
  index=step.get('step_index');status=step.get('state')
  if step.get('conversation_id')!=sid or type(index) is not int or not 0<=index<2**63:return None
  command=_direct_command_line(step) if step.get('tool_name')=='run_command' else None
  if command:commands.setdefault(command,set()).add(index)
  if status in ('ACTIVE','RUNNING','IN_PROGRESS'):
   if index in finished:return None
   active[index]=command if index not in active or active[index]==command else None
  elif status in ('DONE','FAILED','ERROR','CANCELLED'):
   active.pop(index,None);finished.add(index)
   if status!='DONE':
    done.pop(index,None)
    continue
   info=step.get('tool_info');output=info.get('output') if isinstance(info,dict) else None
   if step.get('tool_name')=='run_command' and isinstance(output,str):
    header=re.match(rf'Created At: {utc}\r?\nCompleted At: {utc}\r?\n'
                    r'Command exited with code -?[0-9]{1,10}\.\r?\n\r?\n',output[:256])
    if header:
     created,completed=map(stamp,header.groups())
     if created is not None and completed is not None and started<=created<=completed<=now:
      if index in done and done[index]!=completed:return None
      done[index]=completed
  else:
   active[index]=None
 if not initialized:return None
 command=None
 if terminal is None and len(active)==1:
  index,line=next(iter(active.items()))
  if line and commands[line]=={index}:command=(index,line)
 return terminal,done,command


def _direct_database_steps(work,sid,steps):
 if not steps:return set()
 path=work/'.home/.gemini/antigravity-cli/conversations'/(sid+'.db')
 try:
  if path.resolve(strict=True)!=path:return set()
  info=path.lstat()
  if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1:return set()
  # Read checkpointed evidence without creating SQLite sidecar files.
  with closing(sqlite3.connect(path.as_uri()+'?mode=ro&immutable=1',uri=True,timeout=.2)) as db:
   db.execute('PRAGMA query_only=ON')
   db.execute('PRAGMA trusted_schema=OFF')
   confirmed=set();indices=list(steps)
   for offset in range(0,len(indices),512):
    batch=indices[offset:offset+512]
    marks=','.join('?' for _ in batch)
    confirmed.update(index for index, in db.execute(
        'SELECT idx FROM steps WHERE status=3 AND step_type!=23 '
        f'AND length(step_payload)>0 AND idx IN ({marks})',batch))
   after=path.lstat()
   if (info.st_dev,info.st_ino,info.st_mtime_ns,info.st_size)==(
       after.st_dev,after.st_ino,after.st_mtime_ns,after.st_size):return confirmed
   return set()
 except (OSError,sqlite3.Error,ValueError):return set()


def _direct_slot(receipt,slot,work,worker,now):
 sid,model=receipt.get('sid'),receipt.get('model')
 started=stamp(receipt.get('time_utc'))
 version=receipt.get('version',1)
 return (type(version) is int and version==1 and receipt.get('worker',worker)==worker
         and receipt.get('cwd')==str(work) and receipt.get('slot')==str(slot)
         and isinstance(sid,str) and DIRECT_SID.fullmatch(sid) and label(model)
         and number(started) is not None and 0<started<=now)


def _direct_process_matches(pid,token,work,command=None):
 if not _direct_process_identity(pid,token):return False
 proc=Path('/proc',str(pid))
 return (proc.stat().st_uid==work.stat().st_uid and (proc/'cwd').resolve(strict=True)==work
         and (command is None or [os.fsdecode(arg) for arg in process_args(proc)]==command)
         and bool(_direct_process_identity(pid,token)))


def _direct_command_observation(receipt,command,work,started,now):
 """Match a bounded command to a live shell in the direct owner's process tree."""
 metadata=receipt.get('active_command')
 if command is None or not isinstance(metadata,dict):return None
 index,line=command
 pid,token=metadata.get('process_pid'),metadata.get('process_start_token')
 timeout=metadata.get('timeout_seconds')
 if (metadata.get('sid')!=receipt['sid'] or type(metadata.get('step')) is not int
     or metadata['step']!=index or type(timeout) is not int or not 0<timeout<=6*3600):return None
 try:
  info=_direct_process_identity(pid,token)
  proc=Path('/proc',str(pid))
  if not info or pid==receipt['pid'] or not _direct_process_matches(pid,token,work):return None
  if (proc/'exe').readlink().name not in ('bash','dash','sh') or process_args(proc)[1:]!=[b'-c',os.fsencode(line)]:
   return None
  original=info
  parent=info['parent']
  for _ in range(64):
   if parent==receipt['pid']:break
   info=process_info(parent)
   if not info:return None
   parent=info['parent']
  else:return None
  # Derive the deadline from the kernel start tick so polling cannot renew it.
  command_start=time.time()-time.clock_gettime(time.CLOCK_BOOTTIME)+int(token)/os.sysconf('SC_CLK_TCK')
  if not started<=command_start<=now<command_start+timeout:return None
  if (_direct_process_identity(pid,token)!=original
      or not _direct_process_identity(receipt['pid'],receipt['pid_token'])):
   return None
  identity=hashlib.sha256(f'{receipt["sid"]}/{index}'.encode()).hexdigest()[:24]
  return {'identity':identity,'started_at':command_start,'expires_at':command_start+timeout}
 except (OSError,ValueError,TypeError,OverflowError):return None


def direct_operator_observation(work,runtime,worker,now):
 """Project one live owner from metadata beneath the configured worker."""
 try:
  if worker.get('kind')!='gemini':return {}
  work=work.resolve(strict=True)
  if work.stat().st_uid!=os.geteuid():return None
  if runtime.resolve(strict=True)!=work/'.runtime' or runtime.is_symlink():return None
  runtime=work/'.runtime';candidate=None;settled=[]
  entries=list(islice(runtime.iterdir(),4097))
  if len(entries)>4096:return None
  slots=[slot for slot in entries if slot.name.startswith('operator_api') and slot.suffix!='.json']
  if len(slots)>128:return None
  for slot in slots:
   if not stat.S_ISDIR(slot.lstat().st_mode):return None
   path=slot/'operator.json'
   receipt=_direct_json(path)
   if not _direct_slot(receipt,slot,work,worker['name'],now):return None
   pid,token=receipt.get('pid'),receipt.get('pid_token')
   identity=_direct_process_identity(pid,token)
   if identity is False:
    settled.append((stamp(receipt['time_utc']),slot,receipt))
    continue
   if identity is None or candidate is not None:return None
   candidate=(slot,receipt)
  if candidate is None:
   settled.sort(key=lambda entry:entry[0],reverse=True)
   if not settled or len(settled)>1 and settled[0][0]==settled[1][0]:return {}
   return direct_supervisor_observation(work,runtime,worker,now,*settled[0])
  slot,receipt=candidate
  argv=receipt.get('command')
  started=stamp(receipt['time_utc'])
  if any(at>=started for at,_,_ in settled):return None
  if (not isinstance(argv,list) or not argv or not argv[0]
      or any(not isinstance(arg,str) or '\0' in arg for arg in argv)
      or not _direct_process_matches(receipt['pid'],receipt['pid_token'],work,argv)):return None
  provider=_direct_provider(slot,receipt,worker)
  sid,model=receipt['sid'],receipt['model']
  for flag,value in (('--conversation',sid),('--model',model)):
   if (argv.count(flag)!=1 or argv[argv.index(flag)+1:argv.index(flag)+2]!=[value]
       or any(arg.startswith(flag+'=') for arg in argv)):
    return None
  native=_direct_transcript(slot,work,sid,model,started,now)
  if native is None or provider is None:return None
  terminal,done,command=native
  confirmed=_direct_database_steps(work,sid,done)
  active=_direct_command_observation(receipt,command,work,started,now)
  if not _direct_process_matches(receipt['pid'],receipt['pid_token'],work,argv):return None
  return {'owner':hashlib.sha256(sid.encode()).hexdigest()[:24],'model':model,'provider':provider,
          'status':'stopped' if terminal else 'running','process_alive':terminal is None,
          'terminal_status':terminal,'last_tool':max((done[i] for i in confirmed),default=None),
          'active_command':active}
 except (OSError,ValueError,RuntimeError,TypeError):return None


def direct_supervisor_observation(work,runtime,worker,now,started,slot,operator):
 """Verify a fresh live supervisor bound to its completed native launch."""
 try:
  receipt=_direct_json(runtime/'operator_api_supervisor.json')
  updated=stamp(receipt.get('updated_at'))
  version=receipt.get('version')
  if (type(version) is not int or version!=1 or receipt.get('workspace')!=str(work)
      or receipt.get('status') not in ('waiting','retrying') or number(updated) is None
      or not started<=updated<=now or now-updated>300 or receipt.get('slot')!=str(slot)):return {}
  pid,token=receipt.get('pid'),receipt.get('pid_token')
  if not _direct_process_matches(pid,token,work):return {}
  if _direct_process_identity(operator.get('pid'),operator.get('pid_token')) is not False:return {}
  sid,model=operator['sid'],operator['model'];provider=_direct_provider(slot,operator,worker)
  if provider is None or (receipt.get('sid'),receipt.get('model'),receipt.get('route'))!=(sid,model,provider):return {}
  native=_direct_transcript(slot,work,sid,model,started,updated)
  if native is None or native[0]!='SUCCESS' or not _direct_process_matches(pid,token,work):return {}
  done=native[1];confirmed=_direct_database_steps(work,sid,done)
  return {'owner':hashlib.sha256(sid.encode()).hexdigest()[:24],'model':model,'provider':provider,
          'status':receipt['status'],'process_alive':False,'updated_at':updated,
          'last_tool':max((done[i] for i in confirmed),default=None)}
 except (OSError,ValueError,RuntimeError,TypeError):return {}


def native_terminal_refusal(runtime,state,kind,now):
 """Read only the current launch's terminal metadata, including stopped workers."""
 launch=state.get('launches');started=number(state.get('started'))
 if kind!='claude' or type(launch)!=int or launch<0 or not started:return False
 try:
  with (runtime/f'launch_{launch:06d}'/'transcript.jsonl').open('rb') as f:
   import os
   info=os.fstat(f.fileno())
   if not started<=info.st_mtime<=now:return False
   offset=max(0,info.st_size-2*1024*1024);f.seek(offset)
   if offset:f.readline()
   data=f.read(2*1024*1024)
 except OSError:return False
 refusal=False
 for line in data.splitlines(keepends=True):
  if not line.endswith(b'\n'):continue
  try:event=json.loads(line)
  except ValueError:continue
  if not isinstance(event,dict):continue
  if event.get('type')=='system' and event.get('subtype')=='init':refusal=False
  elif event.get('type')=='result':
   refusal=event.get('is_error') is True and event.get('stop_reason')=='refusal'
 return refusal


def native_provider_retry(runtime,state,kind,now):
 """Current Claude launch only; export status metadata, never native error text."""
 launch=state.get('launches');started=number(state.get('started'))
 if kind!='claude' or type(launch)!=int or launch<0 or not started or not alive(state.get('pid'),state.get('pid_token')):return None
 try:
  with (runtime/f'launch_{launch:06d}'/'transcript.jsonl').open('rb') as f:
   import os
   info=os.fstat(f.fileno())
   if not started<=info.st_mtime<=now or now-info.st_mtime>300:return None
   offset=max(0,info.st_size-2*1024*1024);f.seek(offset)
   if offset:f.readline()
   offset=f.tell();data=f.read(2*1024*1024)
 except OSError:return None
 retry=None
 for line in data.splitlines(keepends=True):
  offset+=len(line)
  if not line.endswith(b'\n'):continue  # A concurrently written record is not evidence.
  try:e=json.loads(line)
  except ValueError:continue
  if not isinstance(e,dict):continue
  kind_=e.get('type');subtype=e.get('subtype')
  if kind_=='system' and subtype=='init':retry=None
  elif kind_=='system' and subtype=='api_retry':
   status=e.get('error_status');when=stamp(e.get('timestamp'))
   when=info.st_mtime if when is None else when
   retry={'id':hashlib.sha256(f'{launch}:{started}:{offset}'.encode()).hexdigest()[:20],
          'at':when,'http_status':status if type(status)==int and 400<=status<=599 else None}
  elif kind_=='assistant' and not e.get('error') and not e.get('is_error'):
   message=e.get('message',{});content=message.get('content') if isinstance(message,dict) else None
   if isinstance(content,list) and any(isinstance(p,dict) and (p.get('type')=='tool_use' or p.get('type')=='text' and p.get('text') or p.get('type')=='thinking' and p.get('thinking')) for p in content):retry=None
  elif kind_=='stream_event':
   event=e.get('event',{});delta=event.get('delta',{}) if isinstance(event,dict) else {}
   if isinstance(delta,dict) and event.get('type')=='content_block_delta' and (delta.get('type')=='text_delta' and delta.get('text') or delta.get('type')=='thinking_delta' and delta.get('thinking')):retry=None
  elif kind_=='result' and subtype=='success' and not e.get('is_error'):retry=None
 if retry and started<=retry['at']<=now and now-retry['at']<=300 and alive(state.get('pid'),state.get('pid_token')):return retry
 return None


def pending_command(runtime,state,kind):
 """Only an unfinished native tool can make a GPU job foreground evidence."""
 if kind=='gemini':return gemini_tool_observation(runtime,state).get('pending_command')
 launch=state.get('launches')
 if type(launch)!=int or launch<0:return None
 try:
  with (runtime/f'launch_{launch:06d}'/'transcript.jsonl').open('rb') as f:
   size=f.seek(0,2);f.seek(max(0,size-2*1024*1024))
   if size>2*1024*1024:f.readline()  # A partial record is not evidence.
   lines=f.read(2*1024*1024).splitlines()
 except OSError:return None
 pending=set()
 for line in lines:
  try:e=json.loads(line)
  except ValueError:continue
  if not isinstance(e,dict):continue
  if kind=='codex':
   item=e.get('item',{})
   if isinstance(item,dict) and isinstance(item.get('id'),str):
    if e.get('type')=='item.completed':pending.discard(item['id'])
    elif e.get('type')=='item.started' and item.get('type')=='command_execution':pending.add(item['id'])
   if e.get('type') in ('turn.completed','turn.failed'):pending.clear()
  elif kind=='claude':
   message=e.get('message',{});content=message.get('content',[]) if isinstance(message,dict) else []
   if isinstance(content,list):
    for part in content:
     if not isinstance(part,dict):continue
     if part.get('type')=='tool_use' and part.get('name') in ('Bash','bash') and isinstance(part.get('id'),str):pending.add(part['id'])
     elif part.get('type')=='tool_result':pending.discard(part.get('tool_use_id'))
   if e.get('type')=='result':pending.clear()
 return hashlib.sha256(json.dumps(sorted(pending)).encode()).hexdigest() if pending else None


STEP_LINE=re.compile(rb'^\s*step\s*[=: ]\s*(\d{1,12})(?:\s*/\s*\d{1,12})?(?=\s|$)',re.I)
NAMED_STEP_LINE=re.compile(rb'^\s*([A-Za-z0-9][A-Za-z0-9_.-]{0,199})\s+step\s+(\d{1,12})\s+loss\s+[-+0-9.eE]+\s+[-+0-9.eE]+\s*ms\s*$',re.I)
PROGRESS_SUFFIXES={'.log','.out','.txt'}
PROGRESS_READ_BYTES=65536


def metrics_step(line):
 def unique_fields(pairs):
  fields=dict(pairs)
  if len(fields)!=len(pairs):raise ValueError('Duplicate JSON field')
  return fields
 def invalid_constant(_):
  raise ValueError('Invalid JSON constant')
 try:record=json.loads(line,object_pairs_hook=unique_fields,parse_constant=invalid_constant)
 except (ValueError,RecursionError):return None
 if not isinstance(record,dict):return None
 step,tokens,loss,seconds=(record.get(k) for k in ('step','tokens','loss','seconds'))
 if (type(step)==int and 0<=step<10**12 and type(tokens)==int and 0<tokens<10**18
     and type(loss) in (int,float) and -1e100<loss<1e100
     and type(seconds) in (int,float) and 0<=seconds<1e100):
  return step


def training_progress(data,offset=0,*,structured=False):
 """Return the last complete counter and any visible run boundary."""
 previous=None;boundary=None;position=None;invalid_record=False
 for line in data.splitlines(keepends=True):
  start=offset;offset+=len(line)
  if not line.endswith(b'\n'):continue
  if structured:
   step=metrics_step(line)
   if step is None:
    if line.strip():invalid_record=True
    continue
   series=b'jsonl'
  elif match:=STEP_LINE.match(line):
   series,step=b'step',int(match[1])
  elif match:=NAMED_STEP_LINE.fullmatch(line):
   series,step=match[1],int(match[2])
  else:continue
  if invalid_record or previous and (series!=previous[0] or step<previous[1]):boundary=start
  invalid_record=False
  previous=series,step;position=start
 if previous is None or invalid_record:return None
 return {'step':previous[1],'position':position,'reset_at':boundary,
         'series':hashlib.sha256(previous[0]).hexdigest()[:24]}


def training_step(data):
 matches=list(re.finditer(rb'(?mi)^\s*step\s*[=: ]\s*(\d{1,12})(?:\s*/\s*\d{1,12})?(?=\s|$)',data))
 return int(matches[-1][1]) if matches else None


def process_args(proc):
 with (proc/'cmdline').open('rb') as stream:
  command=stream.read(32769)
 return command[:-1].split(b'\0') if len(command)<=32768 and command.endswith(b'\0') else []


def trainer_metrics_path(proc,work):
 """Phase 2 writes one fixed filename beneath its explicit --out directory."""
 import os
 args=process_args(proc)
 if not args or not re.fullmatch(rb'python(?:3(?:\.\d+)?)?',args[0].rsplit(b'/',1)[-1]):return None
 index=1
 while index<len(args) and args[index] in (b'-u',b'-B',b'-I',b'-s',b'-S',b'-E',b'-O',b'-OO'):
  index+=1
 if index>=len(args) or args[index].rsplit(b'/',1)[-1]!=b'train_phase2.py':return None
 cwd=(proc/'cwd').readlink()
 script=(cwd/os.fsdecode(args[index])).resolve(strict=True)
 if script.parts[-2:]!=('phase2','train_phase2.py') or not script.is_relative_to(work):return None
 options=args[index+1:]
 output=None
 for index,arg in enumerate(options):
  if arg==b'--':break
  name,equals,value=arg.partition(b'=')
  if name!=b'--out':continue
  if not equals:value=options[index+1] if index+1<len(options) else b''
  if output is not None or not value or value.startswith(b'-'):return None
  output=cwd/os.fsdecode(value)
 return output/'metrics.jsonl' if output is not None else None


def read_job_output(work,relative,uid,expected,*,structured=False):
 """Open only ordinary workspace files, without following replacement symlinks."""
 import os,stat
 from contextlib import ExitStack
 flags=os.O_DIRECTORY|os.O_NOFOLLOW|os.O_RDONLY
 with ExitStack() as stack:
  parent=os.open(work,flags);stack.callback(os.close,parent)
  for part in relative.parts[:-1]:
   parent=os.open(part,flags,dir_fd=parent);stack.callback(os.close,parent)
  handle=os.open(relative.name,os.O_PATH|os.O_NOFOLLOW,dir_fd=parent);stack.callback(os.close,handle)
  info=os.fstat(handle);inode=(info.st_dev,info.st_ino)
  if (not stat.S_ISREG(info.st_mode) or info.st_uid!=uid or info.st_nlink!=1
      or expected is not None and expected!=inode):return None
  with open(f'/proc/self/fd/{handle}','rb') as stream:
   offset=max(0,info.st_size-PROGRESS_READ_BYTES)
   stream.seek(offset);data=stream.read(PROGRESS_READ_BYTES)
   if offset:
    skip=data.find(b'\n')+1
    if not skip:return None
    offset+=skip;data=data[skip:]
   sample=training_progress(data,offset,structured=structured)
   # Detect in-place rewrites during the read. An append is safe because the
   # parser ignores any incomplete final record.
   after=os.fstat(stream.fileno())
   if sample and (after.st_size>info.st_size or after.st_mtime_ns==info.st_mtime_ns and after.st_size==info.st_size):
    return inode,info.st_mtime,dict(sample,window_start=offset)


def legacy_gpu_progress(work,state,kind):
 import os,stat
 from itertools import islice
 runtime=work/'.runtime';tool=pending_command(runtime,state,kind)
 root=state.get('pid');token=state.get('pid_token')
 if not tool or not alive(root,token):return []
 jobs=[]
 for path in islice((runtime/'gpu-jobs').glob('*.json'),128):
  job=read(path)
  if (job.get('gpus') and alive(job.get('helper_pid'),job.get('helper_token'))
      and alive(job.get('pid'),job.get('token'))):jobs.append(job)
 if not jobs:return []
 table={int(p.name):info for p in Path('/proc').iterdir() if p.name.isdigit() and (info:=process_info(p.name))}
 result=[];seen=set();work=work.resolve()
 for job in jobs:
  driver=job['pid'];helper=job['helper_pid']
  if (not beneath(table,helper,root) or not beneath(table,driver,helper)
      or table.get(driver,{}).get('token')!=str(job['token'])
      or table.get(helper,{}).get('token')!=str(job['helper_token'])):continue
  for pid in islice((pid for pid in table if beneath(table,pid,driver)),128):
   for fd in islice(Path('/proc',str(pid),'fd').glob('*'),256):
    try:
     target=fd.resolve(strict=True);relative=target.relative_to(work)
     if target.suffix not in PROGRESS_SUFFIXES or any(p.startswith('.') for p in relative.parts):continue
     flags=re.search(r'^flags:\s*([0-7]+)$',(fd.parent.parent/'fdinfo'/fd.name).read_text(),re.M)
     if not flags or int(flags[1],8)&os.O_ACCMODE not in (os.O_WRONLY,os.O_RDWR):continue
     expected=target.stat()
     handle=os.open(fd,os.O_RDONLY|os.O_NONBLOCK)
     with os.fdopen(handle,'rb') as stream:
      info=os.fstat(stream.fileno());inode=info.st_dev,info.st_ino
      if not stat.S_ISREG(info.st_mode) or inode!=(expected.st_dev,expected.st_ino) or inode in seen:continue
      seen.add(inode)
      stream.seek(max(0,info.st_size-PROGRESS_READ_BYTES))
      if info.st_size>PROGRESS_READ_BYTES:stream.readline()
      step=training_step(stream.read(PROGRESS_READ_BYTES))
     if step is None or not alive(pid,table[pid]['token']) or not alive(driver,job['token']) or not alive(root,token):continue
     identity=[root,str(token),state['launches'],tool,driver,str(job['token']),*inode]
     result.append({'id':hashlib.sha256(json.dumps(identity).encode()).hexdigest(),'step':step})
    except (OSError,ValueError):continue
 return result[:64]


def beneath(table,pid,parent):
 seen=set()
 while pid in table and pid not in seen:
  if pid==parent:return True
  seen.add(pid);pid=table[pid]['parent']
 return False


def select_job_writer(sources,driver,table):
 """Select one writer or a verified group sharing the driver's log."""
 candidates=sources['declared'] or sources['fds']
 # Prefer the deepest descriptor holder when a wrapper also retains the FD.
 writers=list(candidates) if sources['declared'] else [
  p for p in candidates if not any(p!=q and beneath(table,q,p) for q in candidates)]
 if len(writers)==1:
  pid=writers[0];sample=candidates[pid]
  if sample is not None and alive(pid,table[pid]['token']):
   return sample,[pid,table[pid]['token']]
  return None
 # Multiple deepest holders can be inherited descriptors of one driver.
 # Require its own descriptor and agreement across every verified holder.
 if len(writers)<2 or sources['declared'] or driver not in candidates:return None
 sample=candidates[driver]
 if sample is None or any(value!=sample for value in candidates.values()):return None
 if any(not beneath(table,pid,driver) or not alive(pid,table[pid]['token']) for pid in candidates):return None
 members=[[pid,table[pid]['token']] for pid in sorted(candidates)]
 return sample,[members]


def gpu_helper_process(proc,work,args):
 import os
 if len(args)<5:return False
 python,script,action,run,worker=map(os.fsdecode,args[:5])
 install=work.parents[2]
 # Verify the fixed arguments produced by prepare_workspaces.
 return (action=='_gpu' and worker==work.name and Path(run).resolve(strict=True)==work.parent
         and Path(script).resolve(strict=True)==install/'main.py'
         and Path(python).resolve(strict=True)==(proc/'exe').readlink()==(install/'.venv/bin/python').resolve(strict=True))


def direct_gpu_command(proc,work,args,command):
 """Bash can replace itself with a simple invocation of the generated helper."""
 import os,shlex
 if any(c in command for c in '${}`<>;|&*?[]()~!#\n\r'):return False
 words=shlex.split(command)
 if words[:1]==['exec']:words=words[1:]
 if not words or '/' not in words[0] or Path(words[0]).name!='gpu-run':return False
 cwd=(proc/'cwd').readlink()
 return ((cwd/words[0]).resolve(strict=True)==work/'gpu-run' and gpu_helper_process(proc,work,args)
         and args[5:]==[os.fsencode(word) for word in words[1:]])


LITERAL_PATH=r'(?:[A-Za-z0-9_][A-Za-z0-9_.-]*/)*[A-Za-z0-9_][A-Za-z0-9_.-]*'
EXEC_BASH_APPEND=re.compile(rf'exec bash ({LITERAL_PATH}\.sh) >> ({LITERAL_PATH}\.log) 2>&1')


def descriptor_flags(proc,fd):
 flags=re.search(r'^flags:\s*([0-7]+)$',(proc/'fdinfo'/fd.name).read_text(),re.M)
 return int(flags[1],8) if flags else 0


def bash_append_output(proc,work,args,paths):
 """Bind an exec-replaced Bash and both its output descriptors to a literal log."""
 import os,stat
 script_name,log_name=paths
 if args!=[b'bash',script_name.encode('ascii')] or (proc/'exe').readlink()!=Path('/usr/bin/bash'):return None
 cwd=(proc/'cwd').readlink()
 if not cwd.is_relative_to(work):return None
 script,log=cwd/script_name,cwd/log_name
 for path in (script,log):
  if path.resolve(strict=True)!=path:return None
  info=path.lstat()
  if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1:return None
 inode=info.st_dev,info.st_ino
 for number in ('1','2'):
  fd=proc/'fd'/number
  if fd.readlink()!=log or descriptor_flags(proc,fd)&(os.O_ACCMODE|os.O_APPEND)!=(os.O_WRONLY|os.O_APPEND):return None
  opened=fd.stat()
  if (opened.st_dev,opened.st_ino)!=inode:return None
 return inode


def gemini_command_process(work,root,table,owned,line,helpers):
 """Find the native command's immediate process and any bound log inode."""
 try:command=line.encode()
 except UnicodeError:return None
 if not command or len(command)>32768:return None
 native={root}
 wrapper=read(work/'.runtime'/'live_input.json')
 pid=wrapper.get('pid')
 if (wrapper.get('backend')=='gemini' and type(pid)==int and table.get(pid,{}).get('token')==str(wrapper.get('token'))
     and table[pid]['parent']==root and owned(pid)):
  native={pid}
 append=EXEC_BASH_APPEND.fullmatch(line)
 matches=[]
 for pid,info in table.items():
  if info['parent'] not in native or not owned(pid):continue
  proc=Path('/proc',str(pid))
  try:
   args=process_args(proc)
   if args[1:]==[b'-c',command] and (proc/'exe').readlink().name=='bash':
    if append:return None  # The exec and descriptor checks have yet to succeed.
    matches.append((pid,False,None))
   elif append and (inode:=bash_append_output(proc,work,args,append.groups())) is not None:
    matches.append((pid,False,inode))
   elif pid in helpers and direct_gpu_command(proc,work,args,line.strip()):
    matches.append((pid,True,None))
  except (OSError,ValueError,RuntimeError):continue
 return matches[0] if len(matches)==1 else None


def gpu_progress_as_worker(work,state,kind):
 if kind!='gemini':return legacy_gpu_progress(work,state,kind)
 import os
 from itertools import islice
 runtime=work/'.runtime';tool=gemini_tool_observation(runtime,state,include_command=True)
 root=state.get('pid');token=state.get('pid_token')
 if not tool.get('command_line') or not alive(root,token):return []
 work=work.resolve(strict=True);uid=work.stat().st_uid
 if uid!=os.geteuid():return []
 jobs=[]
 for index,path in enumerate(islice((runtime/'gpu-jobs').glob('*.json'),129)):
  if index==128:return []
  job=read(path)
  if (job.get('gpus') and type(job.get('helper_pid'))==int and type(job.get('pid'))==int
      and alive(job['helper_pid'],job.get('helper_token')) and alive(job['pid'],job.get('token'))):jobs.append(job)
 if not jobs:return []
 table={int(p.name):info for p in Path('/proc').iterdir() if p.name.isdigit() and (info:=process_info(p.name))}
 def owned(pid):
  try:return Path('/proc',str(pid)).stat().st_uid==uid
  except OSError:return False
 def relative_output(path,structured):
  relative=path.relative_to(work)
  if (structured or path.suffix in PROGRESS_SUFFIXES) and not any(p.startswith('.') for p in relative.parts):
   return relative
 if table.get(root,{}).get('token')!=str(token) or not owned(root):return []
 line=tool['command_line']
 # The native display elides long commands at 512 characters. A verified
 # receipt can still describe an owned job, independently of this command.
 owned_only=len(line)==513 and line.endswith('…')
 command,direct,log_inode=None,False,None
 if not owned_only:
  execution=gemini_command_process(work,root,table,owned,line,{job['helper_pid'] for job in jobs})
  if not execution:return []
  command,direct,log_inode=execution
 boot_time=time.time()-time.clock_gettime(time.CLOCK_BOOTTIME)
 ticks=os.sysconf('SC_CLK_TCK')
 outputs={}
 tails={}
 for job in jobs:
  driver=job['pid'];helper=job['helper_pid']
  if (table.get(driver,{}).get('token')!=str(job['token']) or table[driver]['parent']!=helper
      or table.get(helper,{}).get('token')!=str(job['helper_token'])
      or not owned(helper) or not owned(driver)):continue
  if owned_only:
   if helper==root or not beneath(table,helper,root):continue
   proc=Path('/proc',str(helper))
   try:
    if not gpu_helper_process(proc,work,process_args(proc)):continue
   except (OSError,ValueError,RuntimeError):continue
  descendants=list(islice((pid for pid in table if beneath(table,pid,driver) and owned(pid)),129))
  if len(descendants)>128:return []
  for pid in descendants:
   proc=Path('/proc',str(pid))
   candidates=[]
   fds=() if owned_only else islice((proc/'fd').glob('*'),257 if log_inode is not None else 256)
   for index,fd in enumerate(fds):
    if index==256:return []  # A competing writer may be outside the descriptor budget.
    try:
     relative=relative_output(fd.readlink(),False)
     if relative is None:continue
     if descriptor_flags(proc,fd)&os.O_ACCMODE not in (os.O_WRONLY,os.O_RDWR):continue
     info=fd.stat()
     inode=info.st_dev,info.st_ino
     if log_inode is None or inode==log_inode:candidates.append((relative,fd,inode))
    except (OSError,ValueError):continue
   try:
    path=trainer_metrics_path(proc,work) if log_inode is None else None
    if path is not None and (relative:=relative_output(path,True)) is not None:
     candidates.append((relative,None,None))
   except (OSError,ValueError,RuntimeError):pass
   for relative,fd,expected in candidates:
    try:
     cache_key=relative,expected
     if cache_key not in tails:
      if len(tails)>=128:return []
      try:tails[cache_key]=read_job_output(work,relative,uid,expected,structured=fd is None)
      except OSError:tails[cache_key]=None
     if not tails[cache_key]:continue
     inode,mtime,sample=tails[cache_key]
     info=(fd if fd else work/relative).stat()
     if inode!=(info.st_dev,info.st_ino) or not alive(pid,table[pid]['token']):continue
     if not alive(driver,job['token']) or not alive(helper,job['helper_token']) or not alive(root,token):continue
     sources=outputs.setdefault(inode,{}).setdefault((helper,driver),{'declared':{},'fds':{}})
     # The kernel quantizes start times to ticks. For closed-file attribution
     # use the end of that tick so a pre-existing write cannot count.
     started=boot_time+(int(table[pid]['token'])+(fd is None))/ticks
     sources['fds' if fd else 'declared'][pid]=sample if mtime>=started else None
    except (OSError,ValueError):continue
 result=[]
 for inode,jobs_by_inode in outputs.items():
  if len(jobs_by_inode)!=1:continue
  (helper,driver),sources=next(iter(jobs_by_inode.items()))
  if not owned_only and (not beneath(table,helper,command) or helper==command and not direct):continue
  selected=select_job_writer(sources,driver,table)
  if selected is None:continue
  observation,writer_identity=selected
  if not alive(driver,table[driver]['token']) or not alive(helper,table[helper]['token']) or not alive(root,token):continue
  if owned_only:
   result.append({'owned_job_step':observation['step'],'command':tool['pending_command']})
   continue
  if not alive(command,table[command]['token']):continue
  identity=[root,str(token),state['launches'],tool['pending_command'],command,table[command]['token'],helper,table[helper]['token'],
            driver,table[driver]['token'],*writer_identity,*inode]
  sample=dict(observation,id=hashlib.sha256(json.dumps(identity).encode()).hexdigest(),
              command=tool['pending_command'])
  result.append(sample)
 if owned_only and len(result)!=1:return []
 if result and log_inode is not None:
  proc=Path('/proc',str(command))
  try:
   if (bash_append_output(proc,work,process_args(proc),EXEC_BASH_APPEND.fullmatch(line).groups())!=log_inode
       or not alive(command,table[command]['token'])):return []
  except (OSError,ValueError,RuntimeError):return []
 return result if len(result)<=64 else []


def gpu_progress(work,state,kind):
 """Read /proc as the workspace account, without changing worker permissions."""
 import os,select,signal
 try:owner=work.stat()
 except OSError:return []
 if os.geteuid()!=0 or owner.st_uid==0:return gpu_progress_as_worker(work,state,kind)
 # Hosts can deny root access to a worker's descriptor links. This disposable
 # collector child drops privilege; no worker process receives a signal.
 read_fd,write_fd=os.pipe();child=os.fork()
 if child==0:
  os.close(read_fd)
  try:
   os.setgroups([]);os.setgid(owner.st_gid);os.setuid(owner.st_uid)
   data=json.dumps(gpu_progress_as_worker(work,state,kind),separators=(',',':')).encode()
   with os.fdopen(os.dup(write_fd),'wb') as stream:stream.write(data[:32768])
  except Exception:pass
  finally:os.close(write_fd);os._exit(0)
 os.close(write_fd)
 try:
  if not select.select([read_fd],[],[],5)[0]:
   os.kill(child,signal.SIGKILL);return []
  data=b''
  while chunk:=os.read(read_fd,32768):
   data+=chunk
   if len(data)>32768:return []
  result=json.loads(data)
  return result if isinstance(result,list) else []
 except (OSError,ValueError):return []
 finally:
  os.close(read_fd);os.waitpid(child,0)



def gemini_tool_observation(runtime, state, *, include_command=False):
 """Return only opaque identities for a pending command or a series of identical reads."""
 launch = state.get('launches')
 if type(launch) != int or launch < 0:
  return {}
 path = runtime / f'launch_{launch:06d}' / 'transcript.jsonl'
 try:
  with path.open('rb') as stream:
   end = stream.seek(0, 2)
   offset = max(0, end - 512 * 1024)
   stream.seek(offset)
   if offset:
    stream.readline(512 * 1024)
   lines = stream.read(512 * 1024).splitlines(keepends=True)
 except OSError:
  return {}
 pending = {}
 commands = {}
 previous = None
 indices = set()
 conversation = state.get('token')
 if not conversation:
  return {}
 for line in lines:
  if not line.endswith(b'\n'):
   continue
  try:
   event = json.loads(line)
  except (ValueError, UnicodeError):
   continue
  if not isinstance(event, dict):
   continue
  step = event.get('step_update')
  if event.get('event') == 'result' or isinstance(step,dict) and step.get('step_type') == 'user_input':
   pending.clear()
   previous = None
   indices.clear()
   continue
  if not isinstance(step,dict) or step.get('step_type') != 'tool' or step.get('conversation_id') != conversation:
   continue
  index = step.get('step_index')
  if type(index) != int:
   continue
  name = step.get('tool_name')
  status = step.get('state')
  info = step.get('tool_info')
  args = info.get('parameters') if isinstance(info,dict) else None
  if isinstance(args,str):
   try:
    args = json.loads(args)
   except ValueError:
    args = None
  if name == 'run_command':
   command = args.get('CommandLine') if isinstance(args,dict) else None
   if isinstance(command,str) and 0<len(command)<=32768:
    commands.setdefault(command,set()).add(index)
   else:
    command = None
   if status in ('ACTIVE','RUNNING','IN_PROGRESS'):
    if index not in pending:
     pending[index] = command
    elif command is not None and pending[index]!=command:
     pending[index] = None
  if status not in ('DONE','FAILED','ERROR','CANCELLED'):
   continue
  pending.pop(index, None)
  if name not in ('read_file','view_file') or not isinstance(args,dict) or not args:
   previous = None
   indices.clear()
   continue
  # Include offsets and limits: sequential ranges of one file are ordinary work.
  signature = json.dumps([name,args],sort_keys=True)
  if signature != previous:
   previous = signature
   indices.clear()
  indices.add(index)
 def identity(index):
  return hashlib.sha256(f'{conversation}/{launch}/{index}'.encode()).hexdigest()[:24]
 result = {}
 if len(indices) >= 5:
  result['identical_reads'] = identity(previous)
 if len(pending)==1:
  index,command=next(iter(pending.items()))
  result['pending_command'] = identity(index)
  # A still-live asynchronous shell from an earlier identical call is not
  # distinguishable from a new one using the command line alone.
  if include_command and command and commands[command]=={index}:
   result['command_line'] = command
 elif pending:
  result['ambiguous_command'] = True
 return result


def rotation_observation(rotation):
 """Validate the versioned controller evidence before exporting it."""
 enabled = rotation.get('enabled')
 if rotation.get('version') != 1 or not isinstance(enabled,list):
  return {}
 enabled = [k for k in enabled[:32] if isinstance(k,str) and re.fullmatch('[0-9a-f]{64}',k)]
 models = {}
 def add(model,key,item):
  if not label(model) or key not in enabled or not isinstance(item,dict):
   return
  at = number(item.get('at'))
  if not at or item.get('status') not in ('errors','working','interrupted'):
   return
  records = models.setdefault(model,{})
  if records.get(key,{}).get('at',0) >= at:
   return
  code = item.get('http_status')
  records[key] = dict(at=at, status=item['status'], attempted_at=number(item.get('attempted_at')),
                      http_status=code if type(code)==int and 400<=code<=599 else None)
 for model,items in rotation.get('model_observations',{}).items():
  if isinstance(items,dict):
   for key,item in items.items():
    add(model,key,item)
 for key,item in rotation.get('observations',{}).items():
  if isinstance(item,dict):
   add(item.get('model'),key,item)
 result = dict(gemini_enabled=enabled,gemini_model_observations=models,
               gemini_exhausted=rotation.get('exhausted') is True,
               gemini_exhausted_since=number(rotation.get('exhausted_since')))
 if rotation.get('key') in enabled:
  result.update(provider_key_id=rotation['key'],provider_key_source='Gemini launch record',
                route=enabled.index(rotation['key'])+1,gemini_attempt_started=number(rotation.get('started')))
 return result


def collect(roots,host,profile_env_paths=None):
 now=time.time();rows=[];failures=[];inventory=[];coverage=[];host_enabled=set()
 for entry in roots:
  if isinstance(entry,dict):
   root=Path(entry['root'])
   data_root=Path(entry['agent_data']).expanduser()
   if not data_root.is_absolute():
    raise ValueError('agent_data must be an absolute path')
  else:
   root=Path(entry)
   data_root=root/'agent_data'
  installation=str(root)
  # Preserve history IDs for installations using the default data directory.
  default_data_root=data_root==root/'agent_data'
  identity=installation if default_data_root else json.dumps([installation,str(data_root)])
  root_id=hashlib.sha256(identity.encode()).hexdigest()[:20]
  inventory_status,named_keys=named_provider_inventory(data_root/'providers.env',root if default_data_root else data_root)
  legacy=inventory_status=='missing'
  legacy_keys={}
  profile_failures=[]
  if legacy:
   profile_env=profile_environment(root,profile_env_paths,profile_failures)
   policy=read(root/'gemini-routing.json')
   allowed=policy.get('enabled')
   if isinstance(allowed,list):host_enabled.update(k for k in allowed if isinstance(k,str) and re.fullmatch('[0-9a-f]{64}',k))
   key_labels=read(root/'.provider-labels.json').get('labels',{})
   if policy.get('include_installation_profile') and isinstance(allowed,list):
    installation_env=read_profile_environment((root/'.env',),failures=profile_failures)
    for i,route in enumerate(configured_pool(installation_env,'gemini')):
     key=key_metadata(route['api_key'],route['base_url'],'gemini',i,'installation routing profile')
     if not key or key['id'] not in allowed:continue
     key['enabled']=True
     canonical=canonical_key_name(key_labels.get(key['id'])) if isinstance(key_labels,dict) else None
     if canonical:key['label']=canonical
     legacy_keys[(key['id'],key['name'])]=key
  try:
   configs=sorted(run/'run.json' for run in data_root.iterdir())
   workers_complete=not profile_failures
  except OSError:
   configs=[]
   workers_complete=False
   failures.append('missing_root')
  for config_path in configs:
   try:
    config=read(config_path,strict=True)
   except (FileNotFoundError,NotADirectoryError):
    continue
   except (OSError,ValueError,RecursionError):
    workers_complete=False
    continue
   if not isinstance(config.get('workers'),list):
    workers_complete=False
    continue
   run=config_path.parent;ctl=read(run/'controller.json')
   controller_env=process_provider_environment(ctl.get('pid'),ctl.get('token')) if legacy else {}
   for worker in config['workers']:
    if not isinstance(worker,dict) or not label(worker.get('name')) or Path(worker['name']).name!=worker['name']:continue
    name=worker['name'];work=run/name;runtime=work/'.runtime';state=read(runtime/'state.json')
    effective={**worker,**state.get('worker_control',{}).get('settings',{})}
    selected_key=None
    if legacy:
     keys,selected_key=worker_key_inventory(run,worker,state,controller_env,profile_env)
     for key in keys:
      title=key_labels.get(key['id']) if isinstance(key_labels,dict) else None
      canonical=canonical_key_name(title)
      if canonical:key['label']=canonical
      if key['family']=='gemini' and isinstance(allowed,list):
       key['enabled']=key['id'] in allowed
      legacy_keys[(key['id'],key['name'])]=key
    held=[];job_live=False
    for path in (runtime/'gpu-jobs').glob('*.json'):
     job=read(path)
     if alive(job.get('helper_pid'),job.get('helper_token')) or alive(job.get('pid'),job.get('token')):
      job_live=True;held.extend(g for g in job.get('gpus',[]) if type(g)==int and 0<=g<100)
    messages=read(runtime/'operator_messages.json').get('messages',[])
    messages=[m for m in messages if isinstance(m,dict)] if isinstance(messages,list) else []
    pending=sum(m.get('status') in ('queued','sent') for m in messages)
    received=max([stamp(m.get('received_at')) or 0 for m in messages if m.get('priority')=='owner'] or [0]) or None
    paused=(runtime/'PAUSE').exists();stopped=(run/'STOP').exists()
    status=state.get('status','unknown');status=status if status in STATES else 'unknown'
    if paused:status='paused'
    elif stopped:status='stopped'
    ctl_live=alive(ctl.get('pid'),ctl.get('token'));native_live=alive(state.get('pid'),state.get('pid_token'))
    retry_at=number(state.get('next'))
    retry_overdue_minutes=None
    if status=='retrying' and not native_live and retry_at and now-retry_at>900:
     retry_overdue_minutes=int((now-retry_at)//60)
    if not ctl_live and not native_live and status not in ('paused','blocked'):status='stopped'
    kind=worker.get('kind')
    eligible=kind!='gemini' or native_live and not paused and not stopped
    progress_samples=gpu_progress(work,state,kind) if job_live and eligible else []
    tools=gemini_tool_observation(runtime,state) if kind=='gemini' and eligible else {}
    owned_job_step=None
    if kind=='gemini':
     progress_samples=[sample for sample in progress_samples if sample.get('command')==tools.get('pending_command')]
     owned_job_step=next((sample['owned_job_step'] for sample in progress_samples if 'owned_job_step' in sample),None)
     progress_samples=[sample for sample in progress_samples if 'id' in sample]
    handle=None
    for name_file in ('registration.json','.rstation.json','.rstation/credentials.json','.rstation/agent.json','rstation_credentials.json'):
     account=read(work/name_file);handle=label(account.get('handle') or account.get('agent_handle') or account.get('agent_name'))
     if handle:break
    row={'id':hashlib.sha256((host+identity+run.name+name).encode()).hexdigest()[:20],
         'host':host,'installation':installation,'root_id':root_id,'run':label(run.name),'worker':name,'problem':label(config.get('problem')),
         'role':'supervisor' if config.get('role')=='supervisor' else 'researcher','model':label(effective.get('model')),
         'family':worker.get('kind') if worker.get('kind') in ('codex','claude','gemini') else 'unknown',
         'route':(state['route_index']+1) if type(state.get('route_index'))==int else None,
         'state':status,'controller_alive':ctl_live,'process_alive':native_live,'foreground_job':bool(progress_samples),'owned_job':job_live,
         'blocked_reason':label(state.get('blocked_reason')),
         'retry_overdue_minutes':retry_overdue_minutes,
         'job_progress_samples':progress_samples,
         'native_provider_retry':native_provider_retry(runtime,state,worker.get('kind'),now),
         'last_response':number(state.get('last_response')),'last_tool':number(state.get('last_tool_completed')),
         'last_error_at':stamp(state.get('last_error_at')) or stamp(state.get('last_failure_at')),
         'last_success':number(state.get('last_success')),'started_at':number(state.get('started')),
         'context_tokens':number(config.get('gemini_context_tokens')) if worker.get('kind')=='gemini' else None,
         'gpu':sorted(set(held)),'disk_bytes':number(state.get('workspace_bytes')),
         'disk_allowance_gb':number(worker.get('storage_gb',config.get('storage_gb'))),
         'pending_messages':pending,'last_owner_received':received,
         'controller_revision':label(ctl.get('code_revision')),'upgrade_pending':(run/'controller-upgrade.json').exists(),
         'provider_revision':number(state.get('providers',{}).get('revision')),
         'handle':handle,'sampled_at':now,'error':error(state),
         'last_platform_receipt':None,'last_interaction':None,'provider_key_id':selected_key['id'] if selected_key else None,
         'provider_key_source':selected_key['source'] if selected_key else None,
         'provider_inventory_status':inventory_status}
    if native_terminal_refusal(runtime,state,worker.get('kind'),now):
     row['error']={'category':'model_refusal','http_status':None}
     row['native_provider_retry']=None
    # Operator-maintained reason metadata is explicitly required; PAUSE alone is not evidence of owner intent.
    reason=read(runtime/'operator-pause.json')
    row['intentional_stop']=bool(status in ('paused','stopped') and reason.get('owner_authorized') is True and reason.get('message_id'))
    direct={}
    if (kind=='gemini' and paused and not stopped and not native_live and not row['intentional_stop']
        and state.get('status')=='paused' and not state.get('blocked_reason')
        and not state.get('session_unavailable') and not state.get('worker_control_hold')
        and row['error']['category'] not in ('model_refusal','session_unavailable')
        and (not state.get('pid') or _direct_process_identity(state['pid'],state.get('pid_token')) is False)):
     direct=direct_operator_observation(work,runtime,worker,now)
    if direct:
     row.update(direct_supervision=direct,managed_history_last_response=row['last_response'],
                model=direct['model'],state=direct['status'],process_alive=direct['process_alive'],
                last_tool=direct['last_tool'],last_response=None,route=None,last_success=None,
                native_provider_retry=None,last_error_at=None,error={'category':None,'http_status':None})
    if worker.get('kind')=='gemini':
     if owned_job_step is not None:row['owned_job_step']=owned_job_step
     if not direct:row.update(rotation_observation(state.get('gemini_rotation',{})))
     if state.get('blocked_reason') in ('gemini_context_limit','gemini_compaction_failed'):
      row['gemini_compaction_block']=state['blocked_reason']
     row['gemini_tool_observation']=tools
    if direct:
     ident=named_provider_id(kind,direct['provider']) if not legacy else None
     row.update(provider_key_id=ident,provider_key_source='direct supervisor route' if ident else None)
    elif not legacy:
     row['provider_key_id'],row['provider_key_source']=named_provider_attribution(
         runtime,state,kind,native_live and status not in ('paused','stopped'))
    rows.append(row)
  inventory.extend(dict(key,root_id=root_id) for key in (legacy_keys.values() if legacy else named_keys))
  coverage.append({'root_id':root_id,'status':inventory_status,'workers_complete':workers_complete})
 # Historical roots can contribute key labels even when all of their runs are retired.
 # Apply the current host policy to those identities without treating a retired configuration as enabled.
 for key in inventory:
  if host_enabled and key['family']=='gemini' and 'enabled' not in key:
   key['enabled']=key['id'] in host_enabled
 return {'host':host,'sampled_at':now,'workers':rows,'errors':failures,'provider_keys':inventory,
         'provider_inventory':coverage}


def profile_env_paths_argument(value):
 try:return validate_profile_env_paths(json.loads(value))
 except (ValueError,RecursionError):
  raise argparse.ArgumentTypeError('expected a JSON array of nonempty paths') from None


if __name__=='__main__':
 p=argparse.ArgumentParser()
 p.add_argument('--host',required=True)
 p.add_argument('--profile-env-paths',type=profile_env_paths_argument)
 p.add_argument('--roots-json',type=json.loads)
 p.add_argument('root',nargs='*')
 a=p.parse_args()
 if bool(a.root)==(a.roots_json is not None):
  p.error('Supply positional roots or --roots-json')
 roots=a.root if a.roots_json is None else a.roots_json
 if not isinstance(roots,list) or not roots:
  p.error('Expected a nonempty list of roots')
 print(json.dumps(collect(roots,a.host,a.profile_env_paths),separators=(',',':')))
