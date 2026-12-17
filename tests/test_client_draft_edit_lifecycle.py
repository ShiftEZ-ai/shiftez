"""Draft edit save lifecycle (issue 3816): busy impact preview never blocks or masquerades as a failed save,
competing previews abort on Save, retries reuse the same Idempotency-Key, session editors close immediately on
write acknowledgement instead of staying on Saving... during slow/failed refreshes, committed shift rows patch
large/windowed drafts immediately while keeping validation non-current until authoritative checks finish, and
obsolete prior checks never wipe a newer committed revision."""
import json

from tests.test_client_app_fragments import cut, node
from tests.test_client_read_recovery import run


def app_fn(source, name):
    return cut(source, rf'\n((?:async )?function {name}\([^\n]*\{{.*?\n\}})\n') + '\n'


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
const knownRevision=()=>5,serverChecking=v=>v?.scope==='command_changes';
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


# Issue 3846: delayed, abbreviated and fallback reads never draw an older revision or promote provisional results; a save
# checked in full says its results are loading (never Check now); a lost connection is never a stopped check.

def modules(client_modules, *names):
    return ''.join(f"const {{{names_}}}=await import({json.dumps((client_modules / module).as_uri())});"
                   for module, names_ in names)


SAVE_HARNESS = r"""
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
const redraw=async()=>{redraws++;};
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

SAVE_FUNCTIONS = ('patchDraft', 'savedChecked', 'resultsLoading', 'redrawSchedule', 'readingResults', 'refreshDraft',
                  'refreshWindow', 'dropWindowsBehind', 'behindKnown')


def save_harness(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    return (modules(client_modules, ('edit_delta.js', 'applyEditDelta,applyCommittedShiftRows,exactEditDelta'),
                    ('api.js', 'ApiError,serverChecking,transientRead'), ('rule_check_api.js', 'footerCheck'))
            + SAVE_HARNESS + ''.join(app_fn(source, name) for name in SAVE_FUNCTIONS))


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
    assert got['retry'] == {**got['failed'], 'footer': 'refreshing', 'wholeReads': 2, 'marks': [['w1', 5, False]]}
    assert got['read'] == {**got['retry'], 'footer': 'counts', 'held': current, 'marks': [], 'redraws': 2}
    fresh = {'rev': 5, 'label': 'Current label', 'flags': 1, 'current': True}
    assert got['windowSaved'] == {'footer': 'refreshing', 'marks': [['w1', 5, False]]}
    assert got['windowRead'] == {'footer': 'counts', 'held': None, 'window': fresh, 'windows': [['2026-10-04', fresh]],
                                 'row': 5, 'forgot': 1, 'reading': False, 'wholeReads': 0, 'windowReads': 1, 'marks': [],
                                 'redraws': 1, 'reports': []}
    assert got['pending'] == {'owed': {'revision': 5}, 'held': provisional, 'window': None, 'windows': [], 'row': 5,
                              'forgot': 1, 'reading': False, 'wholeReads': 1, 'windowReads': 0, 'marks': [],
                              'redraws': 0, 'reports': []}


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


def test_lost_connection_on_the_coalescing_check_is_never_a_stopped_check(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    on_saved = cut(source, r"\n(const checkOwed = new Map\(\);\nwindow.addEventListener\('rota-saved',.*?\n\}\);)")
    not_reached = cut(source, r'\n(class CheckNotReached extends ApiError \{.*?\n\})\n')
    got = node(modules(client_modules, ('api.js', 'ApiError,transientRead,serverChecking')) + app_fn(source, 'savedChecked')
        + app_fn(source, 'checkNotReached') + not_reached + r"""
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
createFails=null;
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
        'denied': ['FORBIDDEN', False],
        'superseded': None,
        'joinedAfterSupersede': 0,
        'stopped': [],
        'reads': 7,
        'creates': 8,
    }


