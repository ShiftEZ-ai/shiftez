"""Draft edit save lifecycle (issue 3816): busy impact preview never blocks or masquerades as a failed save,
competing previews abort on Save, retries reuse the same Idempotency-Key, session editors close immediately on
write acknowledgement instead of staying on Saving... during slow/failed refreshes, committed shift rows patch
large/windowed drafts immediately while keeping validation non-current until authoritative checks finish, and
obsolete prior checks never wipe a newer committed revision."""
import json

import pytest

from tests.test_client_app_fragments import cut, node
from tests.test_client_fix_gate_check import GATE_DOM
from tests.test_client_read_recovery import run


def app_fn(source, name):
    return cut(source, rf'\n((?:async )?function {name}\([^\n]*\{{.*?\n\}})\n') + '\n'


def forget_day_numbers(source):
    return cut(source, r'\n(const forgetDayNumbers = .*?\};)\n') + '\n'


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
// The button is free again only when the calculation has dealt with its reply, however late that comes.
const answered=async()=>{while(calcBtn.disabled)await settle();};

// A local form error is actionable and must never be presented as a server delay.
supervisor='';
calcBtn.click();await answered();
assert.match(form.querySelector('.notice.error')?.textContent||'',/Choose a supervisor/);
assert.equal(previewCalls.length,0);
await assert.rejects(()=>save(),/Choose a supervisor/);
supervisor='sup1';
form.dispatchEvent(new Event('input'));

// 1. Busy 503 DATABASE_READ_TIMEOUT preview renders warning tone (never red save error) and does not block Save.
calcBtn.click();await answered();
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
calcBtn.click();await answered();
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
await answered();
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
// The button is free again only when the calculation has dealt with its reply, however late that comes.
const answered=async()=>{while(calcBtn.disabled)await settle();};

// 1. A slow preview error that arrives after the user changed form values is ignored (out-of-order guard).
previewMode='slow';
calcBtn.click();await settle();
supervisor='sup2';
form.dispatchEvent(new Event('input',{bubbles:true}));await settle();
slowPreview.send(new Response(JSON.stringify({error:{code:'DOUBLE_BOOKED',message:'Late refusal for old values'}}),
  {status:409,headers:{'content-type':'application/json'}}));
await answered();
assert.equal(form.querySelector('.notice.error'),null);

// 2. Preview succeeds with fingerprint, first Save hits 500, then preview turns busy (clearing fingerprint),
// and Retry still sends the exact same expected_fingerprint so api.ts reuses the exact same Idempotency-Key.
previewMode='ok';
calcBtn.click();await answered();
await assert.rejects(()=>save(),/Temporary failure/);
form.dispatchEvent(new Event('input')); // Unchanged values must still use the same receipt.
assert.equal(commandKeys.length,1);
assert.equal(commandBodies[0].expected_fingerprint,'fp-exact-1');

