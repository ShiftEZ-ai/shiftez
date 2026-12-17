"""Draft edit save lifecycle (issue 3816): busy impact preview never blocks or masquerades as a failed save,
competing previews abort on Save, retries reuse the same Idempotency-Key, session editors close immediately on
write acknowledgement instead of staying on Saving... during slow/failed refreshes, committed shift rows patch
large/windowed drafts immediately while keeping validation non-current until authoritative checks finish, and
obsolete prior checks never wipe a newer committed revision."""
import json

from tests.test_client_app_fragments import cut, node
from tests.test_client_read_recovery import run


def test_busy_preview_shows_warning_without_blocking_save_and_save_aborts_competing_preview(client_modules):
    run(client_modules, r"""
const {draftImpact}=await mod('draft_impact.js');
const form=document.createElement('form');main.append(form);
form.checkValidity=form.reportValidity=()=>true;
let supervisor='sup1';
const read=()=>{
  if(!supervisor)throw new Error('Choose a supervisor.');
  return {kind:'shift.update',expected_revision:4,payload:{workspace_id:'w1',shift_id:'s1',supervisor}};
};
const previewCalls=[],commandCalls=[];
let previewResponder=()=>new Response(
  JSON.stringify({error:{code:'DATABASE_READ_TIMEOUT',message:'The system is busy. Try again.'}}),
  {status:503,headers:{'content-type':'application/json'}});
globalThis.fetch=async(path,opts={})=>{
  const url=String(path);
  if(url.includes('/api/planner/preview')){
    const entry={signal:opts.signal,aborted:false};
    opts.signal?.addEventListener('abort',()=>{entry.aborted=true;});
    previewCalls.push(entry);
    return previewResponder(entry);
  }
  if(url.includes('/api/commands')){
    commandCalls.push({key:opts.headers?.['Idempotency-Key']||opts.headers?.get?.('Idempotency-Key'),body:JSON.parse(opts.body)});
    return json({workspace:{id:'w1',revision:5},shifts:[{id:'s1'}],removed_shift_ids:[]});
  }
  throw new Error('Unexpected fetch: '+url);
};
const save=draftImpact(form,ctx,read,true);
const calcBtn=form.querySelectorAll('button').find(b=>b.textContent==='Calculate draft impact');

// A local form error is actionable and must never be presented as a server delay.
supervisor='';
calcBtn.click();await settle();
assert.match(form.querySelector('.notice.error')?.textContent||'',/Choose a supervisor/);
assert.equal(previewCalls.length,0);
await assert.rejects(()=>save(),/Choose a supervisor/);
supervisor='sup1';
form.dispatchEvent(new Event('input'));

// 1. Busy 503 DATABASE_READ_TIMEOUT preview renders warning tone (never red save error) and does not block Save.
calcBtn.click();await settle();
assert.equal(previewCalls.length,1);
assert.equal(form.querySelector('.notice.error'),null);
const warn=form.querySelector('.notice.warning');
assert.ok(warn,form.textContent);
assert.match(warn.textContent,/Preview unavailable.*nothing has been saved/i);
assert.match(warn.textContent,/The system is busy\. Try again\./);

// 2. Also treat 429 rate-limit as transient preview unavailable, never blocking Save.
previewResponder=()=>new Response(
  JSON.stringify({error:{code:'RATE_LIMITED',message:'Too many requests.'}}),
  {status:429,headers:{'content-type':'application/json'}});
calcBtn.click();await settle();
assert.equal(form.querySelector('.notice.error'),null);
assert.match(form.querySelector('.notice.warning')?.textContent||'',/Preview unavailable.*nothing has been saved/i);

// 3. Starting Save while a slow preview is in flight aborts the competing preview and commits immediately.
const pendingPreview=hold();
previewResponder=entry=>pendingPreview.promise.then(res=>{if(entry.aborted)throw new DOMException('Aborted','AbortError');return res;});
calcBtn.click();await settle();
assert.equal(previewCalls.length,3);
assert.equal(previewCalls[2].aborted,false);
const reply=await save();
assert.equal(previewCalls[2].aborted,true);
assert.doesNotMatch(form.textContent,/Calculating from current server inputs/);
assert.equal(commandCalls.length,1);
assert.equal(reply.workspace.revision,5);
// Resolving the aborted preview late must not overwrite the form or throw.
pendingPreview.send(new Response(JSON.stringify({error:{code:'DOUBLE_BOOKED',message:'Stale refusal'}}),
  {status:409,headers:{'content-type':'application/json'}}));
await settle();
assert.equal(form.querySelector('.notice.error'),null);
""")


