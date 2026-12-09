"""Continuous research adapter around Station's shared CLI lifecycle."""
from dataclasses import replace
import json
import os
import re
from pathlib import Path
import signal
import time
from types import SimpleNamespace
from urllib.parse import urlsplit
import shutil
import tempfile
import sys
from antigravity import (AntigravityResume, prepare_profile, completed_turn,
                         provider_account_error, validate_context_budget,
                         RESTRICTION_HOLD, RESTRICTION_DETAIL, possible_restriction_response)

import route_success
import providers
import native_auth

from common import ROOT, SOURCE, read, save, initial_prompt, pid_token, alive, workspace_bytes, url
from proxy import Router
from provider_relay import ProviderRelay
from subagents import reasoning_effort, codex_delegation_config, assistant_instructions
from station import constants, runtime_api_config
from station.workers.cli import ClaudeCliWorkerBackend
from station.workers.job_manager import CliJobManager, CliJobSession, CliJobState, CliJobLaunchSpec, CliJobFailure

BACKOFF = [10,20,40,60,120,300,300,300,300,300,300,300,300,300]
SESSION_RECOVERY_IDLE_SECONDS = 1800
SESSION_RECOVERY_FAILURES = 6
SESSION_RECOVERY_COOLDOWN_SECONDS = 6 * 3600
RECOVERY_HOLDS = {"model_refusal", "session_identity_conflict", "claude_compaction_failed"}

def provider_unavailable(detail):
    """Only inspect native error fields, never ordinary research text."""
    from antigravity import GATEWAY_TIMEOUT
    if GATEWAY_TIMEOUT.search(str(detail)):
        # A gateway timeout means this turn outlasted the relay, not that the
        # provider was down. Count it toward bounded saved-session recovery.
        return False
    return bool(re.search(
        r'(?:\bHTTP(?:/\d(?:\.\d)?)?\s+|\bAPI Error\s*:\s*|'
        r'\b(?:error_status|status_code|status)\b[\s\"\':=]+)(?:429|5\d\d)\b'
        r'|\b(?:overloaded_error|rate_limit_error)\b', str(detail), re.IGNORECASE))


def claude_content(event):
    """Claude system notices can have a plain-string message, not chat blocks."""
    if event.get("type") not in {"assistant", "user"}:return []
    message=event.get("message")
    if not isinstance(message,dict):return []
    content=message.get("content")
    if isinstance(content,str):return [{"type":"text","text":content}]
    return [part for part in content if isinstance(part,dict)] if isinstance(content,list) else []

def routes(kind, env):
    # Pass only this role's dedicated settings to Station's route-list validator.
    role = {'codex': 'CODEX', 'claude': 'CLAUDE', 'gemini': 'GEMINI'}[kind]
    prefix = f'RSTATION_WORKER_{role}_'
    mapped = {}
    for backup in ('', 'BACKUP_'):
        for field in ('API_KEY', 'BASE_URL', 'HTTP_PROXY', 'HTTPS_PROXY'):
            mapped[backup + 'CODEX_' + field] = env.get(prefix + backup + field, '')
    if not mapped['CODEX_API_KEY'].strip() or not mapped['CODEX_BASE_URL'].strip():
        raise ValueError(f'{prefix}API_KEY and {prefix}BASE_URL must both be configured.')
    if mapped.get('BACKUP_CODEX_API_KEY'):
        keys = mapped['BACKUP_CODEX_API_KEY'].split(';')
        raw = mapped.get('BACKUP_CODEX_BASE_URL')
        values = raw.split(';') if raw else [''] * len(keys)
        mapped['BACKUP_CODEX_BASE_URL'] = ';'.join(v.strip() or mapped['CODEX_BASE_URL'] for v in values)
    try:
        result = runtime_api_config.build_cli_endpoints('codex', mapped)
    except ValueError as exc:
        message = str(exc).replace('CODEX_', prefix).replace('BACKUP_' + prefix, prefix + 'BACKUP_')
        raise ValueError(message) from None
    for route in result:
        if not route["api_key"] or not route["base_url"]:
            raise ValueError(f"Missing {kind} API credentials or endpoint. Configure the dedicated rStation worker settings.")
        from common import url
        url(route["base_url"],f"{kind} API endpoint")
        for field in ("http_proxy","https_proxy"):
            if route.get(field): url(route[field],field)
    return result

def executable(kind, env):
    env=dict(env)
    home = Path(env.get("HOME") or Path.home())
    parts=[str(home/".local/bin"),str(home/".local/claude-cli/node_modules/.bin")]
    parts.extend(str(p) for p in (home/".nvm/versions/node").glob("*/bin"))
    env["PATH"]=":".join(parts+[env.get("PATH","")])
    name, key = {'gemini': ('agy', 'ANTIGRAVITY_BIN_PATH'), 'codex': ('codex', 'CODEX_BIN_PATH'),
                 'claude': ('claude', 'CLAUDE_BIN_PATH')}[kind]
    override = env.get(key)
    if override and os.path.isfile(override) and os.access(override, os.X_OK):
        return os.path.abspath(override), env['PATH']
    if binary := shutil.which(name, path=env['PATH']):
        return os.path.abspath(binary), env['PATH']
    raise FileNotFoundError(f'{name} executable not found. Set {key} or add it to PATH.')

class ClaudeResume(ClaudeCliWorkerBackend):
    supports_resume=True
    def __init__(self, disable_web=False, subagents=0):
        self.disable_web=disable_web
        self.subagents=subagents
    def prepare_launch(self, **kwargs):
        result=super().prepare_launch(**kwargs)
        command=list(result.command)
        disallowed=["WebSearch","WebFetch"] if self.disable_web else []
        if not self.subagents:disallowed += ["Agent","Task"]
        if disallowed:command += ["--disallowedTools",*disallowed]
        model=kwargs.get("model_name") or ""
        effort=reasoning_effort("claude",model)
        if self.subagents:
            tools=["Agent","Bash","Edit","Read","Write","Glob","Grep","SendMessage","TaskStop"]
            if not self.disable_web:tools += ["WebSearch","WebFetch"]
            command += ["--safe-mode","--tools",",".join(tools),
                        "--append-subagent-system-prompt",assistant_instructions(self.disable_web),
                        "--forward-subagent-text"]
        # Private homes and no inherited project plugins/config.
        if not self.subagents:command += ["--bare"]
        command += ["--effort",effort,"--setting-sources","","--strict-mcp-config","--mcp-config",'{"mcpServers":{}}']
        return replace(result,command=command,env_overrides={})
    def prepare_resume_launch(self, *, resume_token, **kwargs):
        result=self.prepare_launch(**kwargs)
        return replace(result,command=result.command+["--resume",resume_token])
    def extract_resume_token(self,path):
        try:
            with open(path) as f:
                for line in f:
                    try: value=json.loads(line)
                    except ValueError: continue
                    if isinstance(value,dict) and value.get("session_id"): return value["session_id"]
        except FileNotFoundError: pass
        return None

from worker_control import (bind_fresh_session, control_lock, fresh_process_absent, fresh_start_failed, fresh_state_record,
                            recover_fresh_session, serialize_failure, sync_directory)

from live_adoption import AdoptedWrapper


def legacy_gemini_session(run, worker):
    """Reattach to a resumed Gemini wrapper with a matching launch receipt."""
    if worker.get('kind') != 'gemini':
        return None
    runtime = run/worker['name']/'.runtime'
    state = read(runtime/'state.json', {})
    if (state.get('wrapper_owned') is not True or state.get('status') != 'running'
            or not state.get('token') or type(state.get('launches')) is not int):
        return None
    launch = f"launch_{state['launches']:06d}"
    directory = runtime/launch
    receipt = read(directory/'wrapper.json', {})
    pid, token = state.get('pid'), state.get('pid_token')
    started = receipt.get('started')
    if ((receipt.get('pid'), receipt.get('token'), receipt.get('backend'),
         receipt.get('launch'), receipt.get('session')) != (pid, token, 'gemini', launch, state['token'])
            or not alive(pid, token) or type(started) not in (int, float)):
        return None
    try:
        owner = Path(f'/proc/{pid}/status').read_text()
        uids = next(line.split()[1:] for line in owner.splitlines() if line.startswith('Uid:'))
        if uids != [str(os.geteuid())] * 4 or os.getpgid(pid) != pid or not alive(pid, token):
            return None
    except (OSError, ValueError, StopIteration):
        return None
    native = read(runtime/'live_input.json', {})
    process = AdoptedWrapper((pid, token), (native.get('pid'), native.get('token')), directory)
    transcript = directory/'transcript.jsonl'
    if not transcript.is_file():
        return None
    return CliJobSession(session_id=launch, run_dir=str(directory), backend='gemini',
                         transcript_format='jsonl', process=process, transcript_handle=None,
                         stderr_handle=None, prompt_path=str(directory/'prompt.txt'), command=[],
                         transcript_path=str(transcript), stderr_path=str(directory/'stderr.txt'),
                         last_message_path=None, last_transcript_growth_timestamp=time.time())