previewMode='busy';
calcBtn.click();await answered();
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
    for mode in ('slow', 'fail', 'reread'):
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
  if(refreshMode!=='slow')return Promise.reject(new Error('Refresh timed out'));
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
    if(refreshMode==='reread')return json({workspace:{id:'w1',revision:5,undo_change_id:'committed'},
      workspace_reread_required:true,shifts:[],removed_shift_ids:[],delta:null});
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
if(refreshMode==='reread'){
  assert.equal(api.savingNow(),false);assert.equal(api.knownRevision('w1'),5);
  assert.doesNotMatch(body.textContent,/Saving|Not saved|Couldn't save/);
  assert.ok(api.takeUndo());
}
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
  heldRenderSerial=0,drawFailure=null,checkLost='';
const checkEndWaits=()=>false,manualRequests=new Map(),checksEnded=new Set(),checkGone='',checkTaken=new Set(),checkOwed=new Map(),checkSettled=new Map(),
  fixCache=new Map(),saveCheckClock={since:()=>0,clear:()=>{}},
  serverChecking=()=>true,workersKnown=()=>true,probeWorkers=()=>{},reprobeWorkers=()=>Promise.resolve(),
  ownSavingNow=()=>false,keepCheckRow=()=>{},forgetReads=()=>{},applyCheckDelta=()=>null,inputsMoved=()=>false,
  forgetWholeRead=()=>{},forgetDayNumbers=()=>{},checkViewDraft=()=>'w1',readAfresh=()=>{},adoptCheckActivity=()=>{},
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
// The job record a status read returns: the settled check names its own revision (4), behind the edit held (5).
resolveCheck({id:'job-old',workspace_id:'w1',kind:'validation',status:'succeeded',
  delta:{kind:'complete_check',workspace_id:'w1',revision:4,current_fingerprint:'fp4',
    validation:{valid:true,error_count:0,fingerprint:'fp4',evaluated_at:'2026-10-04T08:00:00Z'}}});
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
        f"const {{applyEditDelta,applyCommittedShiftRows,exactEditDelta}}=await import({json.dumps((client_modules / 'edit_delta.js').as_uri())});"
        + r"""
const ROTA_DECISIONS=new Set(['workspace.submit','workspace.approve','workspace.return','workspace.reopen','workspace.publish']);
const READ_ONLY_COMMANDS=new Set();
const wholeReads=new Map(),refreshDraft=()=>{},refreshWindow=()=>{},dropWindowsBehind=()=>{},savedChecked=()=>false;
const s1={id:'s1',start:'2026-10-04T06:00:00Z',end:'2026-10-04T10:00:00Z',participants:[{id:'a1',person_id:'trainee',participation:'trainee',supervisor_person_id:'sup1'}]};
const win={partial:true,workspace:{id:'w1',revision:4,content_revision:4,status:'draft',starts_on:'2026-10-01',ends_on:'2026-11-01',validation_current:true},shifts:[s1],health:{checked:true}};
const keyNow='rota-window:w1:2026-10-04:2026-10-10',keyOther='rota-window:w1:2026-10-11:2026-10-17',keyPub='start=2026-10-04&end=2026-10-11';
const scheduleCache={drafts:new Map(),windows:new Map([[keyNow,Promise.resolve({meta:{workspace:win.workspace},data:win})],[keyOther,Promise.resolve({})],[keyPub,Promise.resolve({})]])};
const plannerMemo={id:'w1',page:{workspaces:[{id:'w1',revision:4,starts_on:'2026-10-01',ends_on:'2026-11-01',health:{checked:true}}],has_more:false},window:win,windowKey:keyNow};
let lastJobs=null,windowCuts=0,workspaceListOffset=0,navBadges={};
const forgetChanges=()=>{},forgetWholeRead=()=>{},scheduleBadge=()=>0,applyNavBadges=()=>{},outcomeData=()=>null,applyWrote=()=>false;
const knownRevision=()=>5,serverChecking=v=>v?.scope==='command_changes',forgetDayNumbers=()=>{};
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
    got = node(app_fn(source, 'savedChecked') + r"""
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
  creates.push([kind,payload.workspace_id,revision]);return {job:{id:'fallback',workspace_id:'w',kind:'validation',status:'queued'}};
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



def test_a_followed_check_superseded_by_a_newer_save_is_retired_quietly_and_never_cancelled(client_modules):
    """#3846: the check a save named, followed by this page, is retired by the server (STALE_INPUTS) when a newer edit
    supersedes it. The page drops it without a stopped line or a job.cancel (another page may share that check) and
    joins the newer save's own check. Failed as stale while the rota did not move on, it is still said as stopped, with
    the input change that stopped it."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    on_saved = cut(source, r"\n(const checkOwed = new Map\(\);\nwindow.addEventListener\('rota-saved',.*?\n\}\);)")
    job_stopped = cut(source, r'\n(class CheckJobStopped extends ApiError \{.*?\n\})\n')
    not_reached = cut(source, r'\n(class CheckNotReached extends ApiError \{.*?\n\})\n')
    got = node(modules(client_modules, ('api.js', 'ApiError,transientRead,serverRefused,serverChecking'),
                       ('rule_check_api.js', 'checkEndedStopped,checkStoppedWords'),
                       ('job_state_api.js', 'checkRuntimeMs'))
        + app_fn(source, 'savedChecked') + lost_contact(source) + app_fn(source, 'checkNotReached') + job_stopped
        + not_reached + r"""
const window=new EventTarget(),automatic=()=>false;
let known=5,serverRevision=5;const knownRevision=()=>known;
const save=(revision,jobId)=>window.dispatchEvent(new CustomEvent('rota-saved',{detail:{kind:'shift.update',payload:{workspace_id:'w'},
  result:{workspace:{id:'w',revision,status:'draft'},validation:{scope:'command_changes'},shifts:[],removed_shift_ids:[],
    delta:{base_revision:revision-1,revision,current_fingerprint:'fp'+revision,validation_job_id:jobId}}}}));
const probeWorkers=async()=>{},workersKnown=()=>true,sayCheck=()=>{},noteCheckActivity=()=>{},
  sessionChanged=()=>false,reportError=e=>{throw e;},rotaCheckCurrent=async()=>false;
let autoCheckKey='',checkCancelled='',checkSync=false,checkJob=null;
const reads=[],commands=[],joined=[],ends=new Map();
const record=(id,revision)=>({id,workspace_id:'w',kind:'validation',status:'running',revision:1,input_fingerprint:'fp'+revision});
const get=async path=>{reads.push(path);const id=path.split('/')[3];
  if(path.includes('/input-changes'))return {changes:[{kind:'shift',action:'update'}]};
  return {job:record(id,id==='job-5'?5:6)};};
const rotaMeta=async id=>({workspace:{id,revision:serverRevision}});
const command=async(kind,payload,target,revision)=>{commands.push([kind,target??payload.workspace_id,revision]);
  return {job:record('coalesced',revision)};};
const checkStoppable=job=>joined.push(job.id);
// The job's own status reads, as the server ends it: superseded jobs fail STALE_INPUTS, the current one succeeds.
const waitCheck=async job=>({...job,...ends.get(job.id)});
""" + on_saved + "\n" + app_fn(source, 'runCheck') + app_fn(source, 'checkEnded')
        + cut(source, r'\n(const stopJob = .*?;)\n') + r"""
const outcome=p=>p.then(job=>job?[job.id,job.status]:null,e=>[e.code,e instanceof CheckJobStopped,e.details??null]);
const follow=w=>{autoCheckKey=`w:${w.revision}:pending`;
  return runCheck({id:'w',revision:w.revision,status:'draft',validation:{scope:'command_changes'}},autoCheckKey,undefined,checkOwed.get('w')?.jobId);};
const out={};
// This page's save at 5 names job-5 and follows it.
save(5,'job-5');out.owed5=checkOwed.get('w');
const first=follow({revision:5});
// A newer save (6) supersedes it: the server retires job-5 as stale and names job-6.
known=6;serverRevision=6;save(6,'job-6');out.owed6=checkOwed.get('w');
ends.set('job-5',{status:'failed',error_code:'STALE_INPUTS'});ends.set('job-6',{status:'succeeded'});
out.superseded=await outcome(first);
out.newer=await outcome(follow({revision:6}));
out.afterNewer={commands:[...commands],reads:[...reads],joined:[...joined]};
// Failed as stale while the rota stayed at its revision: a stopped check, said with the change that stopped it.
ends.set('job-7',{status:'failed',error_code:'STALE_INPUTS'});
known=7;save(7,'job-7');serverRevision=7;
out.stoppedHere=await outcome(follow({revision:7}));
out.commands=commands;out.reads=reads;out.joined=joined;
console.log(JSON.stringify(out));
""")
    assert got['owed5'] == {'revision': 5, 'jobId': 'job-5'}
    assert got['owed6'] == {'revision': 6, 'jobId': 'job-6'}
    # Dropped quietly: no stopped check, and the newer save's own check is joined and settles.
    assert got['superseded'] is None
    assert got['newer'] == ['job-6', 'succeeded']
    # Nothing was cancelled or asked again: both checks were the server's, read by their own ids.
    assert got['afterNewer'] == {'commands': [], 'reads': ['/api/jobs/job-5/status', '/api/jobs/job-6/status'],
                                 'joined': ['job-5', 'job-6']}
    assert got['stoppedHere'] == ['STALE_INPUTS', True, {'changed_facts': [{'kind': 'shift', 'action': 'update'}]}]
    assert got['commands'] == []
    assert got['reads'][-2:] == ['/api/jobs/job-7/status', '/api/jobs/job-7/input-changes?offset=0&limit=1']
    assert not any(kind == 'job.cancel' for kind, *_ in got['commands'])

# Issue 3846: delayed, abbreviated and fallback reads never draw an older revision or promote provisional results; a save
# checked in full says its results are loading (never Check now); a lost connection is never a stopped check.

def lost_contact(source):
    return cut(source, r'\n(const lostContact = .*?;)\n') + '\n'


def modules(client_modules, *names):
    return ''.join(f"const {{{names_}}}=await import({json.dumps((client_modules / module).as_uri())});"
                   for module, names_ in names)


SAVE_HARNESS = r"""
const zone=()=>'Etc/GMT-2';
const ROTA_DECISIONS=new Set(['workspace.submit','workspace.approve','workspace.return','workspace.reopen','workspace.publish']);
const READ_ONLY_COMMANDS=new Set(),ROTA_CHANGED_WORDS='The rota changed while it loaded. Try again.';
const range={starts_on:'2026-10-01',ends_on:'2026-11-01'};
const s1={id:'s1',start:'2026-10-04T06:00:00Z',end:'2026-10-04T10:00:00Z',type_snapshot:{name:'Clinic A'},participants:[]};
// A fix action's receipt carries abbreviated top-level rows (a captured label, no overlap flags); the delta's are whole.
const thin={...s1,type_snapshot:{name:'Captured'},participants:[{id:'a9',person_id:'p9'}]};
const whole={...s1,type_snapshot:{name:'Current label'},participants:[{id:'a9',person_id:'p9'}],double_booking_conflicts:[{other_shift_id:'s7'}]};
const copy=(revision,partial=false,session=s1)=>({...(partial?{partial:true}:{}),workspace:{id:'w1',revision,content_revision:revision,status:'draft',...range,
  validation_current:true,validation:{valid:true,error_count:0,fingerprint:'fp'+revision,evaluated_at:'2026-10-04T08:00:00Z',findings:[],coverage:[]}},
  shifts:[session],current_fingerprint:'fp'+revision,health:{checked:true}});
const PENDING={scope:'command_changes'},CHECKED={valid:true,error_count:0,fingerprint:'fp5',evaluated_at:'2026-10-04T08:01:00Z'};
const EXACT={base_revision:4,revision:5,shifts:[whole],removed_shift_ids:[]};
const ASSIGNMENTS={base_revision:4,revision:5,shifts:[],removed_shift_ids:[],assignments:[{id:'a9',shift_id:'s1',person_id:'p9'}]};
const receipt=(validation,delta=null)=>({workspace:{id:'w1',revision:5,content_revision:5,status:'draft',...range},validation,
  shifts:[thin],removed_shift_ids:[],delta,health:{checked:false}});
const keyNow='rota-window:w1:2026-10-04:2026-10-10',keyOther='rota-window:w1:2026-10-11:2026-10-17';
let scheduleCache,plannerMemo,known,lastJobs=null,windowCuts=0,workspaceListOffset=0,navBadges={},view='schedule',workspaceId='w1',
  redrawOwed=false,generationApplyEpoch=0,seenActivity=null,redraws=0,forgot=[],wholeCalls=[],metaReads=[],windowReads=[],reports=[],serverWindow;
const wholeReads=new Map(),checkRefresh=new Map(),tick=()=>new Promise(done=>setImmediate(done));
const knownRevision=()=>known,forgetWholeRead=id=>{forgot.push(id);wholeReads.delete(id);};
const forgetChanges=()=>{},scheduleBadge=()=>0,applyNavBadges=()=>{},outcomeData=()=>null,applyWrote=()=>false,
  schedSubPage=()=>false,checkBusy=()=>false,checkViewDraft=()=>'w1',reportError=(e,lead)=>reports.push(lead+e.message);
// A redraw draws again whatever the test put on screen (onRedraw).
let onRedraw=()=>{};const redraw=async()=>{redraws++;onRedraw();};
// The whole read: each answer is held as wholeRota holds it, then answered.
const wholeRota=(id,quiet,seen,fresh)=>new Promise((resolve,reject)=>wholeCalls.push({resolve:d=>{scheduleCache.drafts.set(id,d);resolve(d);},reject}));
const get=async(path,options)=>{metaReads.push(options);return {workspace:serverWindow.workspace,health:serverWindow.health};};
const rotaMeta=(id,reader)=>reader('/api/workspaces/'+id+'?view=compact');
const readWindow=async(meta,days)=>{windowReads.push(days);if(serverWindow instanceof Error)throw serverWindow;return serverWindow;};
const setup=({rowRev,heldRev,windowRev,knownRev,reading,other})=>{
  known=knownRev;forgot=[];wholeCalls=[];metaReads=[];windowReads=[];reports=[];redraws=0;checkRefresh.clear();wholeReads.clear();
  if(reading!==undefined)wholeReads.set('w1',{since:reading});
  const win=windowRev?copy(windowRev,true):undefined;
  scheduleCache={drafts:new Map(heldRev?[['w1',copy(heldRev)]]:[]),windows:new Map([
    ...(win?[[keyNow,Promise.resolve({meta:{workspace:win.workspace},data:win})]]:[]),
    ...(other?[[keyOther,Promise.resolve({data:copy(other,true)})]]:[])])};
  plannerMemo={id:'w1',page:{workspaces:rowRev?[{id:'w1',revision:rowRev,...range,health:{checked:true}}]:[],has_more:false},
    window:win,windowKey:win?keyNow:undefined};
};
const label=d=>d?{rev:d.workspace.revision,label:d.shifts[0].type_snapshot.name,flags:d.shifts[0].double_booking_conflicts?.length??0,
  current:d.workspace.validation_current}:null;
const state=async()=>{await tick();return {
  held:label(scheduleCache.drafts.get('w1')),
  window:label(plannerMemo.window),
  windows:await Promise.all([...scheduleCache.windows].map(async([key,kept])=>[key.split(':')[2],label((await kept).data)])),
  row:plannerMemo.page.workspaces[0]?.revision??null,
  forgot:forgot.length,reading:wholeReads.has('w1'),wholeReads:wholeCalls.length,windowReads:windowReads.length,
  marks:[...checkRefresh].map(([id,m])=>[id,m.revision,m.failed]),redraws,reports,
};};
"""

SAVE_FUNCTIONS = ('patchDraft', 'savedChecked', 'resultsLoading', 'redrawSchedule', 'followResultsFocus', 'resultsPill',
                  'readingResults', 'refreshDraft', 'refreshWindow', 'dropWindowsBehind', 'behindKnown')
# Without a page: nothing has the focus, so it never moves.
NO_PAGE = ("globalThis.document??={activeElement:null};globalThis.HTMLElement??=class{};"
           "const returnFocus=()=>{},openerOf=()=>null;")


def save_harness(client_modules, page=''):
    """`page`: a fake DOM (GATE_DOM) and its patches, when the test draws the real controls; dom.js's focus handoff then runs."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    return (page + modules(client_modules, ('edit_delta.js', 'applyEditDelta,applyCommittedShiftRows,exactEditDelta'),
                           ('planner_logic.js', 'touchesDay'),
                           ('api.js', 'ApiError,serverChecking,transientRead'),
                           ('rule_check_api.js', 'footerCheck,CHECK_RESULTS_FOCUS,CHECK_RESULTS_LOADING,CHECK_RESULTS_FAILED'))
            + (modules(client_modules, ('dom.js', 'returnFocus,openerOf,el,icon,footerAct')) if page else NO_PAGE)
            + SAVE_HARNESS + forget_day_numbers(source) + ''.join(app_fn(source, name) for name in SAVE_FUNCTIONS)
            # Compiled onto one line: app_fn would run on into the next function.
            + cut(source, r'\n(function retryResults\([^\n]*\})\n') + '\n')


def test_a_replayed_receipt_drops_only_copies_behind_the_known_revision_and_never_a_newer_read(client_modules):
    got = node(save_harness(client_modules) + r"""
const out={};
// The list (and a read) moved on to 6 while the held draft and drawn window are at 4: a replay of 5 drops those, keeps the
// window already read at 6 and the read going since 6, and the newer list row.
setup({rowRev:6,heldRev:4,windowRev:4,knownRev:6,reading:6,other:6});
out.newerRow={ok:patchDraft(receipt(PENDING),'shift.update'),...await state()};
// Nothing held at all (a rota past the list's first page): the replay cancels nothing.
setup({knownRev:6,reading:6,other:6});
out.nothingHeld={ok:patchDraft(receipt(PENDING),'shift.update'),...await state()};
// This page's own save: a read begun before it is forgotten, one begun since is left to answer.
setup({rowRev:4,heldRev:4,windowRev:4,knownRev:5,reading:4});
out.readBefore={ok:patchDraft(receipt(PENDING),'shift.update'),...await state()};
setup({rowRev:4,heldRev:4,windowRev:4,knownRev:5,reading:5});
out.readSince={ok:patchDraft(receipt(PENDING),'shift.update'),...await state()};
console.log(JSON.stringify(out));
""")
    behind = {'rev': 4, 'label': 'Clinic A', 'flags': 0, 'current': True}
    six = {'rev': 6, 'label': 'Clinic A', 'flags': 0, 'current': True}
    provisional = {'rev': 5, 'label': 'Captured', 'flags': 0, 'current': False}
    assert got['newerRow'] == {'ok': True, 'held': None, 'window': None, 'windows': [['2026-10-11', six]], 'row': 6,
                               'forgot': 0, 'reading': True, 'wholeReads': 0, 'windowReads': 0, 'marks': [],
                               'redraws': 0, 'reports': []}
    assert got['nothingHeld'] == {**got['newerRow'], 'row': None}
    # The held copy goes provisional and is read again behind it (no mark: a check job follows); the window it hides waits.
    assert got['readBefore'] == {'ok': True, 'held': provisional, 'window': provisional, 'windows': [['2026-10-04', provisional]],
                                 'row': 5, 'forgot': 1, 'reading': False, 'wholeReads': 1, 'windowReads': 0, 'marks': [],
                                 'redraws': 0, 'reports': []}
    assert got['readSince'] == {**got['readBefore'], 'forgot': 0, 'reading': True}
    assert behind not in [window for _, window in got['newerRow']['windows']]


