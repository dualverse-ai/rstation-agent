'use strict';
const $=id=>document.getElementById(id);
let snapshot=null,selected=null;
let routeClock=null,routeExpiryTimer;
const routeNowCells=[];
const names={working:'Working',transient_error:'Transient error',needs_attention:'Needs attention',intentional:'Retired'};
const tones={working:'working',transient_error:'degraded',needs_attention:'down',intentional:'intentional'};
function countsFor(rows){const c={working:0,transient_error:0,needs_attention:0,intentional:0};for(const w of rows)c[w.health]++;return c;}
function matchingRows(){const term=$('filter').value.toLowerCase();return snapshot.workers.filter(w=>[w.problem,w.worker,w.run,w.model,w.host,w.handle].join(' ').toLowerCase().includes(term));}
const states={running:'Running',continuing:'Continuing',waiting:'Waiting',retrying:'Retrying',blocked:'Blocked',paused:'Paused',stopped:'Stopped',starting:'Starting',sleeping:'Waiting',not_started:'Not started',unknown:'Unknown'};
function setTheme(theme){document.documentElement.dataset.theme=theme;$('theme-toggle').textContent=theme==='dark'?'Light':'Dark';$('theme-toggle').setAttribute('aria-label','Switch to '+(theme==='dark'?'light':'dark')+' theme');try{localStorage.setItem('agent-pool-theme',theme);}catch{}}
try{setTheme(localStorage.getItem('agent-pool-theme')||'dark');}catch{setTheme('dark');}
$('theme-toggle').addEventListener('click',()=>setTheme(document.documentElement.dataset.theme==='dark'?'light':'dark'));
function node(tag,text,cls){const e=document.createElement(tag);if(text!==undefined)e.textContent=text;if(cls)e.className=cls;return e;}
function age(ts,now=snapshot.now){if(!ts)return 'Unknown';const n=Math.max(0,now-ts);return n<60?'<1 m':n<3600?Math.floor(n/60)+' m':n<86400?(n/3600).toFixed(1)+' h':Math.floor(n/86400)+' d';}
function timeCell(ts){const td=node('td',age(ts));if(ts)td.title=new Date(ts*1000).toLocaleString();return td;}
function cell(tr,text,sub){const td=node('td',text??'Unknown');if(sub)td.append(node('small',sub));tr.append(td);return td;}
function errorText(error){return error?.category?[error.http_status,error.category.replaceAll('_',' ')].filter(Boolean).join(' · '):null;}
function commandProgress(w){
 const progress=w.foreground_command_progress;
 if(!progress)return null;
 if(progress.state==='unknown')return 'Foreground command progress unknown'+(Number.isInteger(progress.owned_job_step)?' · Owned GPU job observed at step '+progress.owned_job_step:'');
 if(progress.state==='frozen')return 'Foreground command frozen at step '+progress.step+' · last verified advance '+new Date(progress.at*1000).toISOString();
 return 'Foreground command at step '+progress.step+(progress.at?' · last advance '+age(progress.at)+' ago':' · advancement unverified');
}
function why(w){return [w.health_reason,commandProgress(w),w.gemini_exhausted?'All enabled Gemini routes attempted · retrying after cooldown':null,['blocked','retrying'].includes(w.state)?errorText(w.error):null].filter(Boolean).join(' · ');}
const workerCollator=new Intl.Collator(undefined,{numeric:true,sensitivity:'base'});
const workerHealthOrder=['needs_attention','transient_error','working','intentional'];
const workerSortKeys=[
 w=>workerHealthOrder.indexOf(w.health),
 w=>w.problem?.replaceAll('_',' '),
 w=>w.handle||w.worker,
 w=>w.model,
 w=>Number.isFinite(w.last_response)&&w.last_response>0&&w.last_response<=snapshot.now?snapshot.now-w.last_response:null,
 why
];
const workerTables=new Map();
function compareWorkerKeys(left,right,direction){
 const leftMissing=left==null||left==='',rightMissing=right==null||right==='';
 if(leftMissing||rightMissing)return Number(leftMissing)-Number(rightMissing);
 return direction*(typeof left==='number'?left-right:workerCollator.compare(left,right));
}
function renderWorkerTable(id,rows,renderRow){
 const table=workerTables.get(id);
 if(rows){table.rows=rows;table.renderRow=renderRow;}
 const key=workerSortKeys[table.column];
 const ordered=key?[...table.rows].sort((a,b)=>compareWorkerKeys(key(a),key(b),table.direction)):table.rows;
 $(id).replaceChildren(...ordered.map(table.renderRow));
}
for(const id of ['workers','retired-workers']){
 const table={rows:[],renderRow:()=>null,column:-1,direction:1};
 workerTables.set(id,table);
 const headers=Array.from($(id).parentElement?.tHead?.rows?.[0]?.cells??[]);
 headers.forEach((header,column)=>{
  const button=node('button',header.textContent,'worker-sort');
  button.type='button';
  header.scope='col';
  header.replaceChildren(button);
  button.addEventListener('click',()=>{
   table.direction=table.column===column?-table.direction:1;
   table.column=column;
   for(const item of headers)item.removeAttribute('aria-sort');
   header.setAttribute('aria-sort',table.direction===1?'ascending':'descending');
   renderWorkerTable(id);
  });
 });
}
function openDetail(id){selected=id;detail();if(!$('detail').open)$('detail').showModal();}
function renderSummary(rows){
 const labels={responding:'Responding',no_recent_response:'No recent response',unknown:'Unknown',inactive:'No active workers'};
 $('families').replaceChildren(...(snapshot.families||[]).map(f=>{
  const c=countsFor(rows.filter(w=>w.family===f.family));const active=c.working+c.transient_error+c.needs_attention;
  const tone=c.needs_attention?'down':c.transient_error?'degraded':active?'working':'intentional';
  const tile=node('article',undefined,'family-tile '+tone);tile.dataset.family=f.family;
  const top=node('div',undefined,'family-top');top.append(node('h3',f.family[0].toUpperCase()+f.family.slice(1)),node('span',labels[f.status],'badge '+(f.status==='responding'?'working':'unknown')));
  const nums=node('div',undefined,'family-numbers');for(const status of ['working','transient_error','needs_attention']){const v=node('div',undefined,tones[status]);v.dataset.status=status;v.append(node('strong',c[status]),node('span',names[status].toLowerCase()));nums.append(v);}
  tile.append(top,nums,node('p',active+' active · '+c.intentional+' retired in this view','muted'),node('p','Provider last response '+(f.last_response?age(f.last_response)+' ago':'unknown'),'muted'));return tile;
 }));
}
const keyLabels={working:'Responding',errors:'Provider failed',untried:'Untried',attempting:'Attempt in progress',interrupted:'Interrupted',last_success:'Last attempt succeeded',disabled:'Disabled',mixed:'Mixed results',unknown:'Unknown'};
const keyTones={working:'working',errors:'down',untried:'intentional',attempting:'degraded',interrupted:'degraded',last_success:'intentional',disabled:'intentional',mixed:'degraded',unknown:'unknown'};
function workerStatus(rows,keys){
 const active=rows.filter(w=>!w.intentional_stop&&w.health!=='intentional');
 const fresh=active.filter(w=>snapshot.now>=w.sampled_at&&snapshot.now-w.sampled_at<=300
  && !snapshot.hosts.some(h=>h.host===w.host&&(h.stale||h.error==='collection_failed'
   ||(h.error&&h.sampled_at!==w.sampled_at))));
 const running=fresh.filter(w=>w.state==='running'||w.state==='continuing').length;
 const assigned=fresh.filter(w=>['running','continuing','retrying'].includes(w.state));
 const assignments=new Map();
 for(const w of assigned){
  const key=keys.find(k=>k.id===w.provider_key_id);
  if(!key)continue;
  assignments.set(key,(assignments.get(key)||0)+1);
 }
 const state=active.length===0?'No active workers':running===active.length
  ?(running===1?'1 worker running':'All '+running+' workers running')
  :running+' of '+active.length+' workers running';
 return [state,...Array.from(assignments,([key,count])=>count+' '+(count===1?'worker':'workers')+' on '+(providerName(key)||routeEndpoint(key)))].join(' · ');
}
const namedRoute=id=>id?.match(/^named:(gemini|claude|codex):([A-Za-z0-9_]{1,40})$/);
const providerLabel=name=>name.replace(/([a-z0-9])_(?=[a-z0-9])/gi,'$1 ');
function providerName(key){
 const named=namedRoute(key.id);
 if(named)return named[2]===key.display_name?providerLabel(named[2]):null;
 const name=key.display_name;
 return typeof name==='string'&&[...name].length<=100
  &&name===name.toLowerCase()&&name===name.normalize('NFC')
  &&!/[^\p{L}\p{Nd}_]/u.test(name)&&/^[a-z0-9]+(?:_[\p{L}\p{Nd}]+){2,}$/u.test(name)?name:null;
}
function routeEndpoint(key){
 return key.endpoint||('Endpoint unidentified'+(namedRoute(key.id)?'':' · '+key.id.slice(0,8)));
}
function compareRoutes(a,b,legacyPriority){
 const aNamed=!!namedRoute(a.id),bNamed=!!namedRoute(b.id);
 if(aNamed!==bNamed)return aNamed?-1:1;
 if(aNamed){
  const priority=k=>k.enabled===true?0:k.enabled===false?2:1;
  return priority(a)-priority(b)||(a.order??Number.MAX_SAFE_INTEGER)-(b.order??Number.MAX_SAFE_INTEGER);
 }
 return legacyPriority(a)-legacyPriority(b)||routeEndpoint(a).localeCompare(routeEndpoint(b))||a.id.localeCompare(b.id);
}
// Success-rate shading from the page theme: --bad at 0%, --warn at 50%, --good at 100%.
function rateColor(rate){
 const r=Math.max(0,Math.min(1,rate));
 if(r<=.5)return 'color-mix(in oklab, var(--warn) '+Math.round(r*200)+'%, var(--bad))';
 return 'color-mix(in oklab, var(--good) '+Math.round((r-.5)*200)+'%, var(--warn))';
}
function routeHistory(key){
 const strip=node('div',undefined,'key-history');
 const firstSlice=Math.floor((routeClock?.at??snapshot.now)/300)-17;
 for(let i=0;i<18;i++){
  const [ok,total]=key.history_counts?.[i]??[0,0];
  const box=node('span',undefined,'cell');
  const at=(firstSlice+i)*300;
  box.title=new Date(at*1000).toLocaleString()+' · '+(total?ok+' of '+total+' turns ok':'no turns');
  if(key.enabled!==false&&total>=3)box.style.backgroundColor=rateColor(ok/total);
  strip.append(box);
 }
 return strip;
}
const routeNowStyles={working:['Working','working'],errors:['Failing','down'],mixed:['Mixed','degraded'],
 unknown:['Unknown','intentional'],disabled:['Disabled','intentional']};