def test_late_preview_error_after_edit_is_discarded_and_retry_reuses_idempotency_key(client_modules):
    run(client_modules, r"""
const {draftImpact}=await mod('draft_impact.js');
const form=document.createElement('form');main.append(form);
form.checkValidity=form.reportValidity=()=>true;
let supervisor='sup1';
const read=()=>({kind:'shift.update',expected_revision:4,payload:{workspace_id:'w1',shift_id:'s1',supervisor}});
const commandKeys=[],commandBodies=[];
let previewMode='ok',commandAttempt=0;
const slowPreview=hold();
globalThis.fetch=async(path,opts={})=>{
  const url=String(path);
  if(url.includes('/api/planner/preview')){
    if(previewMode==='slow')return slowPreview.promise;
    if(previewMode==='busy')return new Response(
      JSON.stringify({error:{code:'DATABASE_READ_TIMEOUT',message:'The system is busy. Try again.'}}),
      {status:503,headers:{'content-type':'application/json'}});
    return json({source_fingerprint:'fp-exact-1',impact:{counts:{added:0,removed:0,changed:1},changes:[]},
      validation:{valid:true,error_count:0,findings:[]}});
  }
  if(url.includes('/api/commands')){
    const hdr=opts.headers?.get?opts.headers.get('Idempotency-Key'):opts.headers?.['Idempotency-Key'];
    commandKeys.push(hdr);
    commandBodies.push(JSON.parse(opts.body));
    commandAttempt++;
    if(commandAttempt===1){
      // First attempt fails with definite server error (non-4xx), preserving pending key in api.ts.
      return new Response(JSON.stringify({error:{code:'INTERNAL_ERROR',message:'Temporary failure'}}),
        {status:500,headers:{'content-type':'application/json'}});
    }
    return json({workspace:{id:'w1',revision:5},shifts:[{id:'s1'}],removed_shift_ids:[]});
  }
  throw new Error('Unexpected fetch: '+url);
};
const save=draftImpact(form,ctx,read,false);
const calcBtn=form.querySelectorAll('button').find(b=>b.textContent==='Calculate draft impact');

// 1. A slow preview error that arrives after the user changed form values is ignored (out-of-order guard).
previewMode='slow';
calcBtn.click();await settle();
supervisor='sup2';
form.dispatchEvent(new Event('input',{bubbles:true}));await settle();
slowPreview.send(new Response(JSON.stringify({error:{code:'DOUBLE_BOOKED',message:'Late refusal for old values'}}),
  {status:409,headers:{'content-type':'application/json'}}));
await settle();
assert.equal(form.querySelector('.notice.error'),null);

// 2. Preview succeeds with fingerprint, first Save hits 500, then preview turns busy (clearing fingerprint),
// and Retry still sends the exact same expected_fingerprint so api.ts reuses the exact same Idempotency-Key.
previewMode='ok';
calcBtn.click();await settle();
await assert.rejects(()=>save(),/Temporary failure/);
form.dispatchEvent(new Event('input')); // Unchanged values must still use the same receipt.
assert.equal(commandKeys.length,1);
assert.equal(commandBodies[0].expected_fingerprint,'fp-exact-1');

previewMode='busy';
calcBtn.click();await settle();
assert.match(form.querySelector('.notice.warning')?.textContent||'',/Preview unavailable/);

// Coalesce concurrent retries onto a single request too.
const [r1,r2]=await Promise.all([save(),save()]);
assert.equal(r1.workspace.revision,5);
assert.equal(r2.workspace.revision,5);
assert.equal(commandKeys.length,2);
assert.equal(commandBodies[1].expected_fingerprint,'fp-exact-1');
assert.equal(commandKeys[1],commandKeys[0]);
""")