def test_abbreviated_rows_in_a_drawn_window_are_replaced_promptly_with_current_details(client_modules):
    got = node(save_harness(client_modules) + r"""
const out={};
// A fix action with an assignments-only delta: drawn at once from the abbreviated rows, then the window is read again
// now (fresh), not left thin until the check settles. Its flags are the server's, never copied from the held row.
setup({rowRev:4,windowRev:4,knownRev:5});serverWindow=copy(5,true,whole);serverWindow.workspace.validation=PENDING;
serverWindow.workspace.validation_current=false;
patchDraft(receipt(PENDING,ASSIGNMENTS),'shift.update');
out.drawn=label(plannerMemo.window);
out.assignments={...await state(),metaFresh:metaReads.map(o=>o.fresh),days:windowReads};
// No delta at all: the same.
setup({rowRev:4,windowRev:4,knownRev:5});patchDraft(receipt(PENDING),'shift.update');
out.noDelta=await state();
// The edit's own whole rows (an exact delta) wait for the check's settle: no read now.
setup({rowRev:4,windowRev:4,knownRev:5});patchDraft(receipt(PENDING,EXACT),'shift.update');
out.exact=await state();
// A reread still behind the known revision is never kept; the settle reads again.
setup({rowRev:4,windowRev:4,knownRev:5});serverWindow=copy(5,true,whole);
patchDraft(receipt(PENDING,ASSIGNMENTS),'shift.update');known=6;  // another tab saved 6 meanwhile
out.behind=await state();
console.log(JSON.stringify(out));
""")
    thin = {'rev': 5, 'label': 'Captured', 'flags': 0, 'current': False}
    fresh = {'rev': 5, 'label': 'Current label', 'flags': 1, 'current': False}
    assert got['drawn'] == thin
    assert got['assignments'] == {'held': None, 'window': fresh, 'windows': [['2026-10-04', fresh]], 'row': 5, 'forgot': 1,
                                  'reading': False, 'wholeReads': 0, 'windowReads': 1, 'marks': [], 'redraws': 1,
                                  'reports': [], 'metaFresh': [True], 'days': [['2026-10-04', '2026-10-10']]}
    assert got['noDelta'] == {**{k: v for k, v in got['assignments'].items() if k not in ('metaFresh', 'days')}}
    assert got['exact'] == {**got['noDelta'], 'window': fresh, 'windows': [['2026-10-04', fresh]], 'windowReads': 0,
                            'redraws': 0}
    assert got['behind'] == {**got['noDelta'], 'window': thin, 'windows': [['2026-10-04', thin]], 'redraws': 0}


