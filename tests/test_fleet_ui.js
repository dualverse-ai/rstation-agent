const vm=require('node:vm'),fs=require('node:fs'),assert=require('node:assert/strict');
class El{constructor(tag){this.tag=tag;this.children=[];this.dataset={};this.style={};this.attributes={};this.value='';this.checked=false;this.open=false;}append(...xs){this.children.push(...xs);}replaceChildren(...xs){this.children=xs;}addEventListener(){}setAttribute(name,value){this.attributes[name]=value;}get text(){return String(this.textContent??'')+this.children.map(c=>c.text??c).join(' ');}}
const elements={};let now=100000;
let timer;
const context={document:{getElementById:id=>elements[id]??=new El(id),createElement:tag=>new El(tag),documentElement:new El('html')},localStorage:{getItem:()=>null,setItem(){}},setInterval(){},setTimeout(callback,delay){timer={callback,delay};},clearTimeout(){timer=undefined;},fetch:()=>new Promise(()=>{}),Date:class extends Date{static now(){return now*1000;}}};
const renderSnapshot=process.argv[2]==='--snapshot';
const appPath=(renderSnapshot?process.argv[3]:process.argv[2])||'dashboard/app.js';
const hasProviderCoverage=()=>Object.hasOwn(elements,'provider-coverage');
assert.doesNotMatch(fs.readFileSync(require('node:path').join(__dirname,'../dashboard/index.html'),'utf8'),/\bid=["']provider-coverage["']/);
vm.createContext(context);vm.runInContext(fs.readFileSync(appPath,'utf8'),context);
function render(){vm.runInContext('snapshot=data;render()',context);}
if(renderSnapshot){
 context.data=JSON.parse(fs.readFileSync(0,'utf8'));
 now=context.data.now;
 render();
 const routes=elements.keys.children.filter(row=>row.dataset.route).map(row=>({
  id:row.dataset.route,
  name:row.children[0].textContent,
  endpoint:row.children[1].textContent,
  status:row.children[2].children[0].textContent,
  workers:Number(row.children[4].textContent),
  now:row.children[6].children[0].textContent,
  text:row.text
 }));
 fs.writeFileSync(1,JSON.stringify({routes,hasProviderCoverage:hasProviderCoverage(),activeWorkers:elements.workers.children.length})+'\n');
 process.exit(0);
}
const workers=[];for(const family of ['gemini','claude','codex'])for(const [i,health]of ['working','transient_error','needs_attention','intentional'].entries())workers.push({id:family+i,health,state:i===1?'blocked':i===3?'paused':'running',health_reason:'Reason '+i,needs_attention:i===2,attention_known:true,attention_due_at:i===2?100000:100001,host:'test-host-6',family,model:family,worker:family+i,run:'run',problem:'test',last_response:i===2?78400:78401,error:{category:'infra_transient'}});
const workerSnapshot={now,hosts:[{host:'test-host-6'}],workers,provider_keys:[],families:['gemini','claude','codex'].map(family=>({family,status:'responding',last_response:99999}))};
context.data=workerSnapshot;
function verify(expectedActive,expectedRetired){
 const rows=elements.workers.children;assert.equal(rows.length,expectedActive);
 assert.equal(elements['retired-workers'].children.length,expectedRetired);
 const counts={working:0,transient_error:0,needs_attention:0};
 for(const tr of rows){const w=workers.find(w=>w.id===tr.dataset.id);counts[w.health]++;const badge=tr.children[0].children[0];assert.equal(badge.text,{working:'Working',transient_error:'Transient error',needs_attention:'Needs attention'}[w.health]);assert.equal(badge.className,'badge '+{working:'working',transient_error:'degraded',needs_attention:'down'}[w.health]);assert.match(tr.text,new RegExp(w.state==='blocked'?'Blocked':'Running'));}
 for(const card of elements.counts.children.filter(c=>c.dataset.status))assert.equal(Number(card.children[0].text),counts[card.dataset.status]);
 assert.match(elements.counts.text,new RegExp(expectedActive+' active ='));
 for(const tile of elements.families.children)for(const card of tile.children[1].children){const actual=rows.filter(tr=>{const w=workers.find(w=>w.id===tr.dataset.id);return w.family===tile.dataset.family&&w.health===card.dataset.status;}).length;assert.equal(Number(card.children[0].text),actual);}
}
render();verify(9,3);assert.equal(elements['retired-panel'].hidden,true);
const reset='2026-12-24T11:22:33Z';
context.data={...workerSnapshot,oauth_accounts:[
 {label:'Buffered',weekly_remaining_pct:76,weekly_reset_at:reset,projected_buffer_pct:52},
 {label:'Deficit',weekly_remaining_pct:20,weekly_reset_at:reset,projected_buffer_pct:-86.7,hours_to_empty:18},
 {label:'Empty',weekly_remaining_pct:0,weekly_reset_at:reset,projected_buffer_pct:-100,hours_to_empty:0},
 {label:'Early',weekly_remaining_pct:99,weekly_reset_at:reset},
 {label:'Stale',weekly_remaining_pct:76,weekly_reset_at:reset,projected_buffer_pct:52,error:'Quota check failed'},
 {label:'Missing',error:'Token file missing'},
 {label:'At threshold',weekly_remaining_pct:3,alert_threshold_pct:3},
 {label:'Below threshold',weekly_remaining_pct:2.99,alert_threshold_pct:3},
 {label:'Custom threshold',weekly_remaining_pct:6.99,alert_threshold_pct:7},
 {label:'Standby',weekly_remaining_pct:1,alert_threshold_pct:3,standby:true},
 {label:'Cached fallback',weekly_remaining_pct:2.99},
 {label:'Active slot',weekly_remaining_pct:88,alert_threshold_pct:3,active:true},
 {label:'Rotated away',weekly_remaining_pct:2,alert_threshold_pct:3,rotated_to:'Active slot'},
 {label:'Wait math',weekly_remaining_pct:1,alert_threshold_pct:3,auto_rotate:false},
 {label:'No spare',weekly_remaining_pct:1.5,alert_threshold_pct:3,rotation_error:'No spare subscription above 3%'}
]};
render();
const quotaRows=elements['oauth-accounts'].children;
assert.equal(elements['oauth-panel'].hidden,false);
assert.deepEqual(quotaRows.slice(0,6).map(row=>row.children[4].text),['+52% buffer','Runs out in 18h','Exhausted','Too early','+52% buffer','—']);
assert.deepEqual(quotaRows.slice(0,3).map(row=>row.children[4].children[0].className),['badge working','badge down','badge down']);
assert.match(quotaRows[4].children[6].text,/Quota check failed/);
assert.match(quotaRows[5].children[6].text,/Token file missing/);
assert.equal(quotaRows[0].children[3].text,new Intl.DateTimeFormat(undefined,{dateStyle:'medium',timeStyle:'medium'}).format(new Date(reset)));
const weeklyBadge=row=>row.children[2].children[0];
assert.equal(weeklyBadge(quotaRows[6]).className,'badge degraded');
assert.equal(weeklyBadge(quotaRows[6]).attributes['aria-label'],undefined);
for(const row of [quotaRows[7],quotaRows[8],quotaRows[10]]){
 assert.equal(weeklyBadge(row).className,'badge down');
 assert.match(weeklyBadge(row).attributes['aria-label'],/^Low weekly quota:/);
}
assert.equal(weeklyBadge(quotaRows[9]).className,'badge degraded');
assert.equal(weeklyBadge(quotaRows[9]).attributes['aria-label'],undefined);
assert.equal(weeklyBadge(quotaRows[4]).className,'badge degraded');
assert.equal(weeklyBadge(quotaRows[4]).attributes['aria-label'],undefined);
assert.match(quotaRows[11].children[0].text,/Active/);
assert.equal(weeklyBadge(quotaRows[12]).className,'badge degraded');
assert.match(quotaRows[12].children[6].text,/Rotated → Active slot/);
assert.match(quotaRows[13].children[0].text,/Wait for reset/);
assert.equal(weeklyBadge(quotaRows[13]).className,'badge degraded');
assert.equal(weeklyBadge(quotaRows[14]).className,'badge down');
assert.match(weeklyBadge(quotaRows[14]).attributes['aria-label'],/^Rotation alert: No spare subscription/);
assert.match(quotaRows[14].children[6].text,/No spare subscription above 3%/);
context.data=workerSnapshot;
elements['show-paused'].checked=true;render();verify(9,3);assert.equal(elements['retired-panel'].hidden,false);
elements.filter.value='claude';render();verify(3,1);
elements.filter.value='missing';render();verify(0,0);assert.equal(elements.empty.hidden,false);
elements.filter.value='';vm.runInContext('ageUnavailableSnapshot();render()',context);verify(9,3);assert.equal(workers.filter(w=>w.health==='transient_error').length,6);assert.equal(workers.filter(w=>w.needs_attention).length,3);now=100001;vm.runInContext('ageUnavailableSnapshot();render()',context);verify(9,3);
assert.equal(workers.filter(w=>w.needs_attention).length,9);
assert.equal(workers.filter(w=>w.health==='intentional').length,3);
assert.equal(workers.find(w=>w.id==='gemini1').state,'blocked');
const model='gemini-4-neon-xhigh';
const key={names:['Gemini backup 1'],families:['gemini'],endpoint:'relay.example',models:[model],hosts:['worker-b'],errors:[],history:[]};
const outcome=(status,secondsAgo)=>({status,at:now-secondsAgo,expires_at:now-secondsAgo+600});
context.data={now,hosts:[{host:'worker-b'}],workers:Array.from({length:13},(_,i)=>({
 id:'fallback'+i,worker:'fallback'+i,run:'run',host:'worker-b',family:'gemini',model,health:'working',state:'running',
 sampled_at:now,provider_key_id:'fallback'
})),provider_keys:[
 {...key,id:'primary',names:['Gemini primary'],status:'mixed',history_counts:[[1,2]],last_response:now-660,workers:0,errors:[model+' HTTP 524'],latest_outcome:outcome('working',601)},
 {...key,id:'fallback',display_name:'fixture_backup_gemini_rstation',status:'unknown',workers:13,history_counts:[[3,3],[3,6],[0,3],[2,3],[0,0],[2,2]],latest_outcome:outcome('working',310)},
 {...key,id:'uk',endpoint:'https://relay-a.example',status:'mixed',recent_attempts:6,recent_successes:3,latest_outcome:outcome('mixed',80)},
 {...key,id:'best',endpoint:'https://relay-b.example',status:'errors',recent_attempts:3,recent_successes:0,latest_outcome:outcome('errors',20)},
 {...key,id:'unused',names:['Gemini primary'],status:'untried',recent_attempts:0,recent_successes:0},
 {...key,id:'disabled',names:['Gemini primary'],status:'errors',enabled:false,history_counts:[[0,8]],errors:['HTTP 524'],latest_outcome:outcome('errors',1)}
]};
render();
const [group]=elements.keys.children;
const primary=elements.keys.children.find(tr=>tr.dataset.route==='primary');
assert.match(group.text,/All 13 workers running · 13 workers on fixture_backup_gemini_rstation/);
assert.equal(group.children[0].colSpan,7);
assert.match(primary.text,/Mixed results/);
assert.match(primary.text,/HTTP 524/);
const keyRow=id=>elements.keys.children.find(tr=>tr.dataset.route===id);
const strip=id=>keyRow(id).children[5].children[0];
const nowCell=id=>keyRow(id).children[6];
const nowBadge=id=>nowCell(id).children[0];
for(const {id} of context.data.provider_keys){
 assert.equal(strip(id).className,'key-history');
 assert.equal(strip(id).children.length,18);
}
for(const [id,label,tone] of [['fallback','Working','working'],['primary','Unknown','intentional'],
 ['unused','Unknown','intentional'],['best','Failing','down'],['uk','Mixed','degraded'],['disabled','Disabled','intentional']]){
 assert.equal(nowBadge(id).text,label);
 assert.equal(nowBadge(id).className,'badge '+tone);
}
assert.equal(nowBadge('fallback').title,'Now · Working · Last route outcome 5 m ago');
assert.equal(nowCell('fallback').attributes['aria-label'],nowBadge('fallback').title);
const boxes=strip('fallback').children;
const good='color-mix(in oklab, var(--good) 100%, var(--warn))',half='color-mix(in oklab, var(--warn) 100%, var(--bad))',
      bad='color-mix(in oklab, var(--warn) 0%, var(--bad))',twoThirds='color-mix(in oklab, var(--good) 33%, var(--warn))';
for(const [i,shade,label] of [[0,good,'3 of 3 turns ok'],[1,half,'3 of 6 turns ok'],[2,bad,'0 of 3 turns ok'],
                          [3,twoThirds,'2 of 3 turns ok'],[4,null,'no turns'],[5,null,'2 of 2 turns ok'],
                          [17,null,'no turns']]){
 assert.equal(boxes[i].className,'cell');
 assert.equal(boxes[i].style.backgroundColor,shade===null?undefined:shade);
 assert.ok(shade===null||!/hsl|rgb|#/.test(shade),'box colours come from theme variables');
 assert.equal(boxes[i].title,new Date((Math.floor(now/300)-17+i)*300000).toLocaleString()+' · '+label);
}
for(const id of ['unused','disabled']){
 assert.ok(strip(id).children.every(box=>box.style.backgroundColor===undefined));
}
assert.equal(elements.keys.children.filter(tr=>tr.dataset.route==='uk').length,1);
assert.match(keyRow('disabled').text,/HTTP 524/);
context.data.workers[0].state='retrying';
render();
assert.match(elements.keys.children[0].text,/12 of 13 workers running · 13 workers on fixture_backup_gemini_rstation/);
for(const [minutes,tone] of [[15,'degraded'],[60,'degraded'],[61,'down'],[null,null]]){
 context.data.workers[0].retry_overdue_minutes=minutes;
 render();
 const health=elements.workers.children[0].children[0];
 if(tone){
  const badge=health.children[2].children[0];
  assert.equal(badge.text,'retry overdue '+minutes+' min');
  assert.equal(badge.className,'badge '+tone);
 }else{
  assert.doesNotMatch(health.text,/retry overdue/);
 }
}
console.log('Row colors, all-family counts, filtering, retired separation and failed-refresh boundary reconcile.');
const target=workers[0];
context.data=workerSnapshot;
render();
Object.assign(target,{gemini_exhausted:true,gemini_enabled:['fixture-primary','fixture-backup','fixture-router'],gemini_model_observations:{gemini:Object.fromEntries(['fixture-primary','fixture-backup','fixture-router'].map((id,i)=>[id,{status:'errors',at:99990+i,http_status:503}]))},gpu:[],history:[],observed_hours:1,stalled_hours:0,gpu_hours:0,disk_bytes:null});
vm.runInContext('selected="gemini0";detail()',context);
const dialog=elements.detail;
assert.match(dialog.text,/All enabled Gemini routes attempted/);
const routes=dialog.children.find(e=>e.className==='detail-grid'&&e.children.length===3);
assert.equal(routes.children.filter(e=>e.children.some(b=>b.className==='badge down'&&b.text==='Provider failed')).length,3);
assert.match(routes.text,/HTTP 503/);
console.log('All three failing routes are red inside the individual worker detail.');
function verifyCommandProgress(progress,pattern){
 target.foreground_command_progress=progress;
 render();
 const worker=elements.workers.children.find(tr=>tr.dataset.id===target.id);
 assert.match(worker.children.at(-1).text,pattern);
 vm.runInContext('detail()',context);
 assert.match(dialog.text,pattern);
}
verifyCommandProgress({state:'unknown'},/Foreground command progress unknown/);
verifyCommandProgress({state:'unknown',owned_job_step:11},/Foreground command progress unknown · Owned GPU job observed at step 11/);
vm.runInContext('ageUnavailableSnapshot();render();detail()',context);
assert.doesNotMatch(dialog.text,/Owned GPU job observed/);
verifyCommandProgress({state:'observed',step:10,at:null},/step 10 · advancement unverified/);
verifyCommandProgress({state:'observed',step:11,at:100000,freeze_due_at:103600},/step 11 · last advance/);
assert.match(dialog.text,/One-hour freeze threshold · 1970-01-02T04:46:40.000Z/);
verifyCommandProgress({state:'frozen',step:11,at:100000,freeze_due_at:103600},
 /frozen at step 11 · last verified advance 1970-01-02T03:46:40.000Z/);
vm.runInContext('ageUnavailableSnapshot();render();detail()',context);
assert.match(dialog.text,/Foreground command progress unknown/);
assert.doesNotMatch(dialog.text,/frozen at step/);

const namedKey=(name,endpoint,order,enabled,overrides={})=>({
 ...key,id:'named:gemini:'+name,display_name:name,endpoint,order,enabled,
 available:true,workers:0,status:enabled?'untried':'disabled',...overrides
});
const namedRoutes=[
 namedKey('RightCode_b','right-b.example',null,false),
 namedKey('4Router','a-router.example',2,true),
 namedKey('UK_Ikun','z-relay.example',0,true,{workers:1,status:'working',latest_outcome:outcome('working',15)}),
 namedKey('RightCode_a','right-a.example',null,false),
 namedKey('HAPI','b-relay.example',1,true,{partial:true}),
 {...key,id:'legacy-claude',display_name:'fixture_legacy_claude',names:['Claude primary'],families:['claude'],status:'unknown'},
 namedKey('HAPI','code-relay.example',0,true,{id:'named:codex:HAPI',families:['codex']})
];
context.data={
 now,hosts:[{host:'worker-b',sampled_at:now,error:'missing_root'}],
 workers:[{id:'named-worker',state:'running',health:'working',health_reason:'Recent model response',
  worker:'gemini_1',run:'fixture-run',model,host:'worker-b',family:'gemini',route:2,
  sampled_at:now,provider_key_id:'named:gemini:UK_Ikun',
  gpu:[],history:[],observed_hours:1,stalled_hours:0,gpu_hours:0,disk_bytes:null}],
 provider_keys:namedRoutes,
 provider_inventory:[
  {host:'worker-b',root:1,status:'named',stale:false,workers_complete:true},
  {host:'worker-b',root:2,status:'missing',stale:false,workers_complete:true},
  {host:'worker-b',root:3,status:'read_error',stale:true,workers_complete:true},
  {host:'worker-b',root:4,status:'root_unavailable',stale:false,workers_complete:false}
 ]
};
const renderedRouteNames=()=>elements.keys.children.filter(row=>row.dataset.route).map(row=>row.children[0].textContent);
render();
assert.deepEqual(renderedRouteNames(),['UK Ikun','HAPI','4Router','RightCode b','RightCode a','fixture_legacy_claude','HAPI']);
assert.equal(keyRow('named:gemini:UK_Ikun').children[0].title,'UK_Ikun');
assert.equal(keyRow('named:gemini:4Router').children[4].textContent,0);
assert.equal(nowBadge('named:gemini:4Router').text,'Unknown');
assert.equal(nowBadge('named:gemini:UK_Ikun').text,'Working');
for(const name of ['RightCode_a','RightCode_b'])assert.equal(nowBadge('named:gemini:'+name).text,'Disabled');
assert.match(keyRow('named:gemini:HAPI').text,/Partial inventory coverage/);
assert.match(elements.keys.children[0].text,/1 worker running · 1 worker on UK Ikun/);
assert.equal(elements.workers.children[0].children[0].children[0].text,'Working');
assert.match(elements.workers.children[0].text,/route 2 · UK Ikun/);
context.data.workers[0].provider_key_id='named:gemini:prior_route';
vm.runInContext('selected="named-worker";detail()',context);
assert.match(elements.detail.text,/Launch provider · prior route/);
context.data.workers[0].provider_key_id='named:gemini:UK_Ikun';
assert.equal(hasProviderCoverage(),false);
assert.match(elements.banner.text,/Collection needs attention: worker-b · incomplete/);
namedRoutes.find(route=>route.id==='named:gemini:4Router').order=0;
namedRoutes.find(route=>route.id==='named:gemini:UK_Ikun').order=2;
namedRoutes.push(namedKey('Incomplete',null,0,null,{available:false,status:'unknown'}));
render();
assert.deepEqual(renderedRouteNames().slice(0,6),['4Router','HAPI','UK Ikun','Incomplete','RightCode b','RightCode a']);
assert.match(keyRow('named:gemini:Incomplete').text,/Configuration unavailable/);
vm.runInContext('ageUnavailableSnapshot();render()',context);
assert.equal(hasProviderCoverage(),false);
assert.deepEqual(context.data.provider_inventory.map(entry=>entry.stale),[false,false,true,false]);
assert.match(keyRow('named:gemini:4Router').text,/Inventory stale/);
assert.equal(elements.workers.children.length,1);
console.log('Named route ordering, idle and disabled entries, and route-level coverage render.');

async function verifyRouteExpiry(){
 const serverNow=20125.125;
 const at=serverNow-599.875;
 const route={...key,id:'expiry',status:'unknown',workers:0,latest_outcome:{status:'working',at,expires_at:at+600}};
 const degraded={now:serverNow,hosts:[{host:'worker-b',error:'collection_failed'}],workers:[],provider_keys:[route]};
 context.fetch=async()=>({ok:true,json:async()=>structuredClone(degraded)});
 await vm.runInContext('load()',context);
 assert.match(elements.banner.text,/Collection needs attention/);
 assert.equal(nowBadge('expiry').text,'Working');
 const historyTitle=strip('expiry').children[17].title;
 now+=0.125;
 context.fetch=async()=>({ok:false});
 await vm.runInContext('load()',context);
 assert.equal(elements.updated.text,'Refresh failed');
 assert.equal(nowBadge('expiry').text,'Working');
 assert.equal(timer.delay,1);
 assert.equal(strip('expiry').children[17].title,historyTitle);
 now+=0.001;
 timer.callback();
 assert.equal(nowBadge('expiry').text,'Unknown');
 assert.equal(elements.updated.text,'Refresh failed');
 context.fetch=async()=>({ok:true,json:async()=>structuredClone(degraded)});
 await vm.runInContext('load()',context);
 assert.equal(nowBadge('expiry').text,'Unknown');
 console.log('Route outcomes stay independent of the history slices and expire during degraded or failed refreshes.');
}
verifyRouteExpiry().catch(error=>{console.error(error);process.exitCode=1;});