class ResearchManager(CliJobManager):
    fresh_attempt_after_resume_exhaustion=True
    resume_reset_requires_tool_progress=True
    def __init__(self, run, config, env, probe=False, *, adopted=None):
        super().__init__()
        self.active_sessions.update(adopted or {})
        self.run,self.config,self.env=Path(run),config,dict(env)
        self.probe=probe
        self.states={};self.routers={};self.provider_relays={};self.log_offsets={};self.pending_tools={}
        self.bin_paths = {kind: executable(kind, env) for kind in {w['kind'] for w in config['workers']}}
        self._provider_secrets = set()
        self._gemini_route_log_after = {}
        constants.CLI_WORKER_TRANSCRIPT_IDLE_TIMEOUT_SECONDS=config.get("idle_seconds",1800)
        for worker in config["workers"]:
            name=worker["name"];path=self.run/name/".runtime/state.json"
            state=read(path,{"spawn":0,"resumes":0,"token":None,"next":0,"launches":0,"route_count":0})
            if name in self.active_sessions:
                session = self.active_sessions[name]
                cursor = state.get('transcript_cursor', {})
                offset = cursor.get('offset')
                tools = cursor.get('pending_tools')
                if session.process.offset is not None:
                    self.log_offsets[session.transcript_path] = session.process.offset
                    self.pending_tools[name] = session.process.pending.copy()
                elif (cursor.get('launch') == session.session_id and type(offset) is int
                        and 0 <= offset <= Path(session.transcript_path).stat().st_size
                        and isinstance(tools, list) and all(type(key) is int for key in tools)):
                    self.log_offsets[session.transcript_path] = offset
                    self.pending_tools[name] = set(tools)
                    session.gemini_identity_conflict = cursor.get('identity_conflict') is True
            elif state.get('fresh_session'):
                with control_lock(path.parent):
                    state=read(path)
                    if fresh_state_record(path.parent,state) and state['fresh_session']['phase'] == 'started' and fresh_process_absent(path.parent,state):
                        recover_fresh_session(path.parent,state)
            elif state.get("launches") and (state.get("token") or state["launches"] > state.get("session_recovery", {}).get("launch", -1)):
                transcript=self.run/name/".runtime"/f"launch_{state['launches']:06d}"/"transcript.jsonl"
                recovered=self._get_cli_job_backend(worker["kind"]).extract_resume_token(str(transcript))
                if (recovered and (worker['kind'] == 'gemini' or state.get('auth_mode') == 'native')
                        and state.get('token') and state['token'] != recovered):
                    if not state.get('blocked_reason'):
                        state.update(status='blocked', blocked_reason='session_identity_conflict')
                        save(path, state)
                elif recovered:state["token"]=recovered
            self.states[name]=state
            if name not in self.active_sessions and self._migrate_provider_state(state) and not probe:
                self.persist(name)
            self._endpoint_resume_counts[name]=state.get("route_count",0)
            (self.run/name/".runtime").mkdir(parents=True,exist_ok=True,mode=0o700)
            if state.get('fresh_session') and fresh_state_record(path.parent,state) and state.get('status') in ('running', 'starting', 'blocked') and state.get('launches'):
                self._recover_refusal(name, path.parent)
        self.last_storage=0
        if not probe:
            for name in self.states:
                self._retry_legacy_hold(name)
                self._publish_recovery_alert(name)

    def _recover_refusal(self,name,folder):
        state=self.states[name]
        if state.get('blocked_reason') not in (None, 'fresh_session_unconfirmed'):
            return
        if not fresh_process_absent(folder,state):
            return
        launch=folder/f"launch_{state['launches']:06d}"
        if state['fresh_session']['phase'] == 'ready':
            return
        observed=SimpleNamespace(backend=self.worker(name)['kind'],transcript_path=str(launch/'transcript.jsonl'),
                                 stderr_path=str(launch/'stderr.txt'),same_session_resume_disabled=False,
                                 transcript_idle_timeout_reason=None)
        failure=self._classify_cli_job_failure(name,observed)
        if observed.backend == 'gemini':
            from gemini_failover import native_result
            terminal = native_result(observed, terminal=True)
            if terminal and terminal.get('status') != 'SUCCESS':
                self._schedule_cli_job_fresh_attempt(name, observed, failure)
        else:
            self._block_model_refusal(name,failure)

    @staticmethod
    def _resume_backoff_schedule(): return BACKOFF
    def _get_cli_job_backend(self,backend):
        if backend == "gemini":return AntigravityResume()
        return ClaudeResume(self.config.get("disable_web",False),self.config.get("subagents",0)) if backend=="claude" else super()._get_cli_job_backend(backend)
    def worker(self,name):
        from worker_control import effective_worker
        return effective_worker(next(w for w in self.config["workers"] if w["name"]==name), self.states.get(name, {}))
    @staticmethod
    def _migrate_provider_state(state):
        legacy = ('providers', 'launch_route_ids', 'route_next', 'route_policy', 'route_trial',
                  'route_legacy', 'route_primary_at', 'route_trial_failures', 'route_failures',
                  'route_offset', 'route_seed', 'route_index', 'provider_interrupt')
        rotation = state.get('gemini_rotation', {})
        if not (any(field in state for field in legacy)
                or rotation.get('version') == 1
                or len(state.get('launch_route_id') or '') == 64):
            return False
        for key in (*legacy, 'launch_route_id', 'launch_route_pool', 'gemini_recovery_route',
                    'last_success_routes', 'missing_session_routes', 'session_failure_streak',
                    'route_current', 'route_failed_at'):
            state.pop(key, None)
        # Keep everything that is not provider identity: the compaction and idle-fence
        # markers, and the launch/session bookkeeping that the failed-claim repair and
        # the per-launch evidence read (a historical repair is recognised by
        # rotation['launch'] == state['launches']).
        retained = {key: rotation[key] for key in ('compact_pending', 'compact_launch', 'await_idle',
                                                   'launch', 'session', 'started',
                                                   'successful_tool', 'substantive_reply')
                    if key in rotation}
        if retained:
            state['gemini_rotation'] = retained
        else:
            state.pop('gemini_rotation', None)
        return True

    def provider_pool(self, name):
        family = self.worker(name)['kind']
        return providers.for_worker(self.run, name, family)

    def auth_mode(self, name, pool):
        return providers.worker_auth_mode(self.run, self.worker(name), self.states[name], pool, self.env)

    def persist(self,name):
        save(self.run/name/".runtime/state.json",self.states[name])
    def log(self,name,text):
        from startup_environment import SERVICE_AUTH_SETTINGS
        service_secrets = {self.env.get(key) for key in SERVICE_AUTH_SETTINGS} - {None, ''}
        for secret in sorted(service_secrets, key=len, reverse=True):
            text = text.replace(secret, "[redacted]")
        for secret in getattr(self,"_provider_secrets",set()):
            if secret:text=text.replace(secret,"[redacted]")
        line=time.strftime("%Y-%m-%d %H:%M:%S UTC",time.gmtime())+" "+text+"\n"
        with (self.run/name/".runtime/console.log").open("a") as f:f.write(line)
    def _load_cli_job_state(self,name):
        if self.states[name].get("blocked_reason")==RESTRICTION_HOLD:
            state=self.states[name]
            return CliJobState(self.worker(name)["kind"],state["spawn"],state["resumes"],
                               2**31,14,state.get("token"),state.get("next",0),False,False)
        from worker_control import guard_launch
        from gemini_failed_claim import apply_pending
        repair_ready = self.probe or self.worker(name)['kind'] != 'gemini' or apply_pending(self, name)
        if not repair_ready or self.states[name].get("blocked_reason") in RECOVERY_HOLDS or not guard_launch(self,name):
            s=self.states[name]
            return CliJobState(self.worker(name)["kind"],s["spawn"],s["resumes"],2**31,14,s.get("token"),s.get("next",0),False,False)
        s=self.states[name]
        return CliJobState(self.worker(name)["kind"],s["spawn"],s["resumes"],2**31,14,s.get("token"),s.get("next",0),
                           not s.get("token") and time.time()>=s.get("next",0),bool(s.get("token")))
    def launch_cli_job(self,name):
        folder=self.run/name/'.runtime'
        with control_lock(folder):
            try:
                return super().launch_cli_job(name)
            except Exception:
                if fresh_start_failed(self.states[name]):
                    self.persist(name)
                    self.log(name,'Fresh Claude launch could not be confirmed; worker blocked.')
                    return False
                raise

    def _format_cli_job_session_id(self,name,state,decision):
        saved=self.states[name]
        number=saved['launches']+1
        if saved.get('fresh_session', {}).get('phase') == 'ready':
            # A restored state file can predate an existing launch directory.
            for path in (self.run/name/'.runtime').glob('launch_*'):
                suffix=path.name.removeprefix('launch_')
                if suffix.isdecimal():
                    number=max(number,int(suffix)+1)
        return f'launch_{number:06d}'
    def _claim_cli_job_launch(self,name,session_id,decision):
        from worker_control import guard_launch
        if self.states[name].get("blocked_reason")==RESTRICTION_HOLD:return None
        if self.states[name].get("blocked_reason") in RECOVERY_HOLDS or not guard_launch(self,name):return None
        s=self.states[name]
        worker = self.worker(name)
        try:
            pool = self.provider_pool(name)
            mode = self.auth_mode(name, pool)
            if mode == 'native':
                self._native_model(worker, s)
                inputs = native_auth.auth_inputs(worker['kind'], self.env, s.get('native_auth_inputs'))
                if worker['kind'] == 'gemini':
                    current = read(self.run/'run.json', self.config)
                    context = native_auth.gemini_context(current.get('gemini_context_tokens', 500000),
                                                        s.get('native_context_tokens', 0))
        except (OSError, ValueError) as exc:
            now = time.monotonic()
            if now >= self._gemini_route_log_after.get(name, 0):
                detail = str(exc) if isinstance(exc, ValueError) else ''
                self.log(name, f'Launch deferred. Check providers.env. {detail}'.rstrip())
                self._gemini_route_log_after[name] = now + 60
            return None
        self._gemini_route_log_after.pop(name, None)
        if mode == 'api' and worker['kind'] == 'gemini' and not self.probe:
            from gemini_failed_claim import first_resume_allowed
            if not first_resume_allowed(self, name, s, pool, decision):
                return None
        selected = providers.ordered(pool, s, time.time())[0] if pool else None
        if selected and worker['kind'] == 'gemini' and not self.probe:
            from gemini_failover import choose
            rotation = s.get('gemini_rotation', {})
            if rotation.get('next_key') and rotation['next_key'] in {provider.name for provider in pool}:
                selected = pool[choose(s, pool)]
        fresh = s.get('fresh_session', {})
        if fresh.get('phase') == 'ready':
            route = fresh.get('route')
            selected = next((provider for provider in pool if provider.name == route), None)
            if selected is None:
                return None
        s.update(spawn=decision.spawn_count,resumes=decision.resume_count,launches=s["launches"]+1,
                 status="starting",route_count=decision.endpoint_resume_count or 0,auth_mode=mode)
        if mode == 'native':
            s['native_model'] = self._native_model(worker, s)
            s['native_auth_inputs'] = inputs
            if worker['kind'] == 'gemini':
                s['native_context_tokens'] = context
        if fresh.get('phase') == 'ready':
            s['launches']=int(session_id.removeprefix('launch_'))
            fresh.update(phase='started',launch=session_id)
            self.persist(name)
            sync_directory(self.run/name/'.runtime')
        else:
            self.persist(name)
        return {**s, 'route_launch': (pool, selected)}

    @staticmethod
    def _native_model(worker, state):
        model = state.get('native_model', worker['model'] if worker.get('model_explicit') else '')
        return native_auth.model_selection(worker['kind'], model)

    def _build_cli_job_launch_spec(self,name,session_id,decision,claimed):
        w=self.worker(name);work=(self.run/name).resolve()
        if claimed.get('auth_mode') == 'native':
            return self._build_native_launch(name, work, session_id, decision, claimed)
        for part in (".home",".codex",".claude",".cache",".tmp"): (work/part).mkdir(exist_ok=True)
        fresh=claimed.get('fresh_session', {})
        explicit_fresh=fresh.get('phase')=='started' and not decision.is_resume
        state = self.states[name]
        if 'route_launch' in claimed:
            launch_pool, selected = claimed['route_launch']
        else:
            launch_pool = self.provider_pool(name)
            selected = providers.ordered(launch_pool, state, time.time())[0]
        index = launch_pool.index(selected)
        family = w['kind']
        settings = selected.environment(family)
        prefix = f'RSTATION_WORKER_{family.upper()}_'
        self._provider_secrets.update(p.api_key for p in launch_pool)
        if family == 'gemini' and not self.probe:
            from gemini_failover import begin
            begin(state, launch_pool, index, w['model'])
        state.update(launch_route_id=selected.name, launch_route_pool=self._recovery_routes(name, launch_pool),
                     launch_resume_token=decision.resume_token if decision.is_resume else None)
        # Model traffic is direct unless the run explicitly selects a proxy.
        # This also covers legacy run files with a missing/null setting.
        model_proxy=self.config.get("model_api_proxy") or "direct"
        if model_proxy=="direct":model_proxy=None
        hosts={urlsplit(r.base_url).hostname for r in launch_pool}
        # Apply hostname-specific connectivity fixes on the next launch only;
        # existing native turns and their open connections remain untouched.
        current = self.config if explicit_fresh else read(self.run/'run.json',self.config)
        configured=current.get("model_api_host_proxies") or {}
        if (not isinstance(configured,dict) or
                any(not isinstance(host,str) or not isinstance(proxy,str) for host,proxy in configured.items())):
            raise ValueError("Model host proxies must map hostnames to HTTP(S) proxy URLs.")
        host_proxies={host:url(proxy,"Model host proxy") for host,proxy in configured.items() if host in hosts}
        # A provider's own proxy applies to that provider's host only, through the
        # worker's local router, so research traffic keeps the research proxy.
        for provider in launch_pool:
            if proxy := (provider.https_proxy or provider.http_proxy):
                host_proxies.setdefault(urlsplit(provider.base_url).hostname, url(proxy, "Provider proxy"))
        if self.config.get("platform_proxy"):
            host_proxies[urlsplit(self.config["url"]).hostname]=self.config["platform_proxy"]
        # A fully direct launch needs no local routing intermediary.
        proxy_env={}
        if model_proxy or self.config.get("research_proxy") or host_proxies:
            if name not in self.routers:
                self.routers[name]=Router(hosts,self.config.get("research_proxy"),model_proxy,
                                         [urlsplit(self.config["url"]).hostname],
                                         host_proxies=host_proxies).__enter__()
            else:
                self.routers[name].model_hosts=hosts
                self.routers[name].model_proxy=model_proxy
                self.routers[name].host_proxies=host_proxies
            proxy_env={key:self.routers[name].url for key in
                       ("HTTP_PROXY","HTTPS_PROXY","http_proxy","https_proxy")}
        # Credentials stay in memory and child environments, never run.json.
        env={k:v for k,v in self.env.items() if not any(x in k.upper() for x in ("API_KEY","AUTH_TOKEN","ACCESS_TOKEN","BASE_URL","PROXY")) and not k.startswith("BACKUP_")}
        env.pop(native_auth.MODE_ENV, None)
        # Direct CLI inputs are now forwarded through the controller in
        # memory. The API path must retain its own explicit authentication.
        from startup_environment import SETTINGS
        for key in native_auth.NATIVE_INPUTS - SETTINGS:
            env.pop(key, None)
        for key in native_auth.HOME_SETTINGS - {'HOME', 'USER', 'LOGNAME'}:
            env.pop(key, None)
        env.pop('GEMINI_CLI_HOME', None)
        if os.geteuid() != 0 and not self.probe:
            from startup_environment import SERVICE_AUTH_SETTINGS
            env.update({key: self.env[key] for key in SERVICE_AUTH_SETTINGS if key in self.env})
        env.update(HOME=str(work/".home"),CODEX_HOME=str(work/".codex"),CLAUDE_CONFIG_DIR=str(work/".claude"),
                   XDG_CONFIG_HOME=str(work/".home/.config"),XDG_CACHE_HOME=str(work/".cache"),
                   TMPDIR=str(work/".tmp"),PATH=self.bin_paths[w["kind"]][1],PYTHONUNBUFFERED="1",
                   VIRTUAL_ENV=str(work/".venv"),CUDA_VISIBLE_DEVICES="",OMP_NUM_THREADS="5",OPENBLAS_NUM_THREADS="5",MKL_NUM_THREADS="5",
                   CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1")
        env.pop("RSTATION_CLAUDE_COMPACT",None)
        recovery = self.states[name].get('claude_compaction', {})
        if w["kind"] == "claude" and not self.probe and recovery.get('pending') and recovery.get('session') == self.states[name].get('token'):
            env['RSTATION_CLAUDE_COMPACT'] = recovery['session']
            recovery['pending'] = False
            self.persist(name)
        env.pop("RSTATION_GEMINI_COMPACT",None)
        env.pop("RSTATION_WORKER_LIVE_INPUT",None)
        env.pop('RSTATION_FRESH_START',None)
        env.pop('RSTATION_FRESH_NATIVE_ID',None)
        if explicit_fresh:
            env['RSTATION_FRESH_START']=fresh['id']
            if fresh['native_id'] is not None:
                env['RSTATION_FRESH_NATIVE_ID']=fresh['native_id']
        if self.config.get("live_input", False) and not self.probe:
            env["RSTATION_WORKER_LIVE_INPUT"]="1"
        env.update(proxy_env)
        env.update({key: value for key, value in settings.items() if 'PROXY' not in key})
        env["PATH"]=str(work/".venv/bin")+":"+env["PATH"]
        for key in ("CONDA_PREFIX","CONDA_DEFAULT_ENV","PYTHONHOME"):env.pop(key,None)
        direct_models = [urlsplit(r.base_url).hostname for r in launch_pool
                         if urlsplit(r.base_url).hostname not in host_proxies] if not model_proxy else []
        bypass=",".join(dict.fromkeys(["localhost","127.0.0.1","::1"]+direct_models+([] if self.config.get("platform_proxy") else [urlsplit(self.config["url"]).hostname])))
        env.update(NO_PROXY=bypass,no_proxy=bypass)
        if w["kind"]=="codex":env.update(CODEX_API_KEY=settings[prefix + "API_KEY"],CODEX_BASE_URL=settings[prefix + "BASE_URL"])
        elif w["kind"] == "gemini":
            env.update(GEMINI_API_KEY=settings[prefix + "API_KEY"],GOOGLE_GEMINI_BASE_URL=settings[prefix + "BASE_URL"])
            rotation = self.states[name].get('gemini_rotation', {})
            if not self.probe and rotation.pop('compact_pending', False):
                rotation['compact_launch'] = str(self.states[name]['launches'])
                env['RSTATION_GEMINI_COMPACT'] = rotation['compact_launch']
                self.persist(name)
            # Apply operator budget changes on the next launch without stopping
            # other researchers or their experiments in this running controller.
            context_tokens=int(read(self.run/"run.json",{}).get("gemini_context_tokens",
                               self.config.get("gemini_context_tokens",500000)))
            validate_context_budget(context_tokens)
            from council import enabled
            current_config=read(self.run/"run.json",self.config)
            current_worker=next((v for v in current_config.get('workers',[]) if v['name']==w['name']),w)
            prepare_profile(work,self.config.get("disable_web",False),w["model"],context_tokens,
                            council=enabled(current_config,current_worker),coder=__import__('coder').enabled(current_config,current_worker))
        else:env.update(ANTHROPIC_API_KEY=settings[prefix + "API_KEY"],ANTHROPIC_BASE_URL=settings[prefix + "BASE_URL"])
        if w["kind"]=="claude" and self.config.get("subagents",0):
            env.update(CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS=str(self.config["subagents"]),
                       CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH="1",CLAUDE_CODE_SUBAGENT_MODEL=w["model"],
                       CLAUDE_CODE_EFFORT_LEVEL=reasoning_effort("claude",w["model"]))
        if not self.probe:
            env = self._relay_environment(name, work, session_id, family, w['model'],
                                          launch_pool, selected, current, env)
        return self._research_launch_spec(name, work, session_id, decision, claimed, current, env,
                                          w['model'], f'provider {selected.name}', explicit_fresh)

    def _build_native_launch(self, name, work, session_id, decision, claimed):
        w = self.worker(name)
        model = claimed['native_model']
        current = read(self.run/'run.json', self.config)
        env = native_auth.environment(self.env, w['kind'])
        self._provider_secrets.update(value for key, value in env.items()
                                      if key in native_auth.NATIVE_INPUTS and
                                      any(part in key for part in ('KEY', 'TOKEN', 'AUTH', 'HEADERS')))
        (work/'.tmp').mkdir(exist_ok=True)
        env.update(TMPDIR=str(work/'.tmp'), PATH=str(work/'.venv/bin')+':'+self.bin_paths[w['kind']][1],
                   PYTHONUNBUFFERED='1', VIRTUAL_ENV=str(work/'.venv'), CUDA_VISIBLE_DEVICES='',
                   OMP_NUM_THREADS='5', OPENBLAS_NUM_THREADS='5', MKL_NUM_THREADS='5',
                   CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC='1')
        for key in ('CONDA_PREFIX', 'CONDA_DEFAULT_ENV', 'PYTHONHOME'):
            env.pop(key, None)
        if self.config.get('live_input', False) and not self.probe:
            env['RSTATION_WORKER_LIVE_INPUT'] = '1'
        if w['kind'] == 'gemini':
            env[native_auth.CONTEXT_ENV] = str(claimed['native_context_tokens'])
            from council import enabled
            from coder import enabled as coder_enabled
            current_worker = next((v for v in current['workers'] if v['name'] == name), w)
            prepare_profile(work, self.config.get('disable_web', False),
                            council=enabled(current, current_worker), coder=coder_enabled(current, current_worker),
                            native=True)
        if w['kind'] == 'claude' and self.config.get('subagents', 0):
            env.update(CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS=str(self.config['subagents']),
                       CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH='1')
        return self._research_launch_spec(name, work, session_id, decision, claimed, current, env,
                                          model, 'native CLI login')

    def _research_launch_spec(self, name, work, session_id, decision, claimed, current, env,
                              model, authentication, explicit_fresh=False):
        w = self.worker(name)
        from capabilities import install_skills
        current_worker=next((v for v in current.get('workers',[]) if v['name']==w['name']),w)
        if not self.probe:install_skills(self.run,current,current_worker)
        if explicit_fresh:
            current={k:v for k,v in current.items() if k!='replacement_first_instruction'}
        prompt="Reply exactly Hello. Do not use tools." if self.probe else "Continue your research." if decision.is_resume else initial_prompt(current,current_worker,work)
        if not self.probe and not decision.is_resume and not explicit_fresh and claimed["launches"]>1:
            prompt+="\nYour previous session was interrupted. Read CONTINUATION.md and your saved notes, reuse your account and workspace, and continue the existing research.\n"
            if claimed.get("session_recovery"):
                prompt+="The preserved previous session state and continuation are in .runtime/session-recovery/. Check existing experiments before launching anything new.\n"
        self.log(name,f"{'Resuming' if decision.is_resume else 'Starting'} {model or 'CLI default'} ({authentication}, {session_id})")
        native = env.get(native_auth.MODE_ENV) == '1'
        effort = () if native else ('model_reasoning_effort='+json.dumps(reasoning_effort("codex",model)),)
        return CliJobLaunchSpec(self.bin_paths[w["kind"]][0],str(work/".runtime"/session_id),w["kind"],model,str(work),str(work),prompt,env,
                network_access=not self.config.get("disable_web",False),
                codex_config_overrides=('features.enable_request_compression=false',) + effort +
                (codex_delegation_config(work,'' if native else model,self.config.get("subagents",0),self.config.get("disable_web",False)) if w["kind"]=="codex" else ()) +
                (('features.apps=false','mcp_servers={}') if self.config.get("disable_web") else ()))

    def _relay_environment(self, name, work, session_id, family, model, pool, selected, config, env):
        previous = self.provider_relays.pop(name, None)
        if previous is not None:
            previous.__exit__(None, None, None)
        relay = ProviderRelay(self.run, name, family, config, model, pool=pool,
                              preferred=selected.name if selected != pool[0] else None,
                              route_path=work / '.runtime' / session_id / 'provider-route.json',
                              environment=env)
        self.provider_relays[name] = relay.__enter__()
        self._provider_secrets.add(relay.token)
        return relay.environment(env)

    def _record_pending_tools(self,name,event,backend):
        pending=self.pending_tools.setdefault(name,set())
        if backend=="claude":
            if event.get("type")=="system" and event.get("subtype")=="permission_denied":
                pending.discard(event.get("tool_use_id"))
            for part in claude_content(event):
                if part.get("type")=="tool_use":pending.add(part.get("id"))
                elif part.get("type")=="tool_result":pending.discard(part.get("tool_use_id"))
        elif backend=="codex":
            item=event.get("item",{})
            if event.get("type")=="item.completed":pending.discard(item.get("id"))
            elif event.get("type")=="item.started" and item.get("type") in {
                    "command_execution","file_change","mcp_tool_call","web_search","collab_tool_call"}:
                pending.add(item.get("id"))
        elif backend=="gemini":
            step=event.get("step_update",{})
            if step.get("step_type")=="tool":
                key=step.get("step_index")
                if step.get("state") in {"DONE","ERROR","FAILED","CANCELLED"}:pending.discard(key)
                else:pending.add(key)
    @staticmethod
    def _prepare_cli_job_launch(spec,decision,backend_getter):
        prepared=CliJobManager._prepare_cli_job_launch(native_auth.preparation_spec(spec),decision,backend_getter)
        prepared=native_auth.prepare_command(spec,prepared)
        # Native trusted researchers need to use the host-wide GPU coordinator.
        # The isolated benchmark launcher remains a separate container boundary.
        if spec.backend=="codex":
            command=list(prepared.command)
            if "workspace-write" in command:command[command.index("workspace-write")]="danger-full-access"
            prepared=replace(prepared,command=command)
        native_binary = prepared.command[0]
        if spec.env.get('RSTATION_FRESH_NATIVE_ID'):
            prepared=replace(prepared,command=[*prepared.command,'--session-id',spec.env['RSTATION_FRESH_NATIVE_ID']])
        if spec.env.get("RSTATION_WORKER_LIVE_INPUT")=="1":
            command=[sys.executable,str(SOURCE/"live_cli.py"),"--kind",spec.backend,
                     "--workspace",spec.workspace_root,"--prompt-file",str(Path(spec.run_dir)/"prompt.txt"),
                     "--model",spec.model_name,"--conversation",decision.resume_token or "",
                     "--",*prepared.command]
            prepared=replace(prepared,command=command,stdin_text=None)
        elif spec.backend == "gemini" and not (spec.env.get('RSTATION_PROVIDER_RELAY') or spec.env.get(native_auth.MODE_ENV)):
            from gemini_stream import wrap_neon_launch
            prepared = wrap_neon_launch(prepared, spec.model_name)
        compact_sid = spec.env.get("RSTATION_CLAUDE_COMPACT")
        if compact_sid and spec.backend == "claude" and compact_sid == decision.resume_token:
            prepared = replace(prepared, command=[sys.executable, str(SOURCE/"claude_compaction.py"),
                str(spec.workspace_root), compact_sid, native_binary, spec.model_name, *prepared.command])
        return prepared
    def _mark_cli_job_pid(self,name,pid):
        self.states[name].pop('wrapper_owned', None)
        self.states[name].update(pid=pid,pid_token=pid_token(pid),last_process_group=pid,status="running",started=time.time())
        self.persist(name)
    def _terminate_cli_job_process(self,session,*,force=False):
        if isinstance(session.process, AdoptedWrapper):
            try:
                session.process.signal(signal.SIGKILL if force else signal.SIGTERM)
            except ProcessLookupError:
                pass
            return
        work=Path(session.run_dir).parent.parent
        state=self.states.get(work.name,{})
        # The first fresh launch owns one live wrapper. Let its shutdown
        # handler clean up Claude without signalling the launch group.
        if state.get('fresh_session', {}).get('launch') == session.session_id:
            if session.process.poll() is None:
                try:
                    (session.process.kill if force else session.process.terminate)()
                except ProcessLookupError:
                    pass
            return
        super()._terminate_cli_job_process(session,force=force)
    def _on_cli_job_process_exited(self,name,session,code):
        # A process can write its final events after the poll's first read.
        # Drain unread bytes before classifying failure or recording success.
        self._before_cli_job_poll()
    def _cli_job_completion_ready(self,name,session):
        if self.states[name].get("blocked_reason")==RESTRICTION_HOLD:
            return False
        return (not getattr(session, 'gemini_identity_conflict', False)
                and not getattr(session,"transcript_idle_timeout_triggered",False)
                and session.process.returncode==0 and self.completed(session))
    @staticmethod
    def completed(session):
        events=list(CliJobManager._read_transcript_events(session.transcript_path))
        if getattr(session,"backend",None)=="claude":
            results=[e for e in events if isinstance(e,dict) and e.get("type")=="result"]
            return bool(results and not results[-1].get("is_error",False)
                        and results[-1].get("stop_reason")!="refusal"
                        and results[-1].get("subtype") not in {"error_max_turns","error_during_execution"})
        if any(e.get("event")=="result" for e in events if isinstance(e,dict)):
            return completed_turn(e for e in events if isinstance(e,dict))
        for e in events:
            if not isinstance(e,dict):continue
            if e.get("type")=="turn.completed":return True
            if e.get("type")=="result" and not e.get("is_error",False) and e.get("subtype") not in {"error_max_turns","error_during_execution"}:return True
        return False
    def _on_cli_job_completed(self,name,session,code):
        if self.states[name].get("blocked_reason")==RESTRICTION_HOLD:
            self._hold_gemini_restriction(name,exited=True)
            return
        s=self.states[name]
        if fresh_start_failed(s):
            s['pid']=None
            self.persist(name)
            return
        token=s.get('token') if s.get('fresh_session') else self._get_cli_job_backend(session.backend).extract_resume_token(session.transcript_path)
        # Keep the successful endpoint for subsequent conversations.
        s.update(token=token or s.get("token"),resumes=0,next=time.time()+5,status="probe_ok" if self.probe else "continuing",
                 pid=None,last_success=time.time(),route_count=0)
        self._endpoint_resume_counts[name]=0
        s.pop('claude_compaction',None)
        s.get('gemini_rotation', {}).pop('cancelled_retry_sid', None)
        s.pop('retry_streak', None)
        s.pop('session_failure_streak', None)
        s.pop('gemini_outage', None)
        self._record_route_success(name, s['last_success'])
        self.persist(name);self.log(name,"Turn completed; continuing research." if not self.probe else "Model connectivity check passed.")
    def _block_model_refusal(self,name,failure):
        if failure.category!="model_refusal":return False
        state=self.states[name]
        state.update(status="blocked",blocked_reason="model_refusal",next=0,pid=None,
                     last_failure_category="model_refusal",last_error="Native model refusal")
        self.persist(name)
        self._publish_recovery_alert(name)
        self.log(name,"Native model refusal; conversation retained for operator review.")
        return True

    def _resume_pending_reasoning_notice(self,name,failure):
        if failure.category != 'reasoning_notice_pending':
            return False
        state = self.states[name]
        state.update(status='retrying', pid=None, next=time.time()+5)
        self.persist(name)
        return True

    def _classify_cli_job_failure(self,name,session):
        if self.states[name].get("blocked_reason")==RESTRICTION_HOLD:
            return CliJobFailure(RESTRICTION_HOLD,False,RESTRICTION_DETAIL)
        if getattr(session, 'gemini_identity_conflict', False):
            return CliJobFailure('session_identity_conflict', False, 'Native conversation identity changed.')
        rejected_native_outage = False
        if getattr(session, 'backend', None) == 'gemini':
            from gemini_failover import exact_native_outage, native_result, outage_candidate, outage_identity_allowed
            state = self.states[name]
            terminal = native_result(session, terminal=True)
            if (not getattr(session, 'same_session_resume_disabled', False)
                    and not getattr(session, 'same_session_resume_disabled_reason', None)
                    and not state.get('session_unavailable')
                    and state.get('blocked_reason') in (None, 'gemini_unclassified_failure')
                    and outage_identity_allowed(state)
                    and exact_native_outage(terminal, state.get('token'))):
                return CliJobFailure('provider_unavailable', True, 'Gemini provider unavailable.')
            rejected_native_outage = outage_candidate(native_result(session))
        # Only a concrete CLI error can invalidate a saved conversation.
        texts=[]
        confirmed_model_refusal=False
        refusal_record=None
        reasoning_result=None
        native_sid=None
        last_event=None
        try:texts.append(Path(session.stderr_path).read_text(errors="replace")[-16000:])
        except OSError:pass
        for event in self._read_transcript_events(session.transcript_path):
            if not isinstance(event,dict):continue
            native_sid=native_sid or event.get("session_id")
            last_event=event
            if event.get('type') == 'system' and event.get('subtype') == 'model_refusal_no_fallback':
                refusal_record=event
            if event.get("type")=="result":
                refusal = event if 'api_refusal_category' in event else refusal_record
                refusal_record=None
                reasoning_result = (event, refusal) if refusal and refusal.get('api_refusal_category') == 'reasoning_extraction' else None
                confirmed_model_refusal = session.backend == "claude" and event.get("stop_reason") == "refusal"
            if event.get("type")=="system" and event.get("subtype")=="api_retry":
                texts.append("HTTP "+str(event.get("error_status","unknown")))
            if event.get("type")=="assistant" and (event.get("error") or event.get("isApiErrorMessage")):
                texts.append(json.dumps(event))
            if event.get("event")=="result" and event.get("result",{}).get("status")!="SUCCESS":texts.append(json.dumps(event))
            if event.get("type") in {"error","turn.failed"} or (event.get("type")=="result" and event.get("is_error")):
                texts.append(json.dumps(event))
        detail=" ".join(texts).lower()
        markers=("no conversation found with session id","session not found","no session found",
                 "conversation not found","failed to load session","could not find session",
                 "no rollout found for thread id")
        if getattr(session, 'backend', None) == 'claude' and native_sid and reasoning_result:
            from live_cli import claude_result_failed
            from messages import Messages
            terminal, refusal = reasoning_result
            state = self.states[name]
            launch = Path(session.transcript_path).parent.name
            delivery_prefix = f'claude-reasoning-refusal:{launch}:'
            if (claude_result_failed(terminal) and native_sid == state.get('token')
                    and terminal.get('session_id', native_sid) == refusal.get('session_id', native_sid) == native_sid
                    and not state.get('session_unavailable') and not state.get('blocked_reason')
                    and not getattr(session, 'same_session_resume_disabled', False)
                    and any(row.get('native_session') == native_sid and row['status'] in ('queued', 'sent')
                            and row.get('delivery_key', '').startswith(delivery_prefix)
                            for row in Messages(self.run/name).list())):
                return CliJobFailure('reasoning_notice_pending', True, 'Queued operator notice for the saved session.')
        if confirmed_model_refusal:
            return CliJobFailure("model_refusal",False,"Native model refusal; retain conversation for operator review.")
        if getattr(session,"backend",None)=="claude":
            from claude_compaction import overflow
            terminal = next((e for e in reversed(list(self._read_transcript_events(session.transcript_path))) if e.get("type") in {"result","assistant","user"}), {})
            if terminal.get('is_error') and terminal.get('result') == 'rstation: native Claude compaction failed':
                return CliJobFailure("claude_compaction_failed",False,"Native Claude compaction failed.")
            if overflow(terminal):
                return CliJobFailure("claude_context_overflow",True,"Claude reported a context overflow.")
        if any(marker in detail for marker in markers):
            return CliJobFailure("session_unavailable",False,"The CLI reports that the saved conversation is unavailable.")
        if self._confirmed_claude_watchdog(name,session,native_sid,last_event):
            return CliJobFailure("claude_watchdog_resume",True,"Claude watchdog confirmed an idle CLI.")
        from antigravity import GATEWAY_TIMEOUT
        if GATEWAY_TIMEOUT.search(detail):
            return CliJobFailure("gateway_timeout", True, "The turn outlasted the relay gateway.")
        if not rejected_native_outage and provider_unavailable(detail):
            return CliJobFailure("provider_unavailable",True,
                                 "Provider unavailable; retain the saved conversation.")
        return super()._classify_cli_job_failure(name,session)

    def _confirmed_claude_watchdog(self,name,session,sid,event):
        if (session.backend!="claude" or self.active_sessions.get(name) is not session
                or getattr(session,"same_session_resume_disabled",False)
                or getattr(session,"same_session_resume_disabled_reason",None)):
            return False
        state=self.states[name]
        if (not isinstance(sid,str) or not sid or sid!=state.get("token")
                or state.get("session_unavailable") or state.get("pid")!=session.process.pid
                or session.session_id!=f"launch_{state['launches']:06d}"):
            return False
        if "--resume" in session.command and session.command[session.command.index("--resume")+1]!=sid:
            return False
        if getattr(session,"claude_watchdog_sid",None)==sid:
            return True
        from live_cli import CLAUDE_WATCHDOG_EXIT
        return (str(SOURCE/"live_cli.py") in session.command
                and session.process.returncode==CLAUDE_WATCHDOG_EXIT and event is not None
                and event.get("type")=="watchdog" and event.get("action")=="resume_native"
                and event.get("launch")==session.session_id and event.get("sid")==sid
                and event.get("wrapper_pid")==session.process.pid)

    @serialize_failure
    def _schedule_cli_job_fresh_attempt(self,name,session,failure):
        if (self.states[name].get("blocked_reason")==RESTRICTION_HOLD
                or failure.category==RESTRICTION_HOLD):
            self._hold_gemini_restriction(name,exited=True)
            return
        if failure.category == 'claude_watchdog_resume' and self.states[name]['resumes'] >= 14:
            failure.resume_budget_exhausted = True
        from gemini_failover import (native_result, failure_hold, outage_identity_allowed,
                                     checkpoint_cancellation, retry_checkpoint_cancellation, block, CONTEXT)
        state = self.states[name]
        sid = state.get('token') or failure.resume_token
        kind = self.worker(name)['kind']
        gemini = kind == 'gemini'
        result = native_result(session) if gemini and session is not None else {}
        if gemini and (failure.category == 'model_refusal' or failure_hold(result, sid) == 'model_refusal'):
            return block(self, name, 'model_refusal')
        if (failure.category == 'session_identity_conflict'
                or sid and failure.resume_token not in (None, sid)
                or gemini and (failure_hold(result, sid) or not outage_identity_allowed(state))):
            state.update(status='blocked', blocked_reason='session_identity_conflict', pid=None, next=0)
            self.persist(name)
            self._publish_recovery_alert(name)
            return
        if gemini and result.get('error') == 'stream input cancelled: context canceled':
            if checkpoint_cancellation(self, name, session):
                return retry_checkpoint_cancellation(self, name)
            return block(self, name, 'gemini_unclassified_failure')
        native = state.get('auth_mode') == 'native'
        if gemini and not native and sid and self.config.get('live_input') and CONTEXT.search(str(result.get('error', ''))):
            rotation = state.setdefault('gemini_rotation', {})
            if rotation.get('compact_sid') != sid:
                rotation.update(compact_sid=sid, compact_pending=True, await_idle=True)
                state.update(status='retrying', pid=None, next=time.time() + 1)
                self.persist(name)
                return
        if self._resume_pending_reasoning_notice(name,failure):return
        from worker_control import handle_failure
        if handle_failure(self, name, failure):return
        if kind == 'claude' and self._block_model_refusal(name,failure):return
        self._retry_legacy_hold(name, finished=True)
        if state.get('blocked_reason') in RECOVERY_HOLDS:
            return
        if native:
            self._retry_same_auth(name, sid)
            return
        try:
            pool = self.provider_pool(name)
        except (OSError, ValueError):
            pool = []
        if not pool:
            self._retry_same_auth(name, sid)
            return
        from claude_compaction import schedule as schedule_compaction
        if session is not None and schedule_compaction(self,name,session,failure):return
        if self._maybe_recover_session(name,session,failure,configured=pool):return
        if state.get('blocked_reason') in RECOVERY_HOLDS:
            return
        if failure.category == 'session_unavailable' and not gemini and sid:
            state.update(token=None, session_unavailable=True, status='retrying', pid=None,
                         next=time.time() + 10, resumes=0, route_count=0)
            self._endpoint_resume_counts[name] = 0
            self.persist(name)
            return
        if gemini and sid and failure.category != 'gateway_timeout' and state.get('gemini_rotation', {}).get('key'):
            from gemini_failover import schedule
            if schedule(self, name, session, failure):
                self._endpoint_resume_counts[name] = 0
                return
        from gemini_outage import start
        now = time.time()
        if failure.category == 'provider_unavailable':
            start(state, sid, now)
        rotation = state.setdefault('gemini_rotation', {}) if gemini else {}
        if gemini and rotation.get('scheduled_launch') == state.get('launches'):
            return
        selected = state.get('launch_route_id')
        providers.failed(pool, state, selected, now)
        if gemini:
            rotation.update(next_key=state.get('route_current'), scheduled_launch=state.get('launches'), await_idle=True)
        self._retry_same_auth(name, sid)

    def _retry_same_auth(self, name, sid):
        state = self.states[name]
        now = time.time()
        attempts = state.get('retry_streak', 0) + 1
        adoption = state.get('session_adoption', {})
        if adoption.get('status') == 'running':
            adoption['status'] = 'pending'
        state.pop('session_unavailable', None)
        state.pop('gemini_recovery_route', None)
        state.update(token=sid, pid=None, status='retrying', resumes=0, route_count=0,
                     next=now+BACKOFF[min(attempts-1, len(BACKOFF)-1)],
                     retry_streak=attempts, retry_total=state.get('retry_total', 0)+1)
        self._endpoint_resume_counts[name] = 0
        self.persist(name)

    _schedule_cli_job_resume = _schedule_cli_job_fresh_attempt

    def _on_cli_job_attempts_exhausted(self,name,session,failure):
        self._schedule_cli_job_fresh_attempt(name,session,failure)

    @staticmethod
    def _research_progress(state):
        # Stream keepalives, API retries and new session IDs are not progress.
        return max(state.get(key,0) for key in ("last_response","last_tool_completed","last_success"))

    def _session_recovery_protected(self,name,session):
        """A terminal CLI may still own orphaned tools or background jobs."""
        work=self.run/name
        if self.states[name].get("worker_control"):return True
        if (self.run/"STOP").exists() or (work/".runtime/PAUSE").exists():return True
        from supervision import sleeping
        if sleeping(work):return True
        for path in (work/".runtime/gpu-jobs").glob("*.json"):
            job=read(path,{})
            if alive(job.get("pid"),job.get("token")):return True
        process=getattr(session,"process",None)
        if process is not None and process.poll() is None:return True
        # Each CLI is its process-group leader. Its group can outlive it; asking
        # getpgid(dead_pid) would miss those experiments after the wrapper exits.
        from live_watchdog import group_has_work
        group=(process.pid if process is not None else
               self.states[name].get("session_failure_streak",{}).get("process_group"))
        if not group:return False
        try:return group_has_work(group,{group} if process is not None else set())
        except PermissionError:return True

    def _recovery_routes(self, name, routes=None):
        routes = self.provider_pool(name) if routes is None else routes
        return ','.join(sorted(provider.name for provider in routes))

    def _record_route_success(self, name, now):
        if self.probe:
            return
        state = self.states[name]
        if state.get('blocked_reason') in RECOVERY_HOLDS:
            return
        if state.get('auth_mode') == 'native':
            state['last_success'] = now
            state.pop('retry_streak', None)
            return
        relay = self.provider_relays.get(name)
        if relay is not None and relay.last_route:
            state['launch_route_id'] = relay.last_route
            state['launch_route_pool'] = self._recovery_routes(name, relay.pool)
        pool = state.get('launch_route_pool') or self._recovery_routes(name)
        state.update(last_success=now, last_success_routes=pool)
        for field in ('missing_session_routes', 'gemini_outage', 'session_failure_streak',
                      'retry_streak'):
            state.pop(field, None)
        if state.get('launch_route_id'):
            providers.succeeded(state, state['launch_route_id'], now)
        state.get('gemini_rotation', {}).pop('next_key', None)
        route_success.record(self.run, pool, now, 3600)

    def _maybe_recover_session(self,name,session,failure,*,configured=None):
        state = self.states[name]
        token = state.get('token') or failure.resume_token
        if self.probe or not token:
            return False
        now = time.time()
        progress = self._research_progress(state)
        gateway = failure.category == 'gateway_timeout'
        outage = state.get('provider_outage')
        if not gateway and (failure.category == 'provider_unavailable'
                            or provider_unavailable(failure.reason)
                            or (outage is None and provider_unavailable(state.get('last_error', '')))):
            outage = state['provider_outage'] = {'progress': progress}
        if not gateway and outage and progress <= outage['progress'] and failure.category != 'session_unavailable':
            state.pop('session_failure_streak', None)
            return False
        streak = state.get('session_failure_streak', {})
        if token != streak.get('token') or progress > streak.get('progress', 0):
            streak = dict(token=token, progress=progress, since=now, failures=0, routes=[], last_launch=None)
        if streak['last_launch'] != state['launches']:
            streak['failures'] += 1
            if state.get('launch_route_id'):
                streak['routes'] = sorted(set(streak['routes']) | {state['launch_route_id']})
            streak['last_launch'] = state['launches']
        if (group := getattr(getattr(session, 'process', None), 'pid', None)) is not None:
            streak['process_group'] = group
        state['session_failure_streak'] = streak
        if configured is None:
            configured = self.provider_pool(name)
        pool = self._recovery_routes(name, configured)
        confirmations = state.get('missing_session_routes', {})
        if confirmations.get('pool') != pool or confirmations.get('token') != token:
            confirmations = {}
        checked = set(confirmations.get('routes', []))
        selected = state.get('launch_route_id')
        if (session is not None and selected in {provider.name for provider in configured}
                and state.get('launch_route_pool') == pool and state.get('launch_resume_token') == token):
            if failure.category == 'session_unavailable':
                checked.add(selected)
            else:
                checked.discard(selected)
        if checked:
            state['missing_session_routes'] = dict(pool=pool, token=token, routes=sorted(checked))
        else:
            state.pop('missing_session_routes', None)
        confirmed_missing = bool(configured) and checked == {provider.name for provider in configured}
        elapsed = now - max(streak['since'], progress)
        enough = (streak['failures'] >= SESSION_RECOVERY_FAILURES
                  and elapsed >= SESSION_RECOVERY_IDLE_SECONDS and bool(configured)
                  and {provider.name for provider in configured} <= set(streak['routes']))
        if not gateway and self.worker(name)['kind'] == 'gemini' and streak['failures'] >= 2 and elapsed >= 3600:
            enough = enough or any(
                other != name and now - 3600 <= sibling.get('last_success', 0) <= now
                and sibling.get('last_success_routes') == pool for other, sibling in self.states.items()
            ) or route_success.recent_peer(self.run, pool, now, 3600)
        previous = state.get('session_recovery')
        if ((not enough and not confirmed_missing)
                or (previous and (progress <= previous['progress']
                                  or now - previous['at'] < SESSION_RECOVERY_COOLDOWN_SECONDS))):
            return False
        if self._session_recovery_protected(name,session):
            return False
        if self.worker(name)['kind'] == 'gemini':
            from gemini_failover import outage_idle
            if not outage_idle(self, name, state):
                return False
        directory=self.run/name/".runtime/session-recovery"/f"{int(now)}-launch-{state['launches']:06d}"
        # Save evidence before changing the token; native conversation stores,
        # credentials, research files, model and context budgets stay untouched.
        save(directory/"state.json",state)
        continuation=self.run/name/"CONTINUATION.md"
        if continuation.is_file():shutil.copyfile(continuation,directory/"CONTINUATION.md")
        record=dict(at=now,launch=state["launches"],progress=progress,previous_token=token,failures=streak["failures"],
                    routes=streak["routes"],archive=str(directory.relative_to(self.run/name)))
        save(directory/"recovery.json",record)
        state.update(token=None,resumes=0,route_count=0,next=now if confirmed_missing else now+60,status="retrying",pid=None,
                     session_recovery=record)
        state.pop("session_unavailable", None)
        for field in ("route_next", "route_trial", "route_failures", "route_policy", "worker_control", "fresh_session"):
            state.pop(field, None)
        state.pop("session_adoption", None)
        state.pop("retry_streak", None)
        state.pop("gemini_recovery_route",None)
        state.pop("gemini_rotation", None)
        state.pop("session_failure_streak", None)
        state.pop("missing_session_routes", None)
        self._endpoint_resume_counts[name]=0
        self.persist(name)
        reason = ('Saved conversation missing on every configured route' if confirmed_missing else
                  'Sustained failures with a healthy worker on the same routes')
        self.log(name, reason + '; archived the previous conversation and scheduled a fresh one.')
        return True
    def _gemini_has_live_work(self,name,session):
        """Check for work attached to the native process."""
        if self.pending_tools.get(name):return True
        runtime=self.run/name/".runtime"
        # live_cli itself has one permanent native CLI child. Only children
        # below that CLI count as tool work; its existence is not progress.
        native=read(runtime/"live_input.json",{})
        pid=session.process.pid
        cli_pids={pid}
        if alive(native.get("pid"),native.get("token")):
            try:
                if os.getpgid(native["pid"])==os.getpgid(pid):
                    pid=native["pid"]
                    cli_pids.add(pid)
            except ProcessLookupError:
                return False
        try:
            # Background shell jobs can be reparented while still sharing the
            # CLI process group. Recovery must not signal those experiments.
            group=os.getpgid(session.process.pid)
            for entry in Path("/proc").iterdir():
                if not entry.name.isdigit() or int(entry.name) in cli_pids:continue
                try:fields=(entry/"stat").read_text().rsplit(")",1)[1].split()
                except (FileNotFoundError,ProcessLookupError):continue
                if fields[0] not in {"Z","X"} and int(fields[2])==group:return True
            for task in Path(f"/proc/{pid}/task").iterdir():
                try: children=(task/"children").read_text().split()
                except FileNotFoundError: continue
                if any(pid_token(int(child)) for child in children):
                    return True
        except (FileNotFoundError,ProcessLookupError):
            pass
        except PermissionError:
            return True  # Cannot establish that interrupting the tool is safe.
        return False

    def _check_cli_job_transcript_idle_timeouts(self):
        self._check_provider_retry_stalls()
        adopted = {name: session for name, session in self.active_sessions.items()
                   if isinstance(session.process, AdoptedWrapper)}
        for name in adopted:
            self.active_sessions.pop(name)
        try:
            super()._check_cli_job_transcript_idle_timeouts()
        finally:
            self.active_sessions.update(adopted)
        # Keep Station's shared lifecycle unchanged; Gemini has its own native
        # stream and must also recover when it never emits a terminal result.
        limit=self.config.get("idle_seconds",1800)
        if limit<=0:return
        now=time.time()
        for name,session in list(self.active_sessions.items()):
            if (session.backend!="gemini" or session.transcript_idle_timeout_triggered
                    or isinstance(session.process, AdoptedWrapper)
                    or self.states[name].get("blocked_reason")==RESTRICTION_HOLD):
                continue
            if session.process.poll() is not None:continue
            try:size=Path(session.transcript_path).stat().st_size
            except FileNotFoundError:size=0
            if size!=session.last_transcript_size:
                session.last_transcript_size=size
                session.last_transcript_growth_timestamp=now
                continue
            idle=now-session.last_transcript_growth_timestamp
            if idle<limit:continue
            if self._gemini_has_live_work(name,session):
                session.last_transcript_growth_timestamp=now
                continue
            # A tool may start just as the idle threshold is crossed. Freeze
            # the CLI briefly and recheck before sending the recovery signal.
            try:os.killpg(session.process.pid,signal.SIGSTOP)
            except ProcessLookupError:continue
            try:
                try:new_size=Path(session.transcript_path).stat().st_size
                except FileNotFoundError:new_size=0
                if new_size!=size or self._gemini_has_live_work(name,session):
                    session.last_transcript_size=new_size
                    session.last_transcript_growth_timestamp=time.time()
                    continue
                reason=self._cli_job_idle_timeout_reason(name,session,int(idle),limit)
                session.transcript_idle_timeout_triggered=True
                session.transcript_idle_timeout_reason=reason
                self._on_cli_job_idle_timeout(name,session,reason)
                self._terminate_cli_job_process(session,force=False)
            finally:
                try:os.killpg(session.process.pid,signal.SIGCONT)
                except ProcessLookupError:pass

    def _check_provider_retry_stalls(self):
        """Retry chatter must not keep an otherwise idle request alive forever."""
        limit=self.config.get("idle_seconds",1800)
        if limit<=0:return
        now=time.time()
        from supervision import sleeping
        from controller_guard import reclaim_idle_clis
        for name,session in list(self.active_sessions.items()):
            state=self.states[name]
            if (isinstance(session.process, AdoptedWrapper)
                    or state.get("blocked_reason")==RESTRICTION_HOLD):continue
            if session.process.poll() is not None or session.transcript_idle_timeout_triggered:continue
            if not state.get("api_retries"):continue
            if now-max(state.get("started",now),self._research_progress(state))<limit:continue
            work=self.run/name
            if ((self.run/"STOP").exists() or (work/".runtime/PAUSE").exists() or sleeping(work)):continue
            # This fences native groups and checks their journals and descendants,
            # including detached Codex hosts, before reclaiming only idle CLIs.
            scope={**self.config,"workers":[self.worker(name)]}
            if session.backend=="claude":
                if not reclaim_idle_clis(self.run,scope,expected_process=(session.process.pid,state.get("pid_token"))):
                    continue
            elif not reclaim_idle_clis(self.run,scope):continue
            session.transcript_idle_timeout_triggered=True
            session.transcript_idle_timeout_reason="Provider retries without research progress exceeded the idle limit."
            if session.backend=="claude":
                session.claude_watchdog_sid=state.get("token")
            if state.get('auth_mode') == 'native':
                self.log(name, 'CLI retry notices continued without research progress. Resuming the saved native conversation.')
                continue
            if session.backend=="gemini":
                state["gemini_recovery_route"]=state.get("launch_route_id")
                self.persist(name)
            self.log(name,"Provider retry notices continued without research progress; resuming the saved conversation through the normal provider rotation.")

    def _cli_job_idle_timeout_reason(self,name,session,idle,limit):
        return f"No transcript growth for {idle}s (limit {limit}s)."
    def _on_cli_job_idle_timeout(self,name,session,reason,*_):
        state = self.states[name]
        state["kill_after"]=time.time()+10
        if session.backend=="gemini" and state.get('auth_mode') != 'native':
            state["gemini_recovery_route"]=state.get("launch_route_id")
            self.persist(name)
            self.log(name,"Gemini stream stalled without live tool/experiment work; rotating provider and resuming the same conversation.")
        else:
            self.log(name,"Transcript idle timeout; recovering the session.")
    def _after_cli_job_watchdogs(self):
        # Graceful termination above gets a bounded cleanup period. Claude's
        # native retry/wait behavior remains managed by the shared lifecycle.
        for name,session in self.active_sessions.items():
            if (isinstance(session.process, AdoptedWrapper)
                    or self.states[name].get("blocked_reason")==RESTRICTION_HOLD):continue
            deadline=self.states[name].get("kill_after")
            if deadline and time.time()>=deadline and session.process.poll() is None:
                self._terminate_cli_job_process(session,force=True)
    def _on_cli_job_started(self,name,session,decision):
        for key in ("response_step","response_text","response_done","response_truncated"):
            self.states[name].pop(key,None)
        self.pending_tools[name]=set()
        self.states[name].pop("kill_after",None)
        self.states[name].pop("provider_interrupt",None)
        self.states[name].pop("session_unavailable",None)
        self.states[name]["api_retries"]=0
        self.persist(name)
    def _before_cli_job_poll(self):
        for name,session in self.active_sessions.items():
            adopted_wrapper = isinstance(getattr(session, 'process', None), AdoptedWrapper)
            path=Path(session.transcript_path);offset=self.log_offsets.get(str(path),0)
            if not path.exists():continue
            state=self.states[name];changed=False
            with path.open() as f:
                f.seek(offset)
                while True:
                    offset=f.tell();line=f.readline()
                    if not line or not line.endswith("\n"):break
                    self.log_offsets[str(path)]=f.tell()
                    try:e=json.loads(line)
                    except ValueError:continue
                    if not isinstance(e,dict):continue
                    self._record_pending_tools(name,e,session.backend)
                    now=time.time()
                    if adopted_wrapper:
                        stamp = e.get('_rstation_observed_at')
                        now = stamp if type(stamp) in (int, float) else state.get('last_stream_event', state.get('started', 0))
                    state["last_stream_event"]=now;changed=True
                    token=e.get("thread_id") if e.get("type")=="thread.started" else e.get("session_id")
                    if session.backend == "gemini":
                        from gemini_failover import conversation_ids
                        identities = conversation_ids(e)
                        saved = state.get('token')
                        if (len(identities) > 1 or (saved and identities - {saved})
                                or e.get('type') == 'rstation.native_identity_conflict'):
                            session.gemini_identity_conflict = True
                            state.update(status='blocked', blocked_reason='session_identity_conflict')
                            self.persist(name)
                            self._publish_recovery_alert(name)
                            continue
                        token = next(iter(identities), None)
                        self._record_gemini_event(name,e,now)
                    if (adopted_wrapper or state.get('auth_mode') == 'native' and state.get('token')) and token and token != state.get('token'):
                        session.gemini_identity_conflict = True
                        state.update(status='blocked', blocked_reason='session_identity_conflict')
                        self.persist(name)
                        self._publish_recovery_alert(name)
                        continue
                    if state.get('fresh_session'):
                        if bind_fresh_session(state,session.session_id,e):
                            self.persist(name)
                            sync_directory(self.run/name/'.runtime')
                    elif token:
                        state["token"]=token
                    if state.get('auth_mode') == 'native' and not state.get('native_model') and token:
                        if model := native_auth.reported_model(session.backend, e):
                            state['native_model'] = model
                    if e.get('type') == 'rstation.turn_succeeded' and not state.get('blocked_reason'):
                        self._record_route_success(name, now)
                    # Record native retries without treating them as research
                    # progress or interrupting the CLI's own recovery cycle.
                    codex_retry=session.backend=="codex" and e.get("type")=="error"
                    claude_retry=session.backend=="claude" and e.get("type")=="system" and e.get("subtype")=="api_retry"
                    if codex_retry or claude_retry:
                        state["api_retries"]=state.get("api_retries",0)+1
                        state["last_error"]=("Codex stream retry" if codex_retry else
                                             "Claude API retry, HTTP "+str(e.get("error_status","unknown")))
                    elif (e.get("type") in {"item.started","item.completed","turn.completed"} or
                          (e.get("type")=="assistant" and not e.get("error") and not e.get("isApiErrorMessage"))):
                        state["api_retries"]=0
                    item=e.get("item",{})
                    if e.get("type")=="item.completed":
                        text=item.get("text") or item.get("command") or ""
                        if item.get("type") in {"agent_message","reasoning"}:
                            state["last_response"]=now
                            state["last_response_excerpt"]=text[-400:]
                        if item.get("type")=="command_execution":
                            state["last_tool_completed"]=now
                        if text:self.log(name,text[-4000:])
                    if e.get("type")=="assistant" and not e.get("error") and not e.get("isApiErrorMessage"):
                        parts=claude_content(e)
                        if parts:state["last_response"]=now
                        for part in parts:
                            if part.get("type")=="text" and isinstance(part.get("text"),str):
                                state["last_response_excerpt"]=part["text"][-400:]
                                self.log(name,part["text"][-4000:])
                    if e.get("type")=="user" and any(p.get("type")=="tool_result" for p in claude_content(e)):
                        state["last_tool_completed"]=now
            if changed:
                if adopted_wrapper:
                    state['transcript_cursor'] = dict(launch=session.session_id,
                        offset=self.log_offsets[str(path)], pending_tools=list(self.pending_tools[name]),
                        identity_conflict=getattr(session, 'gemini_identity_conflict', False))
                self.persist(name)
    def _retry_legacy_hold(self, name, *, finished=False):
        state = self.states[name]
        reason = state.get('blocked_reason')
        kind = self.worker(name)['kind']
        if not reason and not state.get('worker_control_hold'):
            return
        if state.get('worker_control_hold'):
            return
        if reason == RESTRICTION_HOLD:
            return
        if reason == 'session_identity_conflict':
            return
        if kind == 'gemini' and reason in ('model_refusal', 'gemini_unclassified_failure',
                                           'session_unavailable', 'gemini_context_limit',
                                           'gemini_compaction_failed', 'worker_control_failed'):
            from gemini_failover import failure_hold, journal_identity_conflict, latest_launch, native_result, block
            # A deadline on an old hold identifies the former timed retry policy.
            # Current native holds carry no such deadline.
            deadline = state.get('next', 0)
            if not 0 < deadline <= time.time() or not state.get('token') or state.get('fresh_session'):
                return
            rotation = state.get('gemini_rotation', {})
            if (reason == 'gemini_unclassified_failure' and rotation.get('launch') is not None
                    and rotation['launch'] != state.get('launches')):
                # A pre-start claim gap belongs to the authenticated repair path.
                return
            launch = latest_launch(self, name)
            confirmed = failure_hold(native_result(launch), state['token'])
            if journal_identity_conflict(launch.transcript_path, state['token']):
                confirmed = 'session_identity_conflict'
            if confirmed:
                block(self, name, confirmed)
                return
            if state.get('last_failure_category') == 'model_refusal':
                return
        elif reason == 'model_refusal':
            return
        if not finished and name in self.active_sessions:
            return
        from worker_control import has_jobs, prior_session_only
        runtime = self.run / name / '.runtime'
        if not finished and not fresh_process_absent(runtime, state):
            return
        if reason == 'fresh_session_unconfirmed' and (
                not prior_session_only(runtime, state) or has_jobs(runtime.parent)):
            return
        control = state.get('worker_control_hold') or state.get('worker_control', {})
        if control.get('session_id') not in (None, state.get('token')):
            state.update(status='blocked', blocked_reason='session_identity_conflict')
            self.persist(name)
            self._publish_recovery_alert(name)
            return
        if state.get('fresh_session', {}).get('phase') == 'unconfirmed':
            state.pop('fresh_session', None)
            state.pop('worker_control', None)
        adoption = state.get('session_adoption', {})
        if adoption.get('status') in ('failed', 'interrupted', 'running'):
            adoption['status'] = 'pending'
        for field in ('blocked_reason', 'last_failure_category', 'worker_control_hold', 'session_unavailable'):
            state.pop(field, None)
        state.update(status='retrying', next=0, resumes=0)
        if kind == 'gemini':
            rotation = state.setdefault('gemini_rotation', {})
            rotation.pop('scheduled_launch', None)
            rotation['await_idle'] = True
        self.persist(name)

    def _publish_recovery_alert(self, name):
        from gemini_outage import publish
        try:
            publish(self, name)
        except OSError:
            pass

    def _after_cli_job_poll(self):
        if self.probe:
            return
        for name in self.states:
            self._retry_legacy_hold(name)
        now = time.monotonic()
        if now >= getattr(self, '_next_gemini_alert_check', 0):
            self._next_gemini_alert_check = now + 30
            for name in self.states:
                self._publish_recovery_alert(name)

    def _hold_gemini_restriction(self, name, *, exited=False):
        state = self.states[name]
        state.update(status="blocked", blocked_reason=RESTRICTION_HOLD,
                     last_failure_category=RESTRICTION_HOLD, last_error=RESTRICTION_DETAIL)
        state.pop("kill_after", None)
        if exited:
            state.update(pid=None, next=0)
        self.persist(name)

    def _record_gemini_event(self,name,event,now):
        state=self.states[name]
        step=event.get("step_update",{})
        kind=step.get("step_type")
        result=event.get("result",{}) if event.get("event")=="result" else {}
        if kind=="user_input":
            for key in ("response_step","response_text","response_done","response_truncated"):
                state.pop(key,None)
        if state.get("blocked_reason")==RESTRICTION_HOLD and kind!="tool":
            return
        if kind=="error_message":
            state["api_retries"]=state.get("api_retries",0)+1
            state["last_error"]="Gemini native error; waiting for provider recovery."
        if kind=="agent_response":
            index=step.get("step_index")
            if state.get("response_step")!=index:
                state.update(response_step=index,response_text="",response_done=False,response_truncated=False)
            if state.get("response_done") and index is not None:
                return
            text=state.get("response_text","")+step.get("text_delta","")
            if len(text)>4000:state["response_truncated"]=True
            state["response_text"]=text[-4000:]
            done=step.get("state")=="DONE"
            state["response_done"]=done
            if not state.get("response_truncated") and provider_account_error(text) and done:
                self._hold_gemini_restriction(name)
                return
            if not done and not state.get("response_truncated") and possible_restriction_response(text):
                return
            usage=step.get("usage",{})
            if text.strip() or (done and usage.get("output_tokens",0)>usage.get("thinking_tokens",0)):
                state["last_response"]=now
                state["api_retries"]=0
                if text.strip():
                    state["last_response_excerpt"]=text[-400:]
                    if done:self.log(name,text[-4000:])
        if kind=="tool" and step.get("state")=="DONE":
            state["last_tool_completed"]=now
            state["api_retries"]=0
            info=step.get("tool_info",{})
            self.log(name,step.get("tool_name","tool")+" "+json.dumps(info,ensure_ascii=False)[-4000:])
        if event.get("event")=="result" and (
                provider_account_error(result.get("response")) or
                not state.get("response_truncated") and provider_account_error(state.get("response_text"))):
            self._hold_gemini_restriction(name)
            return
        if event.get("event")=="result":
            if result.get("status")=="SUCCESS" and result.get("response"):
                state["last_response"]=now
                state["api_retries"]=0
                state["last_response_excerpt"]=result["response"][-400:]
                self.log(name,result["response"][-4000:])
            elif result.get("status")!="SUCCESS":
                state["last_error"]="Antigravity turn ended: "+str(result.get("status","unknown"))

        if state.get("blocked_reason") != RESTRICTION_HOLD:
            from gemini_failover import event_evidence
            event_evidence(state, event, now)

    @classmethod
    def _transcript_has_normal_progress(cls,path):
        for event in cls._read_transcript_events(path):
            step=event.get("step_update",{})
            if step.get("step_type")=="tool" and step.get("state")=="DONE":return True
        return super()._transcript_has_normal_progress(path)

    def pause_worker(self,name):
        session=self.active_sessions.pop(name,None)
        if session:
            self._finish_interrupted_cli(name,session)
        self.states[name].update(pid=None,status="paused")
        self.persist(name)

    def check_storage(self):
        if time.time()-self.last_storage<600:return
        self.last_storage=time.time()
        from common import storage_budget
        current=read(self.run/"run.json",self.config)
        for w in self.config["workers"]:
            budget=storage_budget(current,w)
            work=self.run/w["name"];size=workspace_bytes(work)
            from gemini_failed_claim import preserve_state_snapshot
            state = self.states[w["name"]]
            if not preserve_state_snapshot(work / '.runtime', state):
                state["workspace_bytes"] = size
                self.persist(w["name"])
            text=f"Workspace use: {size/1e9:.2f} GB / {budget:g} GB advisory budget.\n"
            if size>budget*1e9*.9:
                text+="Approaching or exceeding your budget: remove disposable files while preserving research results.\n"
                self.log(w["name"],text.strip())
            (work/"STORAGE_USAGE.txt").write_text(text)
    def close(self):
        for name,session in list(self.active_sessions.items()):
            self._finish_interrupted_cli(name,session)
            self.states[name].update(pid=None,status="stopped");self.persist(name)
        self.active_sessions.clear()
        for relay in self.provider_relays.values():
            relay.__exit__(None, None, None)
        self.provider_relays.clear()
        for router in [*self.routers.values(), *getattr(self,"_provider_retired_routers",[])]:router.__exit__(None,None,None)

    def _finish_interrupted_cli(self,name,session):
        self._abort_cli_job_process(session)
        self._close_cli_job_session_handles(session)
        state=self.states[name]
        if state.get('fresh_session'):
            recover_fresh_session(self.run/name/'.runtime',state)
            self._block_model_refusal(name,self._classify_cli_job_failure(name,session))
        else:
            token=self._get_cli_job_backend(session.backend).extract_resume_token(session.transcript_path)
            if token:state['token']=token