def test_a_save_checked_in_full_says_its_results_load_never_check_now_and_offers_retry(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    on_saved = cut(source, r"\n(const checkOwed = new Map\(\);\nwindow.addEventListener\('rota-saved',.*?\n\}\);)")
    got = node(save_harness(client_modules) + r"""
const window=new EventTarget(),automatic=()=>false;
""" + on_saved + r"""
const save=(result)=>{const ok=patchDraft(result,'shift.update');
  window.dispatchEvent(new CustomEvent('rota-saved',{detail:{kind:'shift.update',payload:{workspace_id:'w1'},result}}));return ok;};
// The Schedule footer's decision for the draft as held now (app.ts: resultsLoading feeds footerCheck).
const footer=()=>{const w=scheduleCache.drafts.get('w1')?.workspace||plannerMemo.window.workspace,fresh=w.validation_current===true,
  r=resultsLoading(w,true,fresh);
  return footerCheck({stalled:false,checking:false,provisional:false,checked:!!w.validation,counts:true,current:fresh,partial:false,
    jobsRead:true,ended:false,whole:!!scheduleCache.drafts.get('w1'),draft:true,refreshing:!!r,refreshFailed:!!r?.failed});};
const out={};
// The whole draft held, a save checked in full with no delta: provisional sessions, no check owed, "loading", never
// Check now, never current.
setup({rowRev:4,heldRev:4,knownRev:5});checkOwed.set('w1',{revision:4});
save(receipt(CHECKED));
out.saved={footer:footer(),owed:checkOwed.has('w1'),...await state()};
// The read fails: said on the footer with Retry (no toast, no Check now).
wholeCalls[0].reject(new ApiError('READ_UNAVAILABLE','Connection lost.',0));
const failed=await state();out.failed={footer:footer(),...failed};
// Retry reads again and says loading; the read lands: its own check, current.
checkRefresh.get('w1').retry();
out.retry={footer:footer(),...await state()};
wholeCalls[1].resolve(copy(5));
const read=await state();out.read={footer:footer(),...read};
// The same save on a drawn window only: kept (no synchronous read), loading, read again now.
setup({rowRev:4,windowRev:4,knownRev:5});serverWindow=copy(5,true,whole);
save(receipt(CHECKED,EXACT));
out.windowSaved={footer:footer(),marks:[...checkRefresh].map(([id,m])=>[id,m.revision,m.failed])};
await tick();const windowRead=await state();out.windowRead={footer:footer(),...windowRead};
// A save whose check job follows is that job's to say: no loading mark.
setup({rowRev:4,heldRev:4,knownRev:5});save(receipt(PENDING));
out.pending={owed:checkOwed.get('w1'),...await state()};
console.log(JSON.stringify(out));
""")
    provisional = {'rev': 5, 'label': 'Captured', 'flags': 0, 'current': False}
    current = {'rev': 5, 'label': 'Clinic A', 'flags': 0, 'current': True}
    assert got['saved'] == {'footer': 'refreshing', 'owed': False, 'held': provisional, 'window': None, 'windows': [],
                            'row': 5, 'forgot': 1, 'reading': False, 'wholeReads': 1, 'windowReads': 0,
                            'marks': [['w1', 5, False]], 'redraws': 0, 'reports': []}
    assert got['failed'] == {**{k: v for k, v in got['saved'].items() if k != 'owed'},
                             'footer': 'refresh-failed', 'marks': [['w1', 5, True]], 'redraws': 1}
    # Retry draws its loading state at once (the footer, the Fix list gate), then the read lands.
    assert got['retry'] == {**got['failed'], 'footer': 'refreshing', 'wholeReads': 2, 'marks': [['w1', 5, False]], 'redraws': 2}
    assert got['read'] == {**got['retry'], 'footer': 'counts', 'held': current, 'marks': [], 'redraws': 3}
    fresh = {'rev': 5, 'label': 'Current label', 'flags': 1, 'current': True}
    assert got['windowSaved'] == {'footer': 'refreshing', 'marks': [['w1', 5, False]]}
    assert got['windowRead'] == {'footer': 'counts', 'held': None, 'window': fresh, 'windows': [['2026-10-04', fresh]],
                                 'row': 5, 'forgot': 1, 'reading': False, 'wholeReads': 0, 'windowReads': 1, 'marks': [],
                                 'redraws': 1, 'reports': []}
    assert got['pending'] == {'owed': {'revision': 5}, 'held': provisional, 'window': None, 'windows': [], 'row': 5,
                              'forgot': 1, 'reading': False, 'wholeReads': 1, 'windowReads': 0, 'marks': [],
                              'redraws': 0, 'reports': []}


# The real footer pill, Fix list gate and Fix list Submit, drawn in the fake DOM; dom.ts's focus handoff (returnFocus) runs.
PAGE = GATE_DOM + r"""
// Every fake node is an element (GATE_DOM's HTMLElement is a subclass none of them are).
globalThis.Element=globalThis.HTMLElement=N;
for(const k of ['HTMLInputElement','HTMLSelectElement','HTMLTextAreaElement'])globalThis[k]=class extends N{};
// Attribute selectors with a value ([k="v"], [k^=v]): dom.ts finds the control drawn next by its focus key.
const plainMatches=N.prototype.matches;
N.prototype.matches=function(s){return s.split(',').some(part=>{const valued=[...part.matchAll(/\[([\w-]+)(\^?)=["']?([^"'\]]*)["']?\]/g)];
  if(!valued.length)return plainMatches.call(this,part);
  const rest=part.replace(/\[([\w-]+)\^?=["']?[^"'\]]*["']?\]/g,'').trim();
  return this.tagName!=='#TEXT'&&(!rest||plainMatches.call(this,rest))
    &&valued.every(([,k,starts,v])=>{const a=this.getAttribute(k);return a!==null&&(starts?a.startsWith(v):a===v);});});};
// Laid out while on the page (dom.ts restable); a mutation is reported when the test says the page changed (mutated).
N.prototype.getClientRects=function(){return this.isConnected?[{}]:[];};
const observers=new Set(),docListeners=[];
globalThis.MutationObserver=class{constructor(cb){this.cb=cb;}observe(){observers.add(this);}disconnect(){observers.delete(this);}};
const mutated=()=>{for(const o of [...observers])o.cb([]);};
document.addEventListener=(type,f)=>docListeners.push([type,f]);document.removeEventListener=()=>{};
// The fake dataset is not reflected in attributes: mirror it, so the footer's delegated press finds [data-footer-act].
const mirror=root=>{for(const n of [root,...root.all()])for(const [k,v] of Object.entries(n.dataset))
  n.setAttribute('data-'+k.replace(/[A-Z]/g,c=>'-'+c.toLowerCase()),v);};
const press=b=>{for(const [type,f] of docListeners)if(type==='click')f({target:b,isTrusted:false});};
"""


def test_results_loading_gate_footer_and_submit_never_offer_a_check_and_retry_keeps_the_focus(client_modules):
    """#3846 review: during a save checked in full with no delta, the footer, the Fix panel / Fix list gate and the Fix
    list's Submit share one state: loading (a spinner), then a failed read with Retry that reads the results again, never
    Needs a check / Check again (runManualCheck) and never Submit. Retry pressed from the keyboard hands the focus to the
    loading status drawn in its place, and back to Retry if that read fails too. A mark whose copy was replaced goes
    (Check again is offered again), and a late reply for a replaced mark changes nothing."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    got = node(save_harness(client_modules, PAGE)
        + modules(client_modules, ('fix_list.js', 'fixGate,fixPills'), ('planner_logic.js', 'hasCheck'),
                  ('rule_check_api.js', 'summaryGateCheck,checkUnfinished,CHECK_STOPPED_WHY,CHECK_INCOMPLETE,CHECK_RESULTS_WAIT,checkHolds'),
                  ('dom.js', 'button,formButton,compact,popup,notYet'))
        + r"""
const CAPABILITY={COORDINATOR:'coordinator'},permits=()=>true,editableDraft=()=>true,me={identity_id:'u1'},phoneQuery={matches:false};
let checkUnstarted='',checkJob=null,autoChecking=false,checkStop=null,checkCancelled='',autoCheckKey='',manualRequests=new Map(),
  checkSync=false,checkStarted=0;
const jobWorkers=new Map(),rotaWorkers=new Map(),manualChecks=[],checkStalled=()=>false,checkSaid=()=>'',
  runManualCheck=w=>{manualChecks.push(w.id);},saveCheckClock={since:()=>0},checkWait=()=>'',startTick=()=>{},
  planningOf=()=>null,sandboxPill=()=>null,rotaStatusPill=()=>el('span',{}),groupScopeButton=()=>'',fitRow=()=>{},
  publishDialog=async()=>{},heldCheckJob=()=>undefined,checkObserved=()=>false;
""" + app_fn(source, 'workerConflict') + app_fn(source, 'workerEvidenceFor') + app_fn(source, 'rotaFixGateCheck') + app_fn(source, 'fixBar') + app_fn(source, 'resultsTarget') + r"""
const summary={must:0,could:0,checked_at:'2026-10-04T08:00:00Z'};
const footer=el('div',{class:'app-footer'}),panel=el('div',{class:'fix-body'}),bar=el('div',{});document.body.append(footer,panel,bar);
let gateState=null,showCounts=false;
const draw=()=>{const d=scheduleCache.drafts.get('w1'),w=d.workspace,r=resultsLoading(w,true,w.validation_current===true);
  gateState=rotaFixGateCheck('w1',d,summary);
  footer.replaceChildren(...(r?[resultsPill(r)]:[]));
  if(!r&&showCounts){const pills=fixPills(summary,{step:'submit'});resultsTarget(pills);footer.append(pills);}
  panel.replaceChildren(fixGate(summary,undefined,undefined,'submit',gateState));
  bar.replaceChildren(fixBar(d));mirror(document.body);};
onRedraw=()=>{draw();mutated();};
const shown=()=>{const pill=footer.children[0]||null,gate=inspect(panel.children[0]),submit=bar.querySelector('[data-step]'),a=document.activeElement;
  return {kind:gateState.kind,checkAgain:typeof gateState.checkAgain==='function',
    footer:pill?{tag:pill.tagName,role:pill.getAttribute('role'),text:pill.textContent}:null,
    gate:{spinners:gate.spinners,checking:gate.checkingText,warn:gate.warnText,retry:gate.retryText,ready:gate.text.includes('ready to submit')},
    submit:submit.getAttribute('aria-disabled')==='true'?submit.dataset.tip:'',
    focus:a===document.body?'body':{tag:a.tagName,key:a.getAttribute('data-focus-key'),text:a.textContent,on:a.isConnected}};};
const out={};
setup({rowRev:4,heldRev:4,knownRev:5});
patchDraft(receipt(CHECKED),'shift.update');draw();out.loading=shown();
wholeCalls[0].reject(new ApiError('READ_UNAVAILABLE','Connection lost.',0));await tick();out.failed=shown();
// Retry from the keyboard on the footer: the results are read again, and the focus follows to the loading status.
footer.children[0].focus();press(footer.children[0]);await tick();out.footerRetry={...shown(),reads:wholeCalls.length};
// That read fails too: the focus follows back to Retry.
wholeCalls[1].reject(new ApiError('READ_TIMEOUT','Timed out.',0));await tick();out.failedAgain=shown();
// Retry on the Fix list gate (the Fix panel's and the Fix list page's): the same, by its own focus key.
panel.querySelector('.fix-check-again').focus();panel.querySelector('.fix-check-again').click();await tick();
out.gateRetry={...shown(),reads:wholeCalls.length};
// The results land: current, no mark, Submit free.
wholeCalls[2].resolve(copy(5));await tick();out.read={...shown(),marks:checkRefresh.size};
// A failed mark whose copy another read replaced (not current): dropped, so Check again is offered again; its Retry reads nothing.
const fresh=()=>{document.activeElement=document.body;observers.clear();};
// A successful footer Retry targets the updated counts, unless the user moved elsewhere before the reply.
showCounts=true;
for(const moved of [false,true]){
  fresh();setup({rowRev:4,heldRev:4,knownRev:5});patchDraft(receipt(CHECKED),'shift.update');draw();
  wholeCalls[0].reject(new ApiError('READ_TIMEOUT','Timed out.',0));await tick();
  footer.children[0].focus();press(footer.children[0]);await tick();
  const other=el('button',{},'Other');document.body.append(other);
  if(moved)other.focus();
  wholeCalls[1].resolve(copy(5));await tick();
  out[moved?'moved':'counts']=shown().focus;
}
showCounts=false;
fresh();setup({rowRev:4,heldRev:4,knownRev:5});patchDraft(receipt(CHECKED),'shift.update');
wholeCalls[0].reject(new ApiError('READ_UNAVAILABLE','Connection lost.',0));await tick();
const stale=checkRefresh.get('w1');scheduleCache.drafts.set('w1',{...copy(5),workspace:{...copy(5).workspace,validation_current:false}});
draw();out.replaced={...shown(),marks:checkRefresh.size};stale.retry();await tick();out.replaced.reads=wholeCalls.length;
panel.querySelector('.fix-check-again').click();out.replaced.manualChecks=[...manualChecks];
// A late failure of a read a newer one replaced (Retry) never fails the newer mark.
fresh();setup({rowRev:4,heldRev:4,knownRev:5});patchDraft(receipt(CHECKED),'shift.update');
checkRefresh.get('w1').retry();await tick();
wholeCalls[0].reject(new ApiError('READ_UNAVAILABLE','Connection lost.',0));await tick();
out.late={marks:[...checkRefresh].map(([id,m])=>[id,m.revision,m.failed]),reads:wholeCalls.length};
console.log(JSON.stringify(out));process.exit(0);
""")
    loading = 'Check finished · awaiting results'
    failed = 'Couldn’t load the check results'
    wait = {'kind': 'results', 'checkAgain': False, 'footer': {'tag': 'SPAN', 'role': 'status', 'text': loading},
            'gate': {'spinners': 1, 'checking': loading, 'warn': None, 'retry': None, 'ready': False},
            'submit': 'Waits for the check results'}
    retry = {'kind': 'results-failed', 'checkAgain': False,
             'footer': {'tag': 'BUTTON', 'role': None, 'text': failed + ' · Retry'},
             'gate': {'spinners': 0, 'checking': None, 'warn': failed, 'retry': 'Retry', 'ready': False},
             'submit': 'Waits for the check results'}
    assert got['loading'] == {**wait, 'focus': 'body'}
    assert got['failed'] == {**retry, 'focus': 'body'}
    assert got['footerRetry'] == {**wait, 'reads': 2, 'focus': {'tag': 'SPAN', 'key': 'check-results', 'text': loading, 'on': True}}
    assert got['failedAgain'] == {**retry, 'focus': {'tag': 'BUTTON', 'key': 'check-results', 'text': failed + ' · Retry', 'on': True}}
    assert got['gateRetry'] == {**wait, 'reads': 3,
                                'focus': {'tag': 'SPAN', 'key': 'check-results:gate', 'text': loading, 'on': True}}
    assert got['read']['kind'] == 'idle' and got['read']['footer'] is None and got['read']['submit'] == ''
    assert got['read']['marks'] == 0
    assert got['read']['focus']['on'] and got['read']['focus']['key'] == 'check-results:gate'
    assert 'ready to submit' in got['read']['focus']['text']
    assert got['counts'] == {'tag': 'BUTTON', 'key': 'check-results', 'text': 'Ready', 'on': True}
    assert got['moved'] == {'tag': 'BUTTON', 'key': None, 'text': 'Other', 'on': True}
    assert got['replaced'] == {'kind': 'stale', 'checkAgain': True, 'footer': None,
                               'gate': {'spinners': 0, 'checking': None, 'warn': 'Needs a check', 'retry': 'Check again', 'ready': False},
                               'submit': '', 'focus': 'body', 'marks': 0, 'reads': 1, 'manualChecks': ['w1']}
    assert got['late'] == {'marks': [['w1', 5, False]], 'reads': 2}


def test_matching_delta_supplies_whole_sessions_and_scoped_findings_while_staying_provisional(client_modules):
    got = node(
        f"const {{applyCommittedShiftRows,applyEditDelta}}=await import({json.dumps((client_modules / 'edit_delta.js').as_uri())});"
        + r"""
const s1={id:'s1',start:'2026-10-04T06:00:00Z',end:'2026-10-04T10:00:00Z',type_snapshot:{name:'Clinic A'},participants:[]};
const s2={id:'s2',start:'2026-10-05T06:00:00Z',end:'2026-10-05T10:00:00Z',type_snapshot:{name:'Clinic B'},participants:[]};
const held={workspace:{id:'w1',revision:5,status:'draft',validation_current:false,
  validation:{scope:'command_changes',findings:[{code:'OLD',shift_id:'s1'},{code:'KEEP',shift_id:'s2'}],
    coverage:[{shift_id:'s1',open:1},{shift_id:'s2',open:0}]}},
  shifts:[s1,s2],current_fingerprint:''};
// A fix action's top-level rows are abbreviated: captured label, no overlap flags.
const abbreviated={...s1,type_snapshot:{name:'Captured'},participants:[{id:'a9',person_id:'p9'}]};
const whole={...s1,type_snapshot:{name:'Current label'},participants:[{id:'a9',person_id:'p9'}],
  double_booking_conflicts:[{other_shift_id:'s7'}]};
const reply=delta=>({workspace:{id:'w1',revision:6,status:'draft'},validation:{scope:'command_changes'},
  shifts:[abbreviated],removed_shift_ids:[],health:{checked:false},delta});
const exact={base_revision:5,revision:6,current_fingerprint:'fp6',shifts:[whole],removed_shift_ids:[],
  findings:{shift_ids:['s1'],person_ids:[],items:[{code:'NEW',shift_id:'s1'}]},
  coverage:{shift_ids:['s1'],person_ids:[],items:[{shift_id:'s1',open:0,availability_basis:'x'}]}};
const pick=d=>({label:d.shifts.find(s=>s.id==='s1').type_snapshot.name,flags:d.shifts.find(s=>s.id==='s1').double_booking_conflicts?.length??0,
  findings:d.workspace.validation.findings.map(f=>f.code),coverage:d.workspace.validation.coverage,
  current:d.workspace.validation_current,fp:d.current_fingerprint});
console.log(JSON.stringify({
  exact:pick(applyCommittedShiftRows(held,reply(exact))),
  otherBase:pick(applyCommittedShiftRows(held,reply({...exact,base_revision:4}))),
  stale:pick(applyCommittedShiftRows(held,reply({...exact,stale:true}))),
  none:pick(applyCommittedShiftRows(held,reply(null))),
  // A delta never promotes a provisional copy to a current check.
  promoted:applyEditDelta(held,reply(exact)),
}));
""")
    held_rows = {'label': 'Captured', 'flags': 0, 'findings': ['OLD', 'KEEP'],
                 'coverage': [{'shift_id': 's1', 'open': 1}, {'shift_id': 's2', 'open': 0}], 'current': False, 'fp': ''}
    assert got == {
        'exact': {'label': 'Current label', 'flags': 1, 'findings': ['KEEP', 'NEW'],
                  'coverage': [{'shift_id': 's2', 'open': 0}, {'shift_id': 's1', 'open': 0}], 'current': False, 'fp': ''},
        'otherBase': held_rows,
        'stale': held_rows,
        'none': held_rows,
        'promoted': None,
    }


def test_exact_window_delta_uses_local_dates_for_unlinked_findings_and_coverage(client_modules):
    """The week starts at 22:00 UTC on the preceding day. The end of each interval is exclusive."""
    got = node(save_harness(client_modules) + r"""
setup({rowRev:4,windowRev:4,knownRev:5});
const before={start:'2026-10-03T20:00:00Z',end:'2026-10-03T22:00:00Z'};
const after={start:'2026-10-10T22:00:00Z',end:'2026-10-11T09:00:00Z'};
const crosses={...before,end:'2026-10-03T22:00:01Z'};
const last={...after,start:'2026-10-10T21:59:59Z'};
const items=[{code:'BEFORE',...before},{code:'AFTER',...after},{code:'FIRST',...crosses},{code:'LAST',...last},
  {code:'GLOBAL'},{code:'DERIVED',...after,detail:{derived_findings:[{...crosses,person_id:'p1'}]}}];
patchDraft(receipt(PENDING,{...EXACT,findings:{person_ids:['p1'],items},
  coverage:{shift_ids:['s1'],items:[before,after,crosses,last].map((r,i)=>({...r,shift_id:'s1',open:i}))}}),'shift.update');
const w=plannerMemo.window.workspace;
console.log(JSON.stringify({current:w.validation_current,findings:w.validation.findings.map(f=>f.code),
  coverage:w.validation.coverage.map(c=>c.open)}));
""")
    assert got == {'current': False, 'findings': ['FIRST', 'LAST', 'GLOBAL', 'DERIVED'], 'coverage': [2, 3]}


def test_a_window_takes_only_the_exact_findings_and_coverage_of_the_sessions_it_shows(client_modules):
    """As the server's window read lists them (workspace_detail.part): a finding naming a session shown, or naming none
    (rota-wide), and coverage of a session shown. A derived finding without its own session takes its parent's."""
    got = node(
        f"const {{applyCommittedShiftRows}}=await import({json.dumps((client_modules / 'edit_delta.js').as_uri())});"
        + r"""
const s1={id:'s1',start:'2026-10-04T06:00:00Z',end:'2026-10-04T10:00:00Z',participants:[]};
const s3={id:'s3',start:'2026-10-20T06:00:00Z',end:'2026-10-20T10:00:00Z',participants:[]};
const held=(partial,shifts)=>({...(partial?{partial:true}:{}),workspace:{id:'w1',revision:5,status:'draft',validation_current:false,
  validation:{findings:[{code:'OLD',shift_id:'s1'}],coverage:[{shift_id:'s1',open:1}]}},shifts,current_fingerprint:''});
const items=[{code:'ON',shift_id:'s1'},{code:'OFF',shift_id:'s3'},
  {code:'SPAN',shift_id:'s3',detail:{affected_shift_ids:['s3','s1']}},
  // A rota-wide finding never disappears from a window.
  {code:'WIDE',person_id:'p1'},
  // Grouped under a session outside: its abbreviated child takes that session (so stays out), a whole child names its own.
  {code:'GROUP',shift_id:'s3',detail:{derived_findings:[{code:'CHILD',rule_id:'r1'}]}},
  {code:'GROUP2',shift_id:'s3',detail:{derived_findings:[{code:'OWN',shift_id:'s1',person_id:'p1',rule_id:'r1'}]}}];
const reply={workspace:{id:'w1',revision:6,status:'draft'},validation:{scope:'command_changes'},shifts:[s1],removed_shift_ids:[],
  delta:{base_revision:5,revision:6,shifts:[s1],removed_shift_ids:[],
    findings:{shift_ids:['s1','s3'],person_ids:['p1'],items},
    coverage:{shift_ids:['s1','s3'],person_ids:[],items:[{shift_id:'s1',open:0},{shift_id:'s3',open:2}]}}};
const pick=d=>({findings:d.workspace.validation.findings.map(f=>f.code),coverage:d.workspace.validation.coverage.map(c=>c.shift_id)});
console.log(JSON.stringify({window:pick(applyCommittedShiftRows(held(true,[s1]),reply)),whole:pick(applyCommittedShiftRows(held(false,[s1,s3]),reply))}));
""")
    assert got == {
        'window': {'findings': ['ON', 'SPAN', 'WIDE', 'GROUP2'], 'coverage': ['s1']},
        'whole': {'findings': ['ON', 'OFF', 'SPAN', 'WIDE', 'GROUP', 'GROUP2'], 'coverage': ['s1', 's3']},
    }


def test_lost_connection_on_the_coalescing_check_is_never_a_stopped_check(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    on_saved = cut(source, r"\n(const checkOwed = new Map\(\);\nwindow.addEventListener\('rota-saved',.*?\n\}\);)")
    not_reached = cut(source, r'\n(class CheckNotReached extends ApiError \{.*?\n\})\n')
    got = node(modules(client_modules, ('api.js', 'ApiError,transientRead,serverRefused,serverChecking')) + app_fn(source, 'savedChecked')
        + lost_contact(source) + app_fn(source, 'checkNotReached') + not_reached + r"""
const window=new EventTarget(),knownRevision=()=>5,automatic=()=>false;
const ws={id:'w',revision:5,status:'draft'};
const save=result=>window.dispatchEvent(new CustomEvent('rota-saved',{detail:{kind:'shift.update',payload:{workspace_id:'w'},result}}));
const probeWorkers=async()=>{},workersKnown=()=>true,sayCheck=()=>{},noteCheckActivity=()=>{};
let autoCheckKey='w:5:pending',checkCancelled='',checkSync=false,checkJob=null,onCreate=()=>{},createFails=null;
const reads=[],creates=[],joined=[],stopped=[];
const get=async path=>{reads.push(path);const id=path.split('/')[3];
  if(id==='flaky')throw new ApiError('READ_UNAVAILABLE','Connection lost.',0);
  if(id==='gateway')throw new ApiError('UNEXPECTED_RESPONSE','Bad gateway.',502);
  if(id==='denied')throw new ApiError('FORBIDDEN','Not allowed.',403);
  // A server that answers and refuses (a migration pending) is not a lost connection; its database read timing out is.
  if(id==='migrating')throw new ApiError('MIGRATION_REQUIRED','Database schema is out of date.',503);
  if(id==='slow')throw new ApiError('DATABASE_READ_TIMEOUT','The database took too long.',503);
  return {job:{id,workspace_id:'w',kind:'validation',status:'running'}};};
const command=async(kind,payload,target,revision)=>{creates.push([kind,revision]);onCreate();if(createFails)throw createFails;
  return {job:{id:'shared',status:'running'}};};
const stopJob=id=>stopped.push(id);
const checkStoppable=job=>joined.push(job.id),waitCheck=async job=>job,checkEnded=job=>job;
""" + on_saved + "\n" + app_fn(source, 'runCheck') + r"""
const out={};
const outcome=p=>p.then(job=>job?.id??null,e=>[e.code,e instanceof CheckNotReached]);
// A draft edit checked in full while it saved carries this revision's check: none is owed, and an older ask is dropped.
checkOwed.set('w',{revision:4});
save({workspace:ws,validation:{valid:true,error_count:0,fingerprint:'fp5',evaluated_at:'2026-10-04T08:01:00Z'},shifts:[{id:'s1'}],removed_shift_ids:[],delta:null});
out.checkedOwed=checkOwed.has('w');
// A large pending reply without a delta still owes its check; with no job named it coalesces through job.create.
save({workspace:ws,validation:{scope:'command_changes'},shifts:[{id:'s1'}],removed_shift_ids:[],delta:null});
out.largeOwed=checkOwed.get('w');
const w={...ws,validation:{scope:'command_changes'}};
// The named job's status cannot be read (connection, gateway): joined through job.create, which coalesces onto it.
out.flaky=await outcome(runCheck(w,autoCheckKey,undefined,'flaky'));
out.gateway=await outcome(runCheck(w,autoCheckKey,undefined,'gateway'));
// Older servers name no job: job.create as before.
out.legacy=await outcome(runCheck(w,autoCheckKey));
// The connection is lost again on that fallback: not a stopped check (CheckNotReached), whatever the write's outcome.
for(const [name,error] of [['unconfirmed',new ApiError('SAVE_UNCONFIRMED','Couldn’t confirm whether it saved.',0)],
  ['uncertain',new ApiError('NETWORK_UNCERTAIN','Connection lost.',0)],['gatewayWrite',new ApiError('UNEXPECTED_RESPONSE','Bad gateway.',502)]]){
  createFails=error;out[name]=await outcome(runCheck(w,autoCheckKey,undefined,'flaky'));}
// A refusal is said as before.
createFails=new ApiError('FORBIDDEN','Not allowed.',403);out.refusedCreate=await outcome(runCheck(w,autoCheckKey,undefined,'flaky'));
// A real server's 503 refusal of job.create (the database not ready) is said as a refusal, never "Connection lost".
createFails=new ApiError('DATABASE_NOT_READY','Database schema is unavailable.',503);out.notReadyCreate=await outcome(runCheck(w,autoCheckKey,undefined,'flaky'));
createFails=null;
// The named job's status refused the same way: said, never joined through job.create; a timed-out read is joined.
out.migrating=await outcome(runCheck(w,autoCheckKey,undefined,'migrating'));
out.slow=await outcome(runCheck(w,autoCheckKey,undefined,'slow'));
out.denied=await outcome(runCheck(w,autoCheckKey,undefined,'denied'));
// Superseded while job.create is on its way: the shared job is left running, neither joined nor cancelled.
const joinedBefore=joined.length;
onCreate=()=>{autoCheckKey='w:6:pending';};
out.superseded=await outcome(runCheck(w,'w:5:pending'));
out.joinedAfterSupersede=joined.length-joinedBefore;
out.stopped=stopped;out.reads=reads.length;out.creates=creates.length;
console.log(JSON.stringify(out));
""")
    assert got == {
        'checkedOwed': False,
        'largeOwed': {'revision': 5},
        'flaky': 'shared',
        'gateway': 'shared',
        'legacy': 'shared',
        'unconfirmed': ['CHECK_NOT_REACHED', True],
        'uncertain': ['CHECK_NOT_REACHED', True],
        'gatewayWrite': ['CHECK_NOT_REACHED', True],
        'refusedCreate': ['FORBIDDEN', False],
        'notReadyCreate': ['DATABASE_NOT_READY', False],
        'migrating': ['MIGRATION_REQUIRED', False],
        'slow': 'shared',
        'denied': ['FORBIDDEN', False],
        'superseded': None,
        'joinedAfterSupersede': 0,
        'stopped': [],
        'reads': 10,
        'creates': 10,
    }


def test_auto_check_settles_a_check_not_reached_and_rejoins_once_by_reading_jobs(client_modules):
    """A lost connection is never a stopped check, and the whole rota still pending never stays "Waiting to check" for
    good: the rota's jobs are read again (never the check asked for again). Offline, only each draw asks once more
    (no request loop); answered, a check still going is joined once, and none going leaves the footer to say so."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    not_reached = cut(source, r'\n(class CheckNotReached extends ApiError \{.*?\n\})\n')
    got = node(modules(client_modules, ('api.js', 'ApiError')) + not_reached + r"""
const w={id:'w1',revision:5,status:'draft',validation:{scope:'command_changes'}},data={workspace:w,current_fingerprint:''};
const scheduleCache={drafts:new Map([['w1',{workspace:{...w},shifts:[]}]])};
let plannerMemo=null,forgotSchedule=0,redraws=0,me={id:'u1'},autoCheckKey='',autoChecking=false,checkExplicit=false,
  checkStarted=0,checkStop=null,checkCancelled='',checkUnstarted='',checkSync=false,checkJob=null,
  checkDueTimer=0,checkSettleTimer=0,renderSerial=1,renderedSerial=1,redrawOwed=false,refreshFailed=false,
  heldRenderSerial=0,drawFailure=null,checkLost='',checkRejoined='',rejoining=false,jobs=null;
const said=[],checkEndWaits=()=>false,manualRequests=new Map(),checksEnded=new Set(),checkGone='',checkTaken=new Set(),checkOwed=new Map(),checkSettled=new Map(),
  fixCache=new Map(),saveCheckClock={since:()=>0,clear:()=>{}},
  serverChecking=()=>true,workersKnown=()=>true,probeWorkers=()=>{},reprobeWorkers=()=>Promise.resolve(),
  ownSavingNow=()=>false,keepCheckRow=()=>{},forgetReads=()=>{},applyCheckDelta=()=>null,inputsMoved=()=>false,
  forgetWholeRead=()=>{},forgetDayNumbers=()=>{},checkViewDraft=()=>'w1',readAfresh=()=>{},adoptCheckActivity=()=>{},
  checkBusy=()=>false,sayChecked=()=>{said.push('checked');return Promise.resolve();},loadNavBadges=()=>Promise.resolve(),
  checkStoppable=()=>{},say=words=>said.push(words),reportError=()=>{},sessionChanged=()=>false,transientRead=()=>false,
  stoppedWords=()=>({lead:'The rota check stopped.',cause:''}),checkRefused=()=>false,CHECK_AGAIN='Check again',checkMissedStart=()=>false,
  CHECK_NOT_STARTED='Check hasn’t started',CheckJobStopped=class extends Error {};
const forgetSchedule=()=>{forgotSchedule++;};
const redraw=()=>{redraws++;return Promise.resolve();};
// The rota's job list: null while unreachable (readOutcome's "unavailable").
const jobReads=[],runs=[],failures=[],jobsOf=d=>d?.jobs||[],redrawSchedule=()=>{redraws++;};let release=null;
const readJobs=async(d,opts)=>{jobReads.push(!!opts?.fresh);return jobs?{status:'loaded',data:{jobs}}:{status:'unavailable',error:new Error('x')};};
// 'hold': a joined check followed until the test ends it (release).
const runCheck=(w,key,existing)=>{runs.push(existing?.id??'create');const f=failures.shift();
  return f==='hold'?new Promise((_,reject)=>{release=reject;}):f?Promise.reject(f):Promise.resolve(null);};
const lost=()=>new CheckNotReached(new ApiError('SAVE_UNCONFIRMED','x',0));
const tick=async()=>{for(let i=0;i<5;i++)await new Promise(r=>setImmediate(r));};
""" + app_fn(source, 'autoCheck') + app_fn(source, 'rejoinCheck') + r"""
const out={},snap=()=>({stopped:!!checkStop,checking:autoChecking,said:[...said],forgotSchedule,runs:[...runs],jobReads:[...jobReads],
  lost:checkLost,redraws});
// A refusal is said stopped, with Check again; nothing is rejoined.
failures.push(new ApiError('FORBIDDEN','Not allowed.',403));autoCheck(data);await tick();out.refused=snap();
// Lost: said as such, settled, and the jobs read once (fresh), still unreachable.
autoCheckKey='';checkStop=null;said.length=0;forgotSchedule=0;runs.length=0;redraws=0;
failures.push(lost());autoCheck(data);await tick();out.lost=snap();
// Still offline: each draw of the rota (autoCheck) asks once, and a failed read never draws again by itself.
autoCheck(data);await tick();autoCheck(data);await tick();out.offline=snap();
// Back, with no check going: found (the footer draws the jobs read), and the next draws ask nothing.
jobs=[];autoCheck(data);await tick();const found=snap();autoCheck(data);await tick();
out.found={...found,after:snap().jobReads.length};
// Another loss while a check is still going on the server: joined again, once.
autoCheckKey='';said.length=0;forgotSchedule=0;runs.length=0;jobReads.length=0;redraws=0;
jobs=[{id:'j7',kind:'validation',status:'running'}];failures.push(lost(),'hold');
autoCheck(data);await tick();out.joined=snap();
// That join loses contact too: the jobs are read again, the job is not joined twice, and the footer is drawn again.
release(lost());await tick();out.joinedOnce=snap();
console.log(JSON.stringify(out));
""")
    words = 'Connection lost. The rota check shows when the rota is read again.'
    assert got['refused'] == {'stopped': True, 'checking': False, 'said': ['The rota check stopped. Check again.'],
                              'forgotSchedule': 1, 'runs': ['create'], 'jobReads': [], 'lost': '', 'redraws': 1}
    assert got['lost'] == {'stopped': False, 'checking': False, 'said': [words], 'forgotSchedule': 1, 'runs': ['create'],
                           'jobReads': [True], 'lost': 'w1:5:pending', 'redraws': 1}
    assert got['offline'] == {**got['lost'], 'jobReads': [True, True, True]}
    assert got['found'] == {**got['offline'], 'jobReads': [True] * 4, 'lost': '', 'redraws': 2, 'after': 4}
    assert got['joined'] == {'stopped': False, 'checking': True, 'said': [words], 'forgotSchedule': 1, 'runs': ['create', 'j7'],
                             'jobReads': [True], 'lost': '', 'redraws': 2}
    assert got['joinedOnce'] == {**got['joined'], 'checking': False, 'said': [words, words], 'forgotSchedule': 2,
                                 'jobReads': [True, True], 'redraws': 4}


def test_forgetting_the_schedule_drops_retry_and_ignores_a_late_check_read_failure(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    forget = cut(source, r'\n(const forgetSchedule = .*?\n\};)\n')
    got = node(save_harness(client_modules) + forget + r"""
let publishedCache=null,scheduleEpoch=0;
const out=[];
for(const late of [false,true]){
  setup({rowRev:4,heldRev:4,knownRev:5});
  patchDraft(receipt(CHECKED),'shift.update');
  const fail=()=>wholeCalls[0].reject(new ApiError('READ_UNAVAILABLE','Connection lost.',0));
  if(!late){fail();await tick();}
  const failed=checkRefresh.get('w1').failed;
  // Sign-out and account changes forget the schedule, including callbacks holding the old draft.
  forgetSchedule();
  if(late){fail();await tick();}
  out.push({failed,retained:checkRefresh.size,redraws});
}
console.log(JSON.stringify(out));
""")
    assert got == [{'failed': True, 'retained': 0, 'redraws': 1},
                   {'failed': False, 'retained': 0, 'redraws': 0}]


def test_losing_status_after_joining_a_check_does_not_mean_the_job_stopped(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    wait = cut(source, r'\n(const waitCheck = .*?\n\};)\n')
    not_reached = cut(source, r'\n(class CheckNotReached extends ApiError \{.*?\n\})\n')
    got = node(modules(client_modules, ('api.js', 'ApiError,transientRead,serverRefused')) + not_reached + lost_contact(source)
               + wait + r"""
const checkGone='',checkSeen=()=>{},checkCancelled='',checkOwn=null;
const awaitJob=async job=>{throw job.error;};
const result=error=>waitCheck({id:'joined',error},'w1:5:pending').catch(e=>[e.code,e instanceof CheckNotReached]);
console.log(JSON.stringify([
  await result(new ApiError('READ_TIMEOUT','Timed out.',0)),
  await result(new ApiError('UNEXPECTED_RESPONSE','Bad gateway.',502)),
  await result(new ApiError('FORBIDDEN','Not allowed.',403)),
  // Polling refused by the server (a migration pending, the database not ready): the check is said stopped, as refused.
  await result(new ApiError('MIGRATION_REQUIRED','Database schema is out of date.',503)),
  await result(new ApiError('DATABASE_NOT_READY','Database schema is unavailable.',503)),
]));
""")
    assert got == [['CHECK_NOT_REACHED', True], ['CHECK_NOT_REACHED', True], ['FORBIDDEN', False],
                   ['MIGRATION_REQUIRED', False], ['DATABASE_NOT_READY', False]]


def test_committed_without_projection_forgets_the_draft_and_windows_before_any_patch(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    forget = cut(source, r'\n(const forgetSchedule = .*?\n\};)\n')
    got = node(save_harness(client_modules) + forget + r"""
let publishedCache=null,scheduleEpoch=0;
const absent={workspace:{id:'w1',revision:5,undo_change_id:'edit'},workspace_reread_required:true,
  shifts:[],removed_shift_ids:[],delta:null};
const delta={...EXACT,current_fingerprint:'fp5'};
const poison={...receipt(CHECKED,delta),workspace_reread_required:true};
const out=[];
for(const reply of [absent,poison]){
  setup({rowRev:4,heldRev:4,windowRev:4,knownRev:5,reading:4,other:4});
  const held=scheduleCache.drafts.get('w1'),win=plannerMemo.window,row=plannerMemo.page.workspaces[0];
  const applied=patchDraft(reply,'shift.update');
  if(!applied)forgetSchedule();
  out.push([applied,held.workspace.revision,win.workspace.revision,row.revision,scheduleCache.drafts.size,
    scheduleCache.windows.size,wholeReads.size,plannerMemo===null,wholeCalls.length,windowReads.length,
    applyEditDelta(held,reply),applyCommittedShiftRows(win,reply),exactEditDelta(win,reply),savedChecked(reply)]);
}
setup({rowRev:6,heldRev:6,windowRev:6,knownRev:6});
const replay=[patchDraft(poison,'workspace.undo'),scheduleCache.drafts.get('w1').workspace.revision,plannerMemo.window.workspace.revision];
// An actual empty edit can still advance the checked copy without a read.
setup({rowRev:4,heldRev:4,knownRev:5});
const empty={...receipt(CHECKED,{...delta,shifts:[]}),shifts:[]};
const control=[patchDraft(empty,'shift.update'),label(scheduleCache.drafts.get('w1')),wholeCalls.length];
console.log(JSON.stringify({out,replay,control}));
""")
    assert got['out'] == [[False, 4, 4, 4, 0, 0, 0, True, 0, 0, None, None, None, False]] * 2
    assert got['replay'] == [True, 6, 6]
    assert got['control'] == [True, {'rev': 5, 'label': 'Clinic A', 'flags': 0, 'current': True}, 0]


def fix_list_reads(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    names = ('fixCache', 'fixInputs', 'freshFix', 'readFix', 'fixKey', 'fixReading')
    reads = ''.join(cut(source, rf'\n(const {name} = [^\n]*;)\n') + '\n' for name in names)
    return reads + ''.join(app_fn(source, name) for name in ('forgetDraftFixes', 'applyFixReply', 'fixListFor', 'settleDone')) + r"""
const me={organisation:{input_revision:1}},fixFocus=null,fixPanelRota='w';
const {readFixList,forgetFixList,lastFixList,heldFixList,fixSummaryOf,fixDeltaOf,deltaWords,applyFixDelta,agrees}=await mod('fix_list.js');
"""


def test_overtaken_fix_list_read_cannot_cache_another_revision(client_modules):
    run(client_modules, fix_list_reads(client_modules) + r"""
const summary={must:0,could:0,checked_at:'2026-10-08T10:00:00Z'};
const result=(fingerprint,revision=7)=>json({workspace_id:'w',revision,causes:[],summary,fingerprint});
const draft=revision=>({workspace:{id:'w',revision,validation_current:true,validation:{fingerprint:'prior'}}});
async function race(data,{detach=false,delayedRevision=7}={}){
  const started=hold(),delayed=hold();
  let reads=0;
  globalThis.fetch=async path=>{
    assert.match(path,/workspaces\/w\/fix-list\?view=lean$/);
    if(++reads===1){started.send();return delayed.promise;}
    return result('fresh');
  };
  assert.equal(lastFixList('w'),null);
  const pending=fixListFor('w',data);
  await started.promise;
  const original=fixReading.get('w');
  assert.ok(original);
  if(detach)forgetFixList('w',6);
  api.readAfresh();
  const winner=await readFix('w');
  assert.equal(fixReading.get('w'),original);
  assert.equal(winner.revision,7);
  delayed.send(result('prior',delayedRevision));
  if(data?.workspace.revision===6&&!detach)await assert.rejects(pending,/Fix list changed/);
  else assert.equal(await pending,winner);
  assert.equal(lastFixList('w'),winner);
  assert.equal(fixReading.size,0);
  if(data?.workspace.revision===6)assert.equal(fixCache.size,0);
  else {
    assert.equal(fixCache.get('w').list,winner);
    assert.equal(await fixListFor('w',data),winner);
  }
  assert.equal(reads,2);
  forgetDraftFixes('w');
}
let fixDraws=0;
await race(draft(6));
await race(draft(6),{delayedRevision:6}); // Even a matching late response cannot make the winner fit.
await race(draft(7)); // A fresh check supersedes the old fingerprint on the same draft.
await race(null);
await race(draft(6),{detach:true}); // Detached callers still receive the newer list without caching it as revision 6.
""")


def test_replayed_fix_patch_cannot_use_a_newer_drafts_cache_key(client_modules):
    run(client_modules, fix_list_reads(client_modules) + r"""
const scheduleCache={drafts:new Map()};
let fixDraws=0;
const summary={must:0,could:0,checked_at:'2026-10-08T10:00:00Z'};
const prior={revision:6,fingerprint:'before',checked_at:summary.checked_at};
globalThis.fetch=async()=>json({workspace_id:'w',...prior,causes:[],summary});
const reply={workspace:{id:'w',revision:7},fix_list_delta:{base:prior,summary,fingerprint:'after',
  changed:[],cleared:[],new:[],lean_patch:{rows:[],patches:{},causes:[]}}};
for(const revision of [8,7]){
  await fixListFor('w',{workspace:{id:'w',revision:6}});
  const draft={workspace:{id:'w',revision}};
  scheduleCache.drafts.set('w',draft);
  applyFixReply(reply);
  if(revision===8){
    assert.equal(fixCache.size,0);
    assert.equal(lastFixList('w'),null);
  }else{
    const next=await fixListFor('w',draft);
    assert.equal(next.revision,7);
    assert.equal(next.fingerprint,'after');
    assert.equal(lastFixList('w'),next);
  }
}
""")


def test_marked_reply_invalidates_fix_lists_and_a_late_read_cannot_restore_them(client_modules):
    run(client_modules, fix_list_reads(client_modules) + r"""
let fixDraws=0,reads=0;
const older=hold(),started=hold(),summary={must:1,could:0,checked_at:'earlier'};
const result=revision=>json({workspace_id:'w',revision,causes:[],summary});
globalThis.fetch=async path=>{
  assert.match(path,/fix-list\?view=lean$/);
  if(++reads===2){started.send();return older.promise;}
  return result(reads===1?4:6);
};
const read=(revision,force=false)=>fixListFor('w',{workspace:{revision}},force);
const initial=await read(4);
assert.equal(heldFixList('w',summary),initial);
const pending=read(4,true);await started.promise;
const marked={workspace:{id:'w',revision:5},workspace_reread_required:true,fix_list:initial,
  fix_list_delta:{summary,causes:[],cleared:['old'],changed:[],new:['new']}};
assert.equal(deltaWords(marked),'');assert.equal(fixSummaryOf(marked),null);
applyFixReply(marked);
assert.equal(fixCache.size,0);assert.equal(fixReading.size,0);assert.equal(lastFixList('w'),null);
const fresh=await read(6);assert.equal(fresh.revision,6);
// The late answer is dropped: its asker gets the list read since, with no further read.
older.send(result(4));assert.equal(await pending,fresh);
applyFixReply(marked);
assert.equal(await read(6),fresh);assert.equal(lastFixList('w'),fresh);assert.equal(reads,3);
// Even the first read can be in flight when a save arrives. Its retry still checks the original draft revision.
forgetDraftFixes('w');
const first=read(6);
applyFixReply({workspace:{id:'w',revision:7},fix_list_delta:{cleared:[],changed:[],new:[]}});
globalThis.fetch=async()=>result(7);
await assert.rejects(first,/Fix list changed/);
assert.equal(lastFixList('w'),null);assert.equal(fixCache.size,0);
assert.equal((await read(7)).revision,7);
""")


RESULTS = {'words': 'Check finished · awaiting results', 'tip': 'Waits for the check results'}
NEWER = {'words': 'Newer rota information to load', 'tip': 'Waits for newer rota information', 'counts': None}
STOPPED = {'words': 'Check stopped', 'tip': 'Needs a complete check', 'counts': None}


@pytest.mark.parametrize('case,expected', [
    ('current', {'words': RESULTS['words'], 'held': False, 'tip': 'Check it first'}),
    ('receipt', {'words': RESULTS['words'], 'held': False, 'tip': 'Check it first'}),
    ('own-save', {'words': RESULTS['words'], 'held': False, 'tip': 'Check it first'}),
    ('inputs-moved', NEWER), ('receipt-inputs-moved', NEWER), ('own-save-inputs-moved', NEWER), ('stale', NEWER),
    ('stale-window', NEWER), ('own-save-unnamed-inputs', RESULTS),
    ('window', RESULTS), ('no-result', RESULTS), ('older', RESULTS), ('incomplete', RESULTS),
    ('cancelled', {'words': 'Check cancelled', 'tip': 'Waits for the check results', 'counts': None}),
    ('failed', STOPPED), ('stopped', STOPPED),
    ('unknown', {'words': 'Waiting to check', 'tip': 'Waits for the rota check', 'counts': None}),
    ('saving', None), ('superseded', None),
])
def test_a_check_that_ends_while_its_redraw_waits_stops_its_clock_and_says_how_it_ended(client_modules, case, expected):
    """#3816: with another session's editor open, the footer kept counting and Submit stayed held. Submit opens only when
    the check is of exactly the rota on screen: the same currency test that applies a check to the held copy, and the
    same inputs as the copy drawn (inputs can move on with no new rota revision)."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    got = node(PAGE + modules(client_modules,
                              ('dom.js', 'el,icon,notYet,releaseHold,focusQuietly'), ('loading.js', 'elapsed'),
                              ('edit_delta.js', 'checkOfShown'),
                              ('rule_check_api.js', 'checkingWords,waitingWord,CHECK_NOT_STARTED,CHECK_RESULTS_LOADING,CHECK_NEWER,'
                               'CHECK_NEWER_WAIT,CHECK_CANCELLED,CHECK_RESULTS_WAIT,CHECK_RESULTS_FOCUS,CHECK_INCOMPLETE,CHECK_WAIT'))
        + f"const phase={json.dumps(case)};" + r"""
const w={id:'w1',revision:5},checkUnstarted='',checkSync=false;let autoCheckKey='w1:5:pending';
const ownSavingNow=()=>phase==='saving',stepSaveBlock=()=>null,hasStepHold=()=>false,checkSuperseded=()=>phase==='superseded',checkStopFor=()=>phase==='stopped'?{}:null;
""" + app_fn(source, 'staleHealth') + app_fn(source, 'sayCheckEnded') + r"""
const line=elapsed('Checking the rota',Date.now()-90000);line.dataset.checkLine='Checking the rota';line.dataset.checkOwner=autoCheckKey;
const old=el('button',{class:'health-pill err','aria-busy':'true','aria-label':'3 must fix'},el('span',{class:'spinner'}),'3 must fix');
old.dataset.footerAct='fix-pill:err';
const overlap=el('button',{class:'health-pill warn'},'1 overlap');overlap.dataset.footerAct='overlap';
const score=el('button',{class:'health-pill neutral'},'63 score');
const footer=el('div',{class:'app-footer'},el('div',{class:'health-pills fix-pills'},old,score,line,overlap));
const submit=el('button',{'data-tip':'Check it first'},'Submit for review…');submit.dataset.stepTip='Check it first';
notYet(submit,'Waits for the rota check · 1:30',true);submit.dataset.checkHold='1';
const field=el('input',{});
document.body.append(footer,el('div',{class:'rota-decisions'},submit),field);mirror(document.body);field.focus();
// `on(fingerprint, input revision)`: a copy of revision 5 as drawn or as held.
const on=(fingerprint,input,more={})=>({workspace:{id:'w1',revision:5,status:'draft',validation:{findings:[],coverage:[]}},shifts:[],
  current_fingerprint:fingerprint,current_input_revision:input,current_availability_revision:1,...more});
// A save's reply leaves none (`receipt`), or a provisional one no check ever equals (`own-save`, its check pending).
const receipt=phase.startsWith('receipt'),own=phase.startsWith('own-save'),windowed=['window','stale-window'].includes(phase);
const shown=windowed?on('',3,{partial:true}):receipt?on('',3):on(own?'provisional':'A',3);
if(own)shown.workspace.validation.scope='command_changes';
const moved=phase.includes('inputs-moved'),print=moved?'B':'A';
const delta={kind:'complete_check',workspace_id:'w1',revision:phase==='older'?4:5,stale:phase.startsWith('stale'),partial:false,
  ...(phase==='own-save-unnamed-inputs'?{}:{current_input_revision:moved?4:3,current_availability_revision:1}),
  current_fingerprint:print,health:{summary:{}},validation:{fingerprint:print,findings:[],...(phase==='incomplete'?{}:{coverage:[]})}};
const job=['stopped','unknown'].includes(phase)?undefined
  :{id:'j1',status:['cancelled','failed'].includes(phase)?phase:'succeeded',...(['no-result','cancelled','failed'].includes(phase)?{}:{delta})};
const told=sayCheckEnded(autoCheckKey,w,job,checkOfShown(shown,job));
console.log(JSON.stringify({told,clock:/\d:\d\d/.test(footer.textContent),
  words:footer.textContent.replace('3 must fix','').replace('1 overlap','').replace('63 score',''),score:score.isConnected,overlap:overlap.isConnected,
  counts:old.isConnected?{busy:old.getAttribute('aria-busy'),label:old.getAttribute('aria-label')}:null,
  held:submit.getAttribute('aria-disabled')==='true',tip:submit.dataset.tip,ticking:'checkHold' in submit.dataset,
  focus:document.activeElement===field}));process.exit(0);
""")
    if expected is None:  # the save's own hold, or the newer revision's check, speaks for itself
        assert got['told'] is (case == 'superseded') and got['clock'] and got['held'] and got['ticking'] and got['focus']
        return
    assert got == {'told': True, 'clock': False, 'overlap': True, 'score': 'counts' not in expected, 'held': True, 'ticking': False, 'focus': True,
                   'counts': {'busy': None, 'label': '3 must fix · from the last check'}, **expected}