def test_session_editor_closes_on_commit_without_waiting_on_slow_or_failed_refresh(client_modules):
    for mode in ('slow', 'fail'):
        run(client_modules, f"const refreshMode={json.dumps(mode)};" + r"""
const baseMatches=N.prototype.matches;
N.prototype.matches=function(s){return s.split(',').some(p=>{p=p.trim();
  if(/^h[1-6]$/.test(p))return this.tagName===p.toUpperCase();
  return baseMatches.call(this,p);});};
const textVal=Object.getOwnPropertyDescriptor(N.prototype,'value');
Object.defineProperty(N.prototype,'value',{configurable:true,
  get(){if(this.tagName!=='SELECT')return textVal.get.call(this);
    const o=this.querySelectorAll('option');return this._v!==undefined?this._v:(o.find(x=>x.selected)||o[0])?.value??'';},
  set(v){if(this.tagName!=='SELECT')return textVal.set.call(this,v);
    this._v=this.querySelectorAll('option').some(x=>x.value===String(v))?String(v):'';}});
Object.defineProperty(N.prototype,'selectedOptions',{configurable:true,get(){return this.querySelectorAll('option').filter(x=>x.value===this.value).slice(0,1);}});
const {shiftForm}=await mod('forms.js');
const refreshGate=hold(),sent=hold(),ack=hold();
let refreshCalls=0,openAtRefresh;
ctx.refresh=()=>{
  refreshCalls++;openAtRefresh=form.isConnected;
  if(refreshMode==='fail')return Promise.reject(new Error('Refresh timed out'));
  return refreshGate.promise;
};
const at={start:'2026-10-04T06:00:00Z',end:'2026-10-04T10:00:00Z'};
const row=(id,person_id,participation,supervisor_person_id,extra={})=>({
  id,revision:1,person_id,participation,supervisor_person_id,
  fixed:false,overtime:false,team_lead:false,segments:[],...at,...extra,
});
const shift={
  id:'s1',assignment_type_id:'ty',location_id:'lo',service_ids:['sv'],attributes:{},
  cancelled:false,locked:false,...at,
  participants:[
    row('a1','trainee','trainee','sup1',{overtime:true}),
    row('a2','sup1','supervisor',null,{team_lead:true}),
    row('a3','sup2','supervisor',null),
  ],
};
const w={id:'w1',revision:4,status:'draft',starts_on:'2026-10-01',ends_on:'2026-11-01'};
ctx.catalogues={
  people:['trainee','sup1','sup2'].map(id=>({id,display_name:'Synthetic '+id})),
  assignment_types:[{id:'ty',name:'Synthetic clinic',definition:{}}],
  locations:[{id:'lo',name:'Room 1'}],
  services:[{id:'sv',name:'Clinic A'}],
};
const savedPayloads=[];
globalThis.fetch=async(path,opts={})=>{
  const url=String(path);
  if(url.startsWith('/api/time/resolve?'))return json({instant:new URLSearchParams(url.split('?')[1]).get('local')+':00Z'});
  if(url.startsWith('/api/people-picker?'))return json({
    people:ctx.catalogues.people.map(({id,display_name})=>({id,name:display_name,ambiguous:false})),
    sharing:false,has_more:false,
  });
  if(url.includes('/api/planner/preview'))return new Response(
    JSON.stringify({error:{code:'DATABASE_READ_TIMEOUT',message:'The system is busy. Try again.'}}),
    {status:503,headers:{'content-type':'application/json'}});
  if(url.includes('/api/commands')){
    const parsed=JSON.parse(opts.body);
    savedPayloads.push(parsed.payload);sent.send();await ack.promise;
    return json({workspace:{...w,revision:5,validation_current:false,validation:{scope:'command_changes',checking:true}},
      shifts:[{...shift,participants:parsed.payload.participants}],removed_shift_ids:[],shift_id:'s1'});
  }
  return json({});
};

shiftForm(ctx,{workspace:w,shifts:[shift]},shift);await settle();
const form=document.querySelectorAll('form').at(-1);
assert.ok(form&&form.isConnected,'session form opened');
const supervisor=named(form,'Named supervisor');
assert.equal(supervisor.value,'sup1');
change(supervisor,'sup2');
form.dispatchEvent(new Event('submit'));
await sent.promise;
assert.equal(form.isConnected,true,'the editor stays open until the write is confirmed');
assert.equal(refreshCalls,0);
ack.send();await settle();
assert.equal(savedPayloads.length,1);
assert.deepEqual(savedPayloads[0].participants.map(p=>[p.person_id,p.supervisor_person_id]),[
  ['trainee','sup2'],['sup1',null],['sup2',null],
]);
assert.equal(openAtRefresh,false,'the refresh starts after the editor closes');
assert.equal(form.isConnected,false,'editor must close immediately on write ack without waiting on '+refreshMode+' refresh');
assert.equal(refreshCalls,1);
if(refreshMode==='slow'){refreshGate.send();await settle();}
""")