function renderRouteNow(){
 clearTimeout(routeExpiryTimer);
 // Advance from the server clock even when the next snapshot is late or unavailable.
 const now=routeClock ? routeClock.at+Math.max(0,Date.now()-routeClock.receivedAt)/1000 : snapshot.now;
 let nextExpiry=Infinity;
 for(const {td,badge,key} of routeNowCells){
  const outcome=key.latest_outcome;
  const disabled=key.enabled===false;
  const fresh=!disabled&&outcome&&outcome.at<=now&&now<=outcome.expires_at;
  const [label,tone]=routeNowStyles[disabled?'disabled':fresh?outcome.status:'unknown'];
  const evidence=fresh ? 'Last route outcome '+age(outcome.at,now)+' ago' : disabled ? '' : 'No route outcome in the last 10 minutes';
  badge.textContent=label;
  badge.className='badge '+tone;
  badge.title=['Now',label,evidence].filter(Boolean).join(' · ');
  td.setAttribute('aria-label',badge.title);
  if(fresh)nextExpiry=Math.min(nextExpiry,outcome.expires_at);
 }
 if(nextExpiry<Infinity){
  const delay=Math.floor((nextExpiry-now)*1000)+1;
  routeExpiryTimer=setTimeout(renderRouteNow,Math.min(30000,delay));
 }
}
const quotaClock = new Intl.DateTimeFormat(undefined, {dateStyle:'medium', timeStyle:'medium'});
function renderOAuthAccounts(accounts){
 $('oauth-panel').hidden = !accounts.length;
 const pct = value => value == null ? 'Unknown' : value + '%';
 const time = value => Number.isFinite(Date.parse(value)) ? quotaClock.format(new Date(value)) : 'Unknown';
 $('oauth-accounts').replaceChildren(...accounts.map(account => {
  const tr = node('tr'), weekly = account.weekly_remaining_pct, buffer = account.projected_buffer_pct;
  const tags = [account.active ? 'Active' : '', account.standby ? 'Standby' : '', account.auto_rotate === false ? 'Wait for reset' : ''].filter(Boolean);
  cell(tr, account.label, tags.length ? tags.join(' · ') : null);
  cell(tr, account.assigned || '—');
  const staleTone = account.error ? (weekly == null ? 'down' : 'degraded') : '';
  const threshold = Number.isFinite(account.alert_threshold_pct) ? account.alert_threshold_pct : 3;
  const rotatedAway = !!account.rotated_to && !account.rotation_error;
  const lowQuota = !account.error && !account.standby && account.auto_rotate !== false && !rotatedAway && weekly != null && weekly < threshold;
  const tone = account.rotation_error ? 'down' : staleTone || (weekly == null ? 'unknown' : lowQuota ? 'down' : weekly >= 20 ? 'working' : 'degraded');
  const weeklyBadge = node('span', pct(weekly), 'badge '+tone);
  if(lowQuota || account.rotation_error)weeklyBadge.setAttribute('aria-label', account.rotation_error ? 'Rotation alert: '+account.rotation_error : 'Low weekly quota: '+pct(weekly)+' remaining, below '+threshold+'% threshold');
  cell(tr, '').append(weeklyBadge);
  cell(tr, (account.weekly_reset_estimated ? '≈ ' : '') + time(account.weekly_reset_at));
  if(buffer == null){
   cell(tr, account.weekly_reset_at && !account.error ? 'Too early' : '—');
  }else{
   const hours = account.hours_to_empty;
   const label = buffer < 0
    ? (hours != null && hours <= 0 ? 'Exhausted' : `Runs out in ${hours}h`)
    : `+${buffer}% buffer`;
   const projectionTone = staleTone || (buffer < 0 ? 'down' : buffer < 20 ? 'degraded' : 'working');
   cell(tr, '').append(node('span', label, 'badge '+projectionTone));
  }
  cell(tr, pct(account.five_hour_remaining_pct));
  const note = account.rotation_error || (account.rotated_to ? 'Rotated → ' + account.rotated_to : account.error && weekly != null ? 'Stale · ' + account.error : account.error);
  cell(tr, time(account.checked_at), note);
  return tr;
 }));
}