@pytest.mark.parametrize('status', ['needs-a-check', 'counts-and-needs-a-check', 'waiting', 'counts-and-waiting', 'stopped'])
@pytest.mark.parametrize('proof', ['current', 'newer', 'unproven'])
def test_a_draw_begun_before_the_check_ended_never_says_it_is_still_needed(client_modules, status, proof):
    """#1227: such a draw mounts after the check ended, under an open menu, with the status of the rota as it was. Its
    footer and Submit take the ended check's words, by the same proof; a stopped check's own words and action stay."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    got = node(PAGE + modules(client_modules,
                              ('dom.js', 'el,icon,notYet,releaseHold,focusQuietly'),
                              ('rule_check_api.js', 'checkingWords,waitingWord,CHECK_NOT_STARTED,CHECK_RESULTS_LOADING,CHECK_NEWER,'
                               'CHECK_NEWER_WAIT,CHECK_CANCELLED,CHECK_RESULTS_WAIT,CHECK_RESULTS_FOCUS,CHECK_INCOMPLETE,CHECK_WAIT'))
        + f"const status={json.dumps(status)},proof={json.dumps(proof)};" + r"""
const w={id:'w1',revision:5},checkUnstarted='',checkSync=false,autoCheckKey='w1:5:fp',ownSavingNow=()=>false,stepSaveBlock=()=>null,hasStepHold=()=>false,checkSuperseded=()=>false,
  checkStopFor=()=>status==='stopped'?{}:null;