def test_committed_shift_rows_patch_full_and_windowed_drafts_without_weakening_validation_or_order(client_modules):
    got = node(
        f"const {{applyCommittedShiftRows,applyEditDelta,keepNewerDraft}}=await import({json.dumps((client_modules / 'edit_delta.js').as_uri())});"
        + r"""
const s1={id:'s1',start:'2026-10-04T06:00:00Z',end:'2026-10-04T10:00:00Z',cancelled:false,locked:false,
  participants:[
    {id:'a1',person_id:'trainee',participation:'trainee',supervisor_person_id:'sup1',overtime:true,team_lead:false},
    {id:'a2',person_id:'sup1',participation:'supervisor',supervisor_person_id:null,overtime:false,team_lead:true},
  ]};
const s2={id:'s2',start:'2026-10-05T06:00:00Z',end:'2026-10-05T10:00:00Z',cancelled:true,locked:false,participants:[]};
const heldFull={
  workspace:{id:'w1',revision:4,content_revision:4,status:'draft',validation_current:true,
    validation:{valid:true,error_count:0,fingerprint:'fp4',evaluated_at:'2026-10-04T08:00:00Z',findings:[],coverage:[]}},
  shifts:[s1,s2],current_fingerprint:'fp4',current_input_revision:1,current_availability_revision:1,
  health:{checked:true,valid:true},
};
const updatedS1={...s1,participants:[
  {...s1.participants[0],supervisor_person_id:'sup2'},
  s1.participants[1],
]};
const reply={
  workspace:{id:'w1',revision:5,content_revision:5,status:'draft',validation_current:false,
    validation:{scope:'command_changes',checking:true,stale_since:'2026-10-04T08:01:00Z'}},
  shifts:[updatedS1],removed_shift_ids:[],delta:null,health:{checked:false},
};

const patched=applyCommittedShiftRows(heldFull,reply);
// 1. Committed pairing is updated immediately; untouched duties/overtime/leads/closures/draft status preserved.
const pS1=patched.shifts.find(s=>s.id==='s1'),pS2=patched.shifts.find(s=>s.id==='s2');
// 2. Validation is strictly non-current and fingerprint cleared so review stays blocked until authoritative check lands.
// 3. Stale older read (rev 4) cannot overwrite provisional rev 5, while authoritative rev 5 replaces it cleanly.
const staleRead={...heldFull};
const keptVsStale=keepNewerDraft(patched,staleRead);
const authoritativeRev5={...heldFull,workspace:{...heldFull.workspace,revision:5,content_revision:5,validation_current:true,
  validation:{valid:true,error_count:0,fingerprint:'fp5',evaluated_at:'2026-10-04T08:02:00Z',findings:[],coverage:[]}},
  shifts:[updatedS1,s2],current_fingerprint:'fp5'};
const keptVsAuth=keepNewerDraft(patched,authoritativeRev5);
// 4. Out-of-order older reply, revision-gap reply (+2), and amendment draft are rejected.
const ignoredOlder=applyCommittedShiftRows(patched,{...reply,workspace:{...reply.workspace,revision:4}});
const ignoredGap=applyCommittedShiftRows(heldFull,{...reply,workspace:{...reply.workspace,revision:6}});
const ignoredAmendment=applyCommittedShiftRows({...heldFull,workspace:{...heldFull.workspace,base_publication_id:'pub-1'}},reply);
// 5. Chaining a subsequent small delta reply onto a provisional draft must NOT let applyEditDelta mark validation current.
const chainedDeltaReply={
  workspace:{id:'w1',revision:6,content_revision:6,status:'draft',validation:{fingerprint:'fp6',error_count:0}},
  shifts:[updatedS1],removed_shift_ids:[],health:{checked:true},
  delta:{base_revision:5,revision:6,current_fingerprint:'fp6',shifts:[updatedS1],removed_shift_ids:[],
    findings:{shift_ids:['s1'],person_ids:['trainee'],items:[]},coverage:{shift_ids:['s1'],person_ids:[],items:[]}},
};
const deltaOnProvisional=applyEditDelta(patched,chainedDeltaReply);
const chainedProvisional=applyCommittedShiftRows(patched,chainedDeltaReply);
// 6. Windowed draft (partial: true) patches in-window shift and retains newly added shifts (no date-bound drop).
const heldWin={...heldFull,partial:true,shifts:[s1]};
const patchedWin=applyCommittedShiftRows(heldWin,{...reply,shifts:[updatedS1,{...s2,id:'s9',start:'2026-10-03T06:00:00Z'}]});
console.log(JSON.stringify({
  sup:pS1.participants[0].supervisor_person_id,
  overtime:pS1.participants[0].overtime,
  lead:pS1.participants[1].team_lead,
  closed:pS2.cancelled,
  status:patched.workspace.status,
  validationCurrent:patched.workspace.validation_current,
  fingerprint:patched.current_fingerprint,
  keptVsStaleRev:keptVsStale.workspace.revision,
  keptVsAuthCurrent:keptVsAuth.workspace.validation_current,
  keptVsAuthFp:keptVsAuth.current_fingerprint,
  ignoredOlder:ignoredOlder===null,
  ignoredGap:ignoredGap===null,
  ignoredAmendment:ignoredAmendment===null,
  deltaOnProvisionalBlocked:deltaOnProvisional===null,
  chainedStillNonCurrent:chainedProvisional.workspace.validation_current===false&&chainedProvisional.current_fingerprint==='',
  winIds:patchedWin.shifts.map(s=>s.id),
  winSup:patchedWin.shifts.find(s=>s.id==='s1').participants[0].supervisor_person_id,
}));
"""
    )
    assert got == {
        'sup': 'sup2',
        'overtime': True,
        'lead': True,
        'closed': True,
        'status': 'draft',
        'validationCurrent': False,
        'fingerprint': '',
        'keptVsStaleRev': 5,
        'keptVsAuthCurrent': True,
        'keptVsAuthFp': 'fp5',
        'ignoredOlder': True,
        'ignoredGap': True,
        'ignoredAmendment': True,
        'deltaOnProvisionalBlocked': True,
        'chainedStillNonCurrent': True,
        'winIds': ['s9', 's1'],
        'winSup': 'sup2',
    }