function render(){if(!snapshot)return;
 const poolLink=$('gpu-pool-link');
 if(poolLink){poolLink.hidden=!snapshot.gpu_pool_url;if(snapshot.gpu_pool_url)poolLink.href=snapshot.gpu_pool_url;}
 $('updated').textContent='Updated '+new Date(snapshot.now*1000).toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'});
 const stale=snapshot.hosts.filter(h=>h.stale||h.error);$('banner').textContent=!snapshot.hosts.length?'Waiting for the first host collection.':stale.length?'Collection needs attention: '+stale.map(h=>h.host+(h.stale?' · stale':' · incomplete')).join(', '):'';
 const matched=matchingRows(),counts=countsFor(matched),active=matched.filter(w=>w.health!=='intentional'),retired=matched.filter(w=>w.health==='intentional');
 $('counts').replaceChildren(...['working','transient_error','needs_attention'].map(status=>{const d=node('div',undefined,'count '+tones[status]);d.dataset.status=status;d.append(node('strong',counts[status]),node('span',names[status].toLowerCase()));return d;}),node('p',active.length+' active = '+counts.working+' green + '+counts.transient_error+' yellow + '+counts.needs_attention+' red','muted'));
 renderSummary(matched);
 $('retired-label').textContent='Show retired ('+retired.length+')';
 $('workers-title').textContent='Active workers ('+active.length+')';
 $('retired-title').textContent='Retired workers ('+retired.length+')';
 $('retired-panel').hidden=!$('show-paused').checked;
$('key-count').textContent=(snapshot.provider_keys||[]).length+' routes'+(snapshot.key_identity_unknown?' · '+snapshot.key_identity_unknown+' worker connections unidentified':'');
const keyRows=[];
routeNowCells.length=0;
const renderedKeys=new Set();
for(const family of ['gemini','claude','codex']){
 const priority=k=>Math.min(...k.names.filter(n=>n.toLowerCase().startsWith(family+' ')).map(n=>/ primary$/.test(n)?0:Number(n.match(/ backup (\d+)$/)?.[1]??999)),999);
 const keys=(snapshot.provider_keys||[]).filter(k=>k.families.includes(family)).sort((a,b)=>compareRoutes(a,b,priority));if(!keys.length)continue;
 const heading=node('tr',undefined,'key-group');heading.dataset.family=family;const title=node('th',family[0].toUpperCase()+family.slice(1)+' · '+keys.length+' routes');title.colSpan=7;title.scope='colgroup';title.append(node('div',workerStatus(snapshot.workers.filter(w=>w.family===family),keys),'muted'));heading.append(title);keyRows.push(heading);
 for(const k of keys){
  if(renderedKeys.has(k.id))continue;
  renderedKeys.add(k.id);
  const tr=node('tr');
  tr.dataset.route=k.id;
  const displayName=providerName(k);
  const name=cell(tr,displayName||(k.name_status==='conflict'?'Name conflict':'Name unavailable'),
   (k.models.length?k.models.join(', '):k.families.join(', '))+' · '+k.hosts.join(', '));
  name.title=displayName?k.display_name:'';
  cell(tr,routeEndpoint(k));
  const status=cell(tr,'');
  status.append(node('span',keyLabels[k.status],'badge '+keyTones[k.status]));
  if(namedRoute(k.id)){
   const configuration=k.stale?'Inventory stale':k.available===false?'Configuration unavailable':
    k.enabled===false&&k.status!=='disabled'?'Disabled in configuration':null;
   if(configuration)status.append(node('small',configuration));
   if(k.partial&&!k.stale)status.append(node('small','Partial inventory coverage'));
  }
  const modelStatuses=Object.entries(k.model_status||{});
  for(const [model,task] of modelStatuses){
   const outcome=node('small',model+' · '+(keyLabels[task.status]||task.status)
    +(task.http_status?' · HTTP '+task.http_status:'')+(task.at?' · '+age(task.at)+' ago':''));
   if(task.at)outcome.title=new Date(task.at*1000).toLocaleString();
   status.append(outcome);
  }
  if(!modelStatuses.length&&k.errors.length){
   status.append(node('small',k.errors.map(e=>/^\d+$/.test(e)?'HTTP '+e:e).join(', ')));
  }
  tr.append(timeCell(k.last_response));
  cell(tr,k.workers);
  cell(tr,'').append(routeHistory(k));
  const td=node('td',undefined,'key-now');
  const badge=node('span');
  td.append(badge);
  tr.append(td);
  routeNowCells.push({td,badge,key:k});
  keyRows.push(tr);
 }
}
$('keys').replaceChildren(...keyRows);
renderRouteNow();
$('keys-empty').hidden=!!snapshot.provider_keys?.length;
renderOAuthAccounts(snapshot.oauth_accounts || []);
function workerRow(w){const tr=node('tr');tr.dataset.id=w.id;tr.addEventListener('click',()=>openDetail(w.id));const h=cell(tr,'');const badge=node('span',names[w.health],'badge '+tones[w.health]);badge.title=w.health_reason;h.append(badge,node('small',states[w.state]||'Unknown'));
 const overdue=w.retry_overdue_minutes;
 if(Number.isInteger(overdue)){
  const note=node('small');
  note.append(node('span','retry overdue '+overdue+' min','badge '+(overdue>60?'down':'degraded')));
  h.append(note);
 }
 cell(tr,(w.problem||'Unknown').replaceAll('_',' '));const id=cell(tr,'');const b=node('button',w.handle||w.worker,'worker-link');b.title=w.run+'/'+w.worker;id.append(b,node('small',w.worker));
 const provider=namedRoute(w.provider_key_id)?.[2];
 const route=cell(tr,w.model,w.host+' · route '+(w.route??'?')+(provider?' · '+providerLabel(provider):''));
 if(provider)route.title=provider;
 tr.append(timeCell(w.last_response));cell(tr,why(w));return tr;}
renderWorkerTable('workers',active,workerRow);renderWorkerTable('retired-workers',retired,workerRow);$('empty').hidden=active.length!==0;if(selected&&$('detail').open)detail();}
function detail(){const w=snapshot.workers.find(x=>x.id===selected);if(!w)return;const d=$('detail');const top=node('div',undefined,'detail-top'),title=node('div');const h=node('h2',w.handle||w.worker);h.id='detail-title';title.append(h,node('p',w.run+'/'+w.worker,'muted'));
const provider=namedRoute(w.provider_key_id)?.[2];
if(provider){
 const launch=node('p','Launch provider · '+providerLabel(provider),'muted');
 launch.title=provider;title.append(launch);
}
const close=node('button','Close','button');close.type='button';close.addEventListener('click',()=>d.close());top.append(title,close);d.replaceChildren(top,node('p',why(w),'muted'));
const freezeDue=w.foreground_command_progress?.freeze_due_at;
if(w.foreground_command_progress?.state==='observed'&&freezeDue)d.append(node('p','One-hour freeze threshold · '+new Date(freezeDue*1000).toISOString()+' if the counter stays unchanged and verified','muted'));
if(w.direct_supervision||w.direct_history){
 const labels={native_tool_completion:'Completed native tool',native_command_start:'Verified command start',direct_owner_observed:'First direct-owner observation'};
 if(w.attention_basis&&labels[w.attention_basis])d.append(node('p','Direct activity · '+labels[w.attention_basis]+' · '+age(w.attention_since)+' ago','muted'));
 if(w.managed_history_last_response)d.append(node('p','Prior managed response · '+age(w.managed_history_last_response)+' ago','muted'));
}
if(w.gemini_enabled?.length){
 const routes=node('div',undefined,'detail-grid');
 const outcomes=w.gemini_model_observations?.[w.model]||{};
 for(const [i,id] of w.gemini_enabled.entries()){
  const key=(snapshot.provider_keys||[]).find(k=>k.id===id);
  const record=outcomes[id];
  const status=record?.status||(w.process_alive&&w.provider_key_id===id?'attempting':'untried');
  const row=node('div');
  row.append(node('strong',(i+1)+'. '+(key?.display_name||key?.endpoint||'Provider')),
             node('span',keyLabels[status],'badge '+keyTones[status]));
  if(record){const when=node('small',(record.http_status?'HTTP '+record.http_status+' · ':'')+age(record.at)+' ago');when.title=new Date(record.at*1000).toLocaleString();row.append(when);}
  routes.append(row);
 }
 d.append(node('h3','Gemini routes for '+w.model),routes);
}
const dl=node('dl',undefined,'detail-grid');const pairs=[['Health',names[w.health]],['Needs attention',w.attention_known?(w.needs_attention?'Yes · six hours without a model response':'No · six-hour threshold'):'Unknown evidence'],['Attention clock',age(w.attention_since)],['Process state',states[w.state]||'Unknown'],['Model / host',w.model+' · '+w.host],['Last real response',age(w.last_response)],['Last completed tool',age(w.last_tool)],['Last observed GPU progress',age(w.last_job_progress)],['Last public activity',w.last_public_activity?age(w.last_public_activity.at)+' · '+w.last_public_activity.kind:'Unknown'],['Registered',age(w.registered_at)],['This launch started',age(w.started_at)],['Complete interaction time','Unknown'],['Local platform receipt',w.last_platform_receipt?age(w.last_platform_receipt.at):'Unknown'],['Observed stalled time · 24 h',w.stalled_hours.toFixed(2)+' h / '+w.observed_hours.toFixed(2)+' h covered'],['GPUs held / observed hours · 24 h',(w.gpu.length?w.gpu.join(', '):'None')+' / '+w.gpu_hours.toFixed(2)+' h'],['Disk used / allowance',(w.disk_bytes===null?'Unknown':(w.disk_bytes/1e9).toFixed(1)+' GB')+' / '+(w.disk_allowance_gb??'?')+' GB'],['Published papers · 7 d / total',(w.papers_7d??'?')+' / '+(w.papers_total??'?')],['Owner messages',w.pending_messages+' pending · last receipt '+age(w.last_owner_received)],['Context',w.context_tokens?w.context_tokens.toLocaleString():'Not recorded'],['Host / account evidence',age(w.sampled_at)+' / '+age(w.profile_sampled_at)],['Controller update',w.upgrade_pending?'Waiting for a safe point':'None pending']];for(const [k,v]of pairs){const div=node('div');div.append(node('dt',k),node('dd',v));dl.append(div);}d.append(dl,node('h2','Seven-day work history'));
const sc=node('div',undefined,'scroll'),strip=node('div',undefined,'strip');w.history.forEach((v,i)=>{const c=node('span',undefined,'cell '+(v||''));const at=(Math.floor(snapshot.now/3600)-167+i)*3600;c.title=new Date(at*1000).toLocaleString()+' · '+(v==='working'?'real work observed':v==='intentional'?'retired':v==='unknown'?'unknown evidence':v?'sampled without work this hour':'no coverage');strip.append(c);});sc.append(strip);d.append(sc);const legend=node('div',undefined,'legend');legend.append(node('span','7 days ago · blank = no coverage'),node('span','Now'));d.append(legend);}
$('detail').addEventListener('close',()=>{selected=null;});
function ageUnavailableSnapshot(){
 snapshot.now=Date.now()/1000;
 for(const w of snapshot.workers){
  if(w.health==='intentional')continue;
  if(w.foreground_command_progress)w.foreground_command_progress={state:'unknown'};
  if(w.direct_supervision)delete w.direct_supervision.active_command;
  if(w.attention_due_at!==null&&w.attention_due_at!==undefined&&snapshot.now>=w.attention_due_at){w.health='needs_attention';w.health_reason=w.direct_supervision||w.direct_history?'No verified direct activity for at least 6 hours':'No real model response for at least 6 hours';}
  else {w.health='transient_error';w.health_reason='Dashboard connection unavailable';}
  w.needs_attention=w.health==='needs_attention';
 }
 for(const k of snapshot.provider_keys||[]){
  k.status='unknown';
  if(namedRoute(k.id))k.stale=true;
 }
 for(const f of snapshot.families||[])f.status='unknown';
}
async function load(){
 try{
  const r=await fetch('/api/snapshot',{cache:'no-store'});
  if(!r.ok)throw Error();
  const next=await r.json();
  if(routeClock&&next.now<routeClock.at)return;
  if(!routeClock||next.now>routeClock.at)routeClock={at:next.now,receivedAt:Date.now()};
  snapshot=next;
  render();
 }catch{
  if(snapshot){ageUnavailableSnapshot();render();}
  $('banner').textContent='Dashboard connection unavailable. Response clocks continue; last recorded process states are shown.';
  $('updated').textContent='Refresh failed';
 }
}
$('filter').addEventListener('input',render);$('show-paused').addEventListener('change',render);load();setInterval(load,30000);