""" + app_fn(source, 'staleHealth') + app_fn(source, 'resultsTarget') + app_fn(source, 'sayCheckEnded') + r"""
// The footer as schedulePage builds it for a rota without a current check.
const again=status==='stopped'?'Check stopped · Check again':'Needs a check';
const validate=el('button',{class:'health-pill warn'},icon('clock'),el('span',{class:'label'},again));validate.dataset.checkRequest='';
const pills=()=>el('div',{class:'health-pills fix-pills'},el('button',{class:'health-pill err','aria-haspopup':'dialog','aria-label':'3 must fix'},'3 must fix'));
const counts=status.startsWith('counts');
let health=status.endsWith('waiting')?(counts?pills():el('span',{class:'health-pill neutral'},'Waiting to check')):counts?staleHealth(pills(),validate):validate;
if(counts&&status.endsWith('waiting'))health.append(el('span',{class:'muted fix-checking'},'Waiting to check'));
resultsTarget(health);
const footer=el('div',{class:'app-footer'},health),submit=el('button',{},'Submit for review…');
submit.dataset.step='';submit.dataset.stepTip='Check it first';notYet(submit,'Needs a complete check',true);
document.body.append(footer,el('div',{class:'rota-decisions'},submit));mirror(document.body);
sayCheckEnded(autoCheckKey,w,status==='stopped'?undefined:{id:'j',status:'succeeded'},proof,true);
const count=footer.querySelector('.err');
console.log(JSON.stringify({words:footer.textContent.replace('3 must fix',''),count:count&&count.getAttribute('aria-label'),
  held:submit.getAttribute('aria-disabled')==='true',tip:submit.dataset.tip}));process.exit(0);