def test_obsolete_prior_check_settle_never_wipes_newer_committed_edit(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    auto_check = cut(source, r'\n(function autoCheck\([^\n]*\{.*?\n\})\n')
    got = node(r"""
const w={id:'w1',revision:4,status:'draft',validation:{scope:'command_changes',checking:true}};
const scheduleCache={drafts:new Map([['w1',{workspace:{id:'w1',revision:5,status:'draft'},shifts:[{id:'s1',sup:'sup2'}]}]])};
let plannerMemo={id:'w1',window:{workspace:{id:'w1',revision:5,status:'draft'},shifts:[{id:'s1',sup:'sup2'}]}};
let forgotSchedule=0,redraws=0,me={id:'u1'},autoCheckKey='',autoChecking=false,checkExplicit=false,
  checkStarted=0,checkStop=null,checkCancelled='',checkUnstarted='',checkSync=false,checkJob=null,
  checkDueTimer=0,checkSettleTimer=0,renderSerial=1,renderedSerial=1,redrawOwed=false,refreshFailed=false,
  heldRenderSerial=0,drawFailure=null;
const checksEnded=new Set(),checkGone='',checkTaken=new Set(),checkOwed=new Map(),checkSettled=new Map(),
  fixCache=new Map(),saveCheckClock={since:()=>0,clear:()=>{}},
  serverChecking=()=>true,workersKnown=()=>true,probeWorkers=()=>{},reprobeWorkers=()=>Promise.resolve(),
  ownSavingNow=()=>false,keepCheckRow=()=>{},forgetReads=()=>{},applyCheckDelta=()=>null,
  forgetWholeRead=()=>{},checkViewDraft=()=>'w1',readAfresh=()=>{},adoptCheckActivity=()=>{},
  checkBusy=()=>false,sayChecked=()=>Promise.resolve(),loadNavBadges=()=>Promise.resolve(),
  checkStoppable=()=>{},say=()=>{},reportError=()=>{},sessionChanged=()=>false,transientRead=()=>false,
  stoppedWords=()=>({lead:'',cause:''}),checkRefused=()=>false,CHECK_AGAIN='Check again',
  CheckJobStopped=class extends Error {};
const forgetSchedule=()=>{forgotSchedule++;scheduleCache.drafts.clear();plannerMemo=null;};
const redraw=()=>{redraws++;return Promise.resolve();};
let resolveCheck;
const runCheck=()=>new Promise(r=>{resolveCheck=r;});
""" + auto_check + r"""
autoCheck({workspace:w,current_fingerprint:'fp4'});
resolveCheck({id:'job-old',delta:{revision:4}});
await new Promise(r=>setImmediate(r));
console.log(JSON.stringify({
  forgotSchedule,
  redraws,
  keptRev:scheduleCache.drafts.get('w1')?.workspace.revision??null,
  windowRev:plannerMemo?.window?.workspace.revision??null,
}));
""")
    assert got == {'forgotSchedule': 0, 'redraws': 0, 'keptRev': 5, 'windowRev': 5}


def test_patch_draft_updates_current_window_cache_in_place_and_evicts_other_windows(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    patch_draft = cut(source, r'\n(function patchDraft\([^\n]*\{.*?\n\})\n')
    got = node(
        f"const {{applyEditDelta,applyCommittedShiftRows}}=await import({json.dumps((client_modules / 'edit_delta.js').as_uri())});"
        + r"""
const ROTA_DECISIONS=new Set(['workspace.submit','workspace.approve','workspace.return','workspace.reopen','workspace.publish']);
const READ_ONLY_COMMANDS=new Set();
const s1={id:'s1',start:'2026-10-04T06:00:00Z',end:'2026-10-04T10:00:00Z',participants:[{id:'a1',person_id:'trainee',participation:'trainee',supervisor_person_id:'sup1'}]};
const win={partial:true,workspace:{id:'w1',revision:4,content_revision:4,status:'draft',starts_on:'2026-10-01',ends_on:'2026-11-01',validation_current:true},shifts:[s1],health:{checked:true}};
const keyNow='rota-window:w1:2026-10-04:2026-10-10',keyOther='rota-window:w1:2026-10-11:2026-10-17',keyPub='start=2026-10-04&end=2026-10-11';
const scheduleCache={drafts:new Map(),windows:new Map([[keyNow,Promise.resolve({meta:{workspace:win.workspace},data:win})],[keyOther,Promise.resolve({})],[keyPub,Promise.resolve({})]])};
const plannerMemo={id:'w1',page:{workspaces:[{id:'w1',revision:4,starts_on:'2026-10-01',ends_on:'2026-11-01',health:{checked:true}}],has_more:false},window:win,windowKey:keyNow};
let lastJobs=null,windowCuts=0,workspaceListOffset=0,navBadges={};
const forgetChanges=()=>{},forgetWholeRead=()=>{},scheduleBadge=()=>0,applyNavBadges=()=>{},outcomeData=()=>null,applyWrote=()=>false;
""" + patch_draft + r"""
const updated={...s1,participants:[{...s1.participants[0],supervisor_person_id:'sup2'}]};
const ok=patchDraft({
  workspace:{id:'w1',revision:5,content_revision:5,status:'draft',starts_on:'2026-10-01',ends_on:'2026-11-01',validation_current:false,validation:{scope:'command_changes',checking:true}},
  shifts:[updated],removed_shift_ids:[],delta:null,health:{checked:false},
},'shift.update');
// An old replay must leave the current pairing and the list revision intact.
patchDraft({workspace:win.workspace,shifts:[s1],removed_shift_ids:[],health:win.health},'shift.update');
const cachedNow=await scheduleCache.windows.get(keyNow);
console.log(JSON.stringify({
  ok,
  hasNow:scheduleCache.windows.has(keyNow),
  hasOther:scheduleCache.windows.has(keyOther),
  hasPub:scheduleCache.windows.has(keyPub),
  listedRev:plannerMemo.page.workspaces[0].revision,
  cachedRev:cachedNow.data.workspace.revision,
  cachedCurrent:cachedNow.data.workspace.validation_current,
  cachedSup:cachedNow.data.shifts[0].participants[0].supervisor_person_id,
  memoSup:plannerMemo.window.shifts[0].participants[0].supervisor_person_id,
}));
"""
    )
    assert got == {
        'ok': True,
        'hasNow': True,
        'hasOther': False,
        'hasPub': True,
        'listedRev': 5,
        'cachedRev': 5,
        'cachedCurrent': False,
        'cachedSup': 'sup2',
        'memoSup': 'sup2',
    }


def test_pending_save_joins_only_its_own_validation_job_and_older_servers_still_coalesce(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    on_saved = cut(source, r"\n(const checkOwed = new Map\(\);\nwindow.addEventListener\('rota-saved',.*?\n\}\);)")
    run_check = cut(source, r'\n(async function runCheck\([^\n]*\{.*?\n\})\n')
    got = node(r"""
const window=new EventTarget(),knownRevision=()=>5,automatic=()=>false,serverChecking=v=>v?.scope==='command_changes';
const workspace={id:'w',revision:5,status:'draft'},validation={scope:'command_changes'};
const save=(delta,ws=workspace)=>window.dispatchEvent(new CustomEvent('rota-saved',{detail:{
  kind:'shift.update',payload:{workspace_id:'w'},result:{workspace:ws,validation,delta}}}));
const probeWorkers=async()=>{},workersKnown=()=>true,sayCheck=()=>{},noteCheckActivity=()=>{};
let autoCheckKey='w:5:pending',checkCancelled='',checkSync=false,checkJob=null;
const reads=[],creates=[],joined=[];
const get=async path=>{
  reads.push(path);
  const id=path.split('/')[3];
  if(id==='late')autoCheckKey='w:6:pending';
  return {job:{id,workspace_id:'w',kind:'validation',status:'running'}};
};
const command=async(kind,payload,target,revision)=>{
  creates.push([kind,payload.workspace_id,revision]);return {job:{id:'fallback'}};
};
const checkStoppable=job=>joined.push(job.id),waitCheck=async job=>job,checkEnded=job=>job;
""" + on_saved + "\n" + run_check + r"""
const run=()=>runCheck({...workspace,validation},autoCheckKey,undefined,checkOwed.get('w').jobId);
save({revision:5,validation_job_id:'current'});
save({revision:4,validation_job_id:'obsolete'},{...workspace,revision:4});
await run();
save({revision:4,validation_job_id:'wrong-revision'});
await run();
save({revision:5});
await run();
save({revision:5,validation_job_id:'late'});
await run();
console.log(JSON.stringify({reads,creates,joined}));
""")
    assert got == {
        'reads': ['/api/jobs/current/status', '/api/jobs/late/status'],
        'creates': [['job.create', 'w', 5], ['job.create', 'w', 5]],
        'joined': ['current', 'fallback', 'fallback'],
    }