def test_auto_check_settles_a_check_not_reached_without_saying_it_stopped(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    auto_check = app_fn(source, 'autoCheck')
    not_reached = cut(source, r'\n(class CheckNotReached extends ApiError \{.*?\n\})\n')
    got = node(modules(client_modules, ('api.js', 'ApiError')) + not_reached + r"""
const w={id:'w1',revision:5,status:'draft',validation:{scope:'command_changes'}};
const scheduleCache={drafts:new Map([['w1',{workspace:{...w},shifts:[]}]])};
let plannerMemo=null,forgotSchedule=0,redraws=0,me={id:'u1'},autoCheckKey='',autoChecking=false,checkExplicit=false,
  checkStarted=0,checkStop=null,checkCancelled='',checkUnstarted='',checkSync=false,checkJob=null,
  checkDueTimer=0,checkSettleTimer=0,renderSerial=1,renderedSerial=1,redrawOwed=false,refreshFailed=false,
  heldRenderSerial=0,drawFailure=null,failure=null;
const said=[],checksEnded=new Set(),checkGone='',checkTaken=new Set(),checkOwed=new Map(),checkSettled=new Map(),
  fixCache=new Map(),saveCheckClock={since:()=>0,clear:()=>{}},
  serverChecking=()=>true,workersKnown=()=>true,probeWorkers=()=>{},reprobeWorkers=()=>Promise.resolve(),
  ownSavingNow=()=>false,keepCheckRow=()=>{},forgetReads=()=>{},applyCheckDelta=()=>null,
  forgetWholeRead=()=>{},checkViewDraft=()=>'w1',readAfresh=()=>{},adoptCheckActivity=()=>{},
  checkBusy=()=>false,sayChecked=()=>{said.push('checked');return Promise.resolve();},loadNavBadges=()=>Promise.resolve(),
  checkStoppable=()=>{},say=words=>said.push(words),reportError=()=>{},sessionChanged=()=>false,transientRead=()=>false,
  stoppedWords=()=>({lead:'The rota check stopped.',cause:''}),checkRefused=()=>false,CHECK_AGAIN='Check again',checkMissedStart=()=>false,
  CHECK_NOT_STARTED='Check hasn’t started',CheckJobStopped=class extends Error {};
const forgetSchedule=()=>{forgotSchedule++;};
const redraw=()=>{redraws++;return Promise.resolve();};
const runCheck=()=>Promise.reject(failure);
""" + auto_check + r"""
const out={};
for(const [name,error] of [['lost',new CheckNotReached(new ApiError('SAVE_UNCONFIRMED','x',0))],['refused',new ApiError('FORBIDDEN','Not allowed.',403)]]){
  failure=error;autoCheckKey='';checkStop=null;said.length=0;forgotSchedule=0;
  autoCheck({workspace:w,current_fingerprint:''});await new Promise(r=>setImmediate(r));
  out[name]={stopped:!!checkStop,checking:autoChecking,said:[...said],forgotSchedule};
}
console.log(JSON.stringify(out));
""")
    assert got == {
        'lost': {'stopped': False, 'checking': False, 'said': ['Connection lost. The rota check shows when the rota is read again.'],
                 'forgotSchedule': 1},
        'refused': {'stopped': True, 'checking': False, 'said': ['The rota check stopped. Check again.'], 'forgotSchedule': 1},
    }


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
    got = node(modules(client_modules, ('api.js', 'ApiError,transientRead')) + not_reached + wait + r"""
const checkGone='',checkSeen=()=>{},checkCancelled='',checkOwn=null;
const awaitJob=async job=>{throw job.error;};
const result=error=>waitCheck({id:'joined',error},'w1:5:pending').catch(e=>[e.code,e instanceof CheckNotReached]);
console.log(JSON.stringify([
  await result(new ApiError('READ_TIMEOUT','Timed out.',0)),
  await result(new ApiError('FORBIDDEN','Not allowed.',403)),
]));
""")
    assert got == [['CHECK_NOT_REACHED', True], ['FORBIDDEN', False]]