""")
    if status == 'stopped':
        assert got == {'words': 'Check stopped · Check again', 'count': None, 'held': True, 'tip': 'Needs a complete check'}
        return
    last = '3 must fix · from the last check' if status.startswith('counts') and proof != 'newer' else None
    said = NEWER if proof == 'newer' else RESULTS
    assert got == {'words': said['words'], 'count': last, 'held': proof != 'current',
                   'tip': 'Check it first' if proof == 'current' else said['tip']}


def test_inputs_that_moved_before_a_save_keep_the_checked_rota_unproven_until_it_is_read(client_modules):
    """Leave recorded while the person was typing, then their save: its reply names the newer inputs, but the page has
    not drawn that leave. A check of those inputs never proves the screen, also after a second save."""
    got = node(f"const m=await import({json.dumps((client_modules / 'edit_delta.js').as_uri())});" + r"""
const read=(input)=>({workspace:{id:'w1',revision:4,status:'draft',validation_current:true,validation:{fingerprint:'A',findings:[],coverage:[]}},
  shifts:[],health:{},current_fingerprint:'A',current_input_revision:input,current_availability_revision:1});
const save=(held,input)=>{const base=held.workspace.revision;return m.applyEditDelta(held,{workspace:{id:'w1',revision:base+1,status:'draft',
  validation:{scope:'command_changes'}},health:{},delta:{base_revision:base,revision:base+1,current_fingerprint:'provisional'+base,
  current_input_revision:input,current_availability_revision:1,shifts:[],removed_shift_ids:[]}});};
const check=(copy,input)=>m.checkOfShown(copy,{delta:{kind:'complete_check',workspace_id:'w1',revision:copy.workspace.revision,stale:false,
  current_fingerprint:'B',current_input_revision:input,current_availability_revision:1,health:{summary:{}},
  validation:{fingerprint:'B',findings:[],coverage:[]}}});
const known=save(read(3),3),missed=save(read(3),4),again=save(missed,4);
console.log(JSON.stringify({known:check(known,3),missed:check(missed,4),again:check(again,4),reread:check({...read(4),current_fingerprint:'B'},4)}));
""")
    assert got == {'known': 'current', 'missed': 'newer', 'again': 'newer', 'reread': 'current'}


def test_a_result_read_in_the_form_is_not_asked_for_again_and_keeps_its_open_part(client_modules):
    """The form checks by itself a moment after an edit: not once the button was pressed meanwhile and the result of exactly
    these values is there. Whenever a result comes anew, the part that was opened to read stays open."""
    run(client_modules, r"""
const {draftImpact}=await mod('draft_impact.js');
const form=document.createElement('form');main.append(form);
form.checkValidity=form.reportValidity=()=>true;
let asked=0,day=1,slow=null;const sent=[];
for(const list of ['people','locations','services','assignment_types'])ctx.catalogues[list]??=[];
globalThis.fetch=async(path,opts)=>{
  if(!String(path).includes('/api/planner/preview'))throw new Error('Unexpected fetch: '+path);
  asked++;sent.push(JSON.parse(opts.body).payload.day);if(slow)await slow.promise;return json({source_fingerprint:'f1',validation:{valid:false,coverage:[],findings:[{shift_id:'s9',severity:'error',message:'A place is open.'}]},impact:{changes:[]}});};
draftImpact(form,ctx,()=>({kind:'shift.update',expected_revision:4,payload:{workspace_id:'w1',shift_id:'s1',day}}),true);
const calculate=form.querySelectorAll('button').find(b=>b.textContent==='Calculate draft impact');
const answered=async()=>{await settle();while(calculate.disabled)await settle();};
await tick(50);form.dispatchEvent(new Event('change'));
calculate.click();await answered();
const rest=()=>form.querySelector('.fx-rest');
assert.equal(asked,1);assert.ok(rest(),form.textContent);
rest().open=true;
await tick(900);await answered();
assert.equal(asked,1);assert.equal(rest().open,true);
calculate.click();await answered();
assert.equal(asked,2);assert.equal(rest().open,true);
// The next edit is checked by itself, as before.
day=2;form.dispatchEvent(new Event('change'));await tick(900);await answered();
assert.equal(asked,3);assert.equal(rest().open,true);
// An edit between the press and its answer is checked too: that answer was for the values before it.
slow=hold();calculate.click();await settle();assert.equal(asked,4);
day=3;form.dispatchEvent(new Event('change'));slow.send();slow=null;await answered();
await tick(900);await answered();
assert.deepEqual(sent,[1,1,2,2,3]);assert.ok(rest(),form.textContent);
// So are values that changed without a word, once a pending check comes to them.
form.dispatchEvent(new Event('change'));calculate.click();await answered();
day=4;await tick(900);await answered();
assert.deepEqual(sent,[1,1,2,2,3,3,4]);
""")
