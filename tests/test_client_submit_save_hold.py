"""Unit/client tests for the unified 5-part Submit/Approve/Publish/Merge save-hold & send-boundary design:
- A. Global pending counter across all save kinds (explicit non-save allowlist), queued saves (zero gap), and draftGuard waits
- B. Per-rota unconfirmed holds with global '*' fallback, visible 'Check the rota' way out, and cross-page reconciliation
- C. Session renewal / re-auth mid-save converting pending saves to unconfirmed without hanging counters
- D. Composable hold-reasons set ('unconfirmed', 'saving', 'checking', etc.) so removing one never drops another (#3996)
- E. Honest wording (last change unconfirmed, never Submit; 'Waits for the rota check' only when checking) + send boundaries."""
import json
import subprocess
import re

import pytest

from .client_clock import CLOCK
from .test_client_app_fragments import cut, node
from .test_client_draft_edit_lifecycle import PAGE, app_fn, modules


API_HARNESS = """
globalThis.location={hash:'#schedule',origin:'http://x',pathname:'/',href:'http://x/'};
globalThis.document={cookie:'rota_csrf=fictional',querySelector:()=>null,createElement:()=>({classList:{contains:()=>false,add(){},remove(){}},setAttribute(){}})};
const store=new Map();globalThis.sessionStorage={getItem:k=>store.has(k)?store.get(k):null,setItem:(k,v)=>store.set(k,String(v)),removeItem:k=>store.delete(k)};
globalThis.localStorage=globalThis.sessionStorage;
""" + CLOCK


def run_api(client_modules, body):
    script = (
        API_HARNESS
        + f"const api=await import({json.dumps((client_modules / 'api.js').as_uri())});\n"
        + "globalThis.window=Object.assign(new EventTarget(),{setTimeout,clearTimeout});\n"
        + body
    )
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stdout + out.stderr
    return json.loads(out.stdout)


def test_global_pending_counter_covers_all_save_kinds_allowlist_and_queued_saves(client_modules):
    """Part A (P0-1): ANY non-excluded save (including shift.undo_batch, bulk common/selection,
    series.occurrence.cancel, drag, auto-schedule apply, Redo, unknown kind) holds ALL Submit/Approve/Publish/Merge
    globally from queue entry until settlement, with zero gap between back-to-back queued saves or during draftGuard."""
    got = run_api(client_modules, r"""
const J=o=>new Response(JSON.stringify(o),{headers:{'Content-Type':'application/json','X-Session-Id':'s1'}});
let held=[],sent=[],heldWaiters=[];
const waitHeld=()=>held.length?Promise.resolve():new Promise(r=>heldWaiters.push(r));
globalThis.fetch=async(p,o)=>{
  const b=o?.body?JSON.parse(o.body):null;
  if(!b)return J({identity_id:'me'});
  sent.push(b.kind);
  if(['workspace.submit','workspace.publish','workspace.approve','workspace.merge.apply','publication.changes.submit'].includes(b.kind))
    return J({workspace:{id:b.target_id||'A',revision:9}});
  return new Promise(r=>{
    held.push(()=>r(J({workspace:{id:b.payload?.workspace_id||b.target_id||'A',revision:(b.expected_revision||1)+1}})));
    heldWaiters.splice(0).forEach(w=>w());
  });
};
const tryStep=(kind,id)=>api.command(kind,{reason:'x'},id,1).then(()=>'SENT',e=>'refused:'+e.code+':'+api.unexpectedError(e));

// 1. Every save kind (including bulk items/common/selection, shift.undo_batch, series, swap, unknown) blocks ALL rotas globally.
const kinds={};
for(const [name,k,p,t] of [
  ['shift.update','shift.update',{workspace_id:'A'}],
  ['undo_add_sessions','bulk.apply',{items:[{item_kind:'shift.undo_batch',target_id:'s1',payload:{reason:'Add sessions'}}]}],
  ['bulk_items_item_kind','bulk.apply',{items:[{item_kind:'shift.create',payload:{workspace_id:'A'}}]}],
  ['bulk_common','bulk.apply',{item_kind:'shift.action',common:{workspace_id:'A'},items:[{payload:{shift_ids:['s']}}]}],
  ['bulk_selection','bulk.apply',{selection:{collection:'sessions',where:{workspace_id:'A'},include_ids:['s']},changes:[{action:'cancel'}]}],
  ['series.occurrence.cancel','series.occurrence.cancel',{series_id:'x'},'A'],
  ['swap.confirm','swap.confirm',{reason:'x'},'sw'],
  ['draft.move','draft.move',{workspace_id:'A',assignment_id:'a1'}],
  ['generation.apply','generation.apply',{workspace_id:'A',job_id:'j1'}],
  ['workspace.redo','workspace.redo',{reason:'Redo'},'A'],
  ['unknown_kind','brand.new_kind',{rota:'A'}],
]){
  const c=api.command(k,p,t,1).catch(()=>0);await waitHeld();
  kinds[name]={
    pending:api.stepPendingNow(),
    saving:api.ownSavingNow(),
    submitA:await tryStep('workspace.submit','A'),
    submitB:await tryStep('workspace.submit','B'),
    publishA:await tryStep('workspace.publish','A'),
    approveA:await tryStep('workspace.approve','A'),
    mergeA:await tryStep('workspace.merge.apply','A'),
  };
  held.splice(0).forEach(f=>f());await c;
}

// 2. Explicit UI-only allowlisted commands do NOT block Submit.
const uiSave=api.command('table_view.create',{table_key:'people',name:'v',definition:{}});await waitHeld();
const whileUiOnly={pending:api.stepPendingNow(),submitA:await tryStep('workspace.submit','A')};
held.splice(0).forEach(f=>f());await uiSave;

// 3. Back-to-back queued saves: pending count NEVER touches 0 between save 1 and save 2.
const a=api.command('shift.action',{workspace_id:'A',n:1},undefined,1);
const b=api.command('shift.action',{workspace_id:'A',n:2},undefined,1);
await waitHeld();
const gap=[];
window.addEventListener('rota-saved',()=>{
  gap.push(api.stepPendingNow(),!!api.stepSaveBlock('A'));
  queueMicrotask(()=>gap.push(api.stepPendingNow(),!!api.stepSaveBlock('A')));
},{once:true});
held.splice(0).forEach(f=>f());
await a;
const betweenSubmit=await tryStep('workspace.submit','A');
await waitHeld();
held.splice(0).forEach(f=>f());
await b;
const afterQueue={pending:api.stepPendingNow(),submitA:await tryStep('workspace.submit','A')};

// 4. draftGuard waiting on async read (/api/jobs): pending count is ALREADY > 0 while draftGuard awaits, and clears if declined.
let resolveGuard;
api.guardDraftEdits(()=>new Promise(r=>{resolveGuard=r;}));
const guarded=api.command('shift.update',{workspace_id:'A',n:9},undefined,1).catch(e=>e.code);
const duringGuard={pending:api.stepPendingNow(),submitA:await tryStep('workspace.submit','A')};
resolveGuard(false);
const guardResult=await guarded;
api.guardDraftEdits(null);
const afterDeclinedGuard={pending:api.stepPendingNow(),guardResult,submitA:await tryStep('workspace.submit','A')};

console.log(JSON.stringify({kinds,whileUiOnly,gap,betweenSubmit,afterQueue,duringGuard,afterDeclinedGuard}));
""")
    for name, res in got['kinds'].items():
        assert res['pending'] is True and res['saving'] is True, (name, res)
        for k in ('submitA', 'submitB', 'publishA', 'approveA', 'mergeA'):
            assert res[k] == 'refused:SAVE_IN_PROGRESS:false', (name, k, res[k])
    assert got['whileUiOnly'] == {'pending': False, 'submitA': 'SENT'}
    assert got['gap'] == [True, True, True, True]
    assert got['betweenSubmit'] == 'refused:SAVE_IN_PROGRESS:false'
    assert got['afterQueue'] == {'pending': False, 'submitA': 'SENT'}
    assert got['duringGuard'] == {'pending': True, 'submitA': 'refused:SAVE_IN_PROGRESS:false'}
    assert got['afterDeclinedGuard'] == {'pending': False, 'guardResult': 'PAGE_LEFT', 'submitA': 'SENT'}


def test_unconfirmed_per_rota_global_fallback_and_new_session_mid_save(client_modules):
    """Parts B & C (P0-2, P0-3):
    - Known-rota unconfirmed save blocks that rota only; unknown-rota unconfirmed save falls back to global '*'.
    - An unrelated subsequent save confirming NEVER silently clears an earlier unconfirmed hold.
    - Session renewal / adopt mid-save converts pending saves to unconfirmed and resets pending count cleanly."""
    got = run_api(client_modules, r"""
const J=o=>new Response(JSON.stringify(o),{headers:{'Content-Type':'application/json','X-Session-Id':'s1'}});
let mode='drop',held=[],heldWaiters=[];
const waitHeld=()=>held.length?Promise.resolve():new Promise(r=>heldWaiters.push(r));
globalThis.fetch=async(p,o)=>{
  const b=o?.body?JSON.parse(o.body):null;
  if(!b)return J({identity_id:'me'});
  if(['workspace.submit','workspace.publish','workspace.approve','workspace.merge.apply','publication.changes.submit'].includes(b.kind))
    return J({workspace:{id:b.target_id||'A',revision:9}});
  if(mode==='drop')throw new TypeError('connection dropped');
  return new Promise(r=>{
    held.push(()=>r(J({workspace:{id:b.payload?.workspace_id||b.target_id||'A',revision:(b.expected_revision||1)+1}})));
    heldWaiters.splice(0).forEach(w=>w());
  });
};
const tryStep=(kind,id)=>api.command(kind,{reason:'x'},id,1).then(()=>({ok:true}),e=>({ok:false,code:e.code,message:e.message}));

// 1. Known rota A drops to SAVE_UNCONFIRMED; verify zero gap at rota-save-settled and per-rota scoping.
virtualClock=true;
let settledSnap=null;
window.addEventListener('rota-save-settled',()=>{
  settledSnap={pending:api.stepPendingNow(),unconfirmedA:api.ownUnconfirmedNow('A'),blockA:api.stepSaveBlock('A')};
},{once:true});
const r1=await api.command('shift.update',{workspace_id:'A',shift_id:'s1'},undefined,1).catch(e=>e.code);
virtualClock=false;
const perRota={
  r1,settledSnap,
  unconfirmedA:api.ownUnconfirmedNow('A'),
  unconfirmedB:api.ownUnconfirmedNow('B'),
  ids:api.unconfirmedRotaIds(),
  submitA:await tryStep('workspace.submit','A'),
  publishA:await tryStep('workspace.publish','A'),
  approveA:await tryStep('workspace.approve','A'),
  mergeA:await tryStep('workspace.merge.apply','A'),
  publicationChangesA:await tryStep('publication.changes.submit','A'),
  submitB:await tryStep('workspace.submit','B'),
};

// 2. An unrelated save confirming on A does NOT clear A's earlier unconfirmed hold.
mode='hold';
const other=api.command('shift.update',{workspace_id:'A',shift_id:'s-other'},undefined,2);await waitHeld();
held.splice(0).forEach(f=>f());await other;
const afterOtherSave={unconfirmedA:api.ownUnconfirmedNow('A'),blockA:api.stepSaveBlock('A')};

// 3. clearUnconfirmedSave('A') clears A cleanly.
api.clearUnconfirmedSave('A');
const afterClearA={unconfirmedA:api.ownUnconfirmedNow('A'),submitA:await tryStep('workspace.submit','A')};

// 4. Unknown-rota command dropping to SAVE_UNCONFIRMED sets global '*' blocking BOTH A and B.
mode='drop';virtualClock=true;
const rUnknown=await api.command('brand.new_kind',{foo:'bar'}).catch(e=>e.code);
virtualClock=false;
const globalUnconfirmed={
  rUnknown,
  unconfirmedA:api.ownUnconfirmedNow('A'),
  unconfirmedB:api.ownUnconfirmedNow('B'),
  submitA:await tryStep('workspace.submit','A'),
  submitB:await tryStep('workspace.submit','B'),
};
api.clearUnconfirmedSave('A');
const afterClearGlobal={unconfirmedA:api.ownUnconfirmedNow('A'),unconfirmedB:api.ownUnconfirmedNow('B')};

// 5. P0-3: New session / probeSession().adopt() mid-save converts pending save into unconfirmed without hanging!
mode='hold';
(await api.probeSession()).adopt();
const midSave=api.command('shift.update',{workspace_id:'A',n:3},undefined,5).then(()=>'ok',e=>e.code);await waitHeld();
(await api.probeSession()).adopt();
held.splice(0).forEach(f=>f());
const midSaveEnded=await midSave;
const afterAdopt={
  midSaveEnded,
  anySaving:api.ownSavingNow(),
  checking:api.confirmingNow(),
  pending:api.stepPendingNow(),
  blockA:api.stepSaveBlock('A'),
  submitA:await tryStep('workspace.submit','A'),
};
// Another save confirming after adopt STILL keeps A unconfirmed until Check the rota clears it.
const afterSave=api.command('shift.update',{workspace_id:'A',n:4},undefined,6);await waitHeld();
held.splice(0).forEach(f=>f());await afterSave;
const afterAdoptNextSave=api.stepSaveBlock('A');
const afterAdoptReconciled=api.stepSaveBlock('A');

// 6. clearSessionState() (sign-out) clears both pending and unconfirmed cleanly.
const signOutSave=api.command('shift.update',{workspace_id:'A',n:5},undefined,7).catch(e=>e.code);await waitHeld();
api.clearSessionState();
held.splice(0).forEach(f=>f());await signOutSave;
const afterSignOut={pending:api.stepPendingNow(),saving:api.ownSavingNow(),unconfirmed:api.ownUnconfirmedNow()};

console.log(JSON.stringify({
  perRota,afterOtherSave,afterClearA,globalUnconfirmed,afterClearGlobal,
  afterAdopt,afterAdoptNextSave,afterAdoptReconciled,afterSignOut,
}));
""")
    pr = got['perRota']
    assert pr['r1'] == 'SAVE_UNCONFIRMED'
    assert pr['settledSnap']['pending'] is False and pr['settledSnap']['unconfirmedA'] is True
    assert pr['unconfirmedA'] is True and pr['unconfirmedB'] is False and pr['ids'] == ['A']
    for k in ('submitA', 'publishA', 'approveA', 'mergeA', 'publicationChangesA'):
        assert pr[k]['ok'] is False and pr[k]['code'] == 'SAVE_UNCONFIRMED'
        assert 'your last change was saved' in pr[k]['message']
    assert pr['submitB']['ok'] is True

    assert got['afterOtherSave']['unconfirmedA'] is True
    assert got['afterClearA'] == {'unconfirmedA': False, 'submitA': {'ok': True}}

    gu = got['globalUnconfirmed']
    assert gu['rUnknown'] == 'SAVE_UNCONFIRMED'
    assert gu['unconfirmedA'] is True and gu['unconfirmedB'] is True
    assert gu['submitA']['ok'] is False and gu['submitB']['ok'] is False
    assert got['afterClearGlobal'] == {'unconfirmedA': False, 'unconfirmedB': True}

    aa = got['afterAdopt']
    assert aa['midSaveEnded'] == 'SESSION_CHANGED'
    assert aa['anySaving'] is False and aa['pending'] is False
    assert aa['checking'] is False
    assert aa['blockA']['kind'] == 'unconfirmed'
    assert aa['submitA']['ok'] is False and aa['submitA']['code'] == 'SAVE_UNCONFIRMED'
    assert got['afterAdoptNextSave']['kind'] == 'unconfirmed'
    assert got['afterAdoptReconciled']['kind'] == 'unconfirmed'
    assert got['afterSignOut'] == {'pending': False, 'saving': False, 'unconfirmed': False}


def test_composable_hold_reasons_visible_way_out_and_cross_page_reconcile(client_modules):
    """Parts B, D, E (P0-2, P0-4):
    - Composable hold-reasons set: adding/removing 'saving' or 'unconfirmed' NEVER drops 'checking' (#3996)
    - 'Waits for the rota check' appears ONLY when 'checking' is active (never for non-deferring saves, Publish, Approve)
    - 'unconfirmed' displays visible 'Check the rota' button beside Submit/Approve/Publish/Merge
    - checkRotaAfterUnconfirmed reads THAT rota from any page and clears ONLY after a successful read
    - openStep (entry + post-read), holdStep (adopting fixBar holds), publishDialog (mid-read + confirm), sayCheckEnded."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    parts = (
        cut(source, r'\n(const reviewRuns = new Map\(\);\n.*?\nconst holdStep = .*?\n\};\n)')
        + '\n'
        + cut(source, r'\n(const CHECK_DEFERS = .*?\nasync function checkRotaAfterUnconfirmed\(.*?\n\})\n')
        + '\n'
        + cut(source, r'\n(async function publishDialog\(.*?\n\})\n')
    )
    got = node(PAGE + modules(client_modules,
                              ('api.js', 'ApiError,UNCONFIRMED_CHANGE_MESSAGE'),
                              ('dom.js', 'el,button,notYet,releaseHold,holdPress,addStepHold,removeStepHold,hasStepHold,stepHoldReasons,stepHoldEntry,configureStepHolds'),
                              ('loading.js', 'joinRun,dropRun'),
                              ('rule_check_api.js', 'createSaveCheckClock,CHECK_WAIT')) + r"""
const calls=[];
let view='schedule',workspaceId='w1',saveState=null,autoChecking=false,autoCheckKey='',checkAccessEpoch=1,session=1;
let unconfirmedIds=[],wholeReads=[],wholeFails=false,refreshFailed=false,pageFailed=false,readsCount=0,bootAttempt=0;
let saveError='',saveUnconfirmed=false,inPlace=true;
const WHOLE_LOADING='Loading the whole rota…';
const schedSubPage=()=>false,onSessionReset=()=>{},routeQuery=new URLSearchParams();
const CAPABILITY={COORDINATOR:'coordinator',APPROVER:'approver',PROGRAMME_LEAD:'programme_lead'};
const permits=()=>true,sessionKey=()=>session,sessionChanged=()=>false,couldntLoad=s=>s;
const checkViewDraft=()=>workspaceId,readsDone=()=>readsCount;
const checkWait=since=>since?`${CHECK_WAIT} · 0:01`:CHECK_WAIT,startTick=()=>{};
const busyLabel=s=>s+'…',confirmingNow=()=>false,forgetSchedule=()=>{calls.push(['forgetSchedule']);},paintSave=()=>{calls.push(['paintSave',saveUnconfirmed]);};
const ownSavingNow=()=>saveState?.kind==='saving';
const ownUnconfirmedNow=id=>saveState?.kind==='unconfirmed'&&(!id||id===saveState.id||saveState.id==='*');
const unconfirmedRotaIds=()=>[...unconfirmedIds],unconfirmedMark=()=>0;
const unconfirmedReceipts=()=>false,settleUnconfirmed=async()=>({saved:0,unsaved:0});
const clearUnconfirmedSave=id=>{calls.push(['clearUnconfirmed',id??'ALL']);if(!id||saveState?.id===id||saveState?.id==='*'){saveState=null;unconfirmedIds=[];}};
const stepSaveBlock=id=>saveState&&(saveState.kind==='saving'||saveState.id===id||saveState.id==='*')?{kind:saveState.kind,words:saveState.words}:null;
const notify=(msg,tone,act)=>{calls.push(['notify',msg,tone,act?.label||null]);return ()=>calls.push(['closed',msg]);};
const checkGeneration=()=>'g1',checkObserved=()=>false,manualRequests=new Map(),manualAllowed=()=>true;
const checkRequestLive=()=>true,checkSuperseded=()=>false,knowRevision=()=>{},rotaOutdated=()=>false;
const wholeRota=async(id,fresh)=>{wholeReads.push([id,fresh]);readsCount++;if(wholeFails)throw new Error('503');return {workspace:{id,revision:2}};};
const refresh=async()=>{calls.push(['refresh']);};
let onReadReview=async()=>({o:{conflict:null,drafts:[]},fix:{revision:1,summary:{}}});
const readRotaReview=async()=>await onReadReview();
const rotaReviewSummary=()=>({ack:false,gaps:0,blocked:()=>false,payload:()=>({})});
const area=()=>({input:{value:'',maxLength:0,dataset:{}},wrap:el('div')});
const routineReason=v=>v||'Routine update',plural=(n,s)=>`${n} ${s}`;
let capturedConfirm=null;
const formDialog=(title,_sub,build)=>{calls.push(['dialog',title]);const form=el('form');capturedConfirm=build(form);};
const command=async(kind)=>{calls.push(['command',kind]);return {};};
""" + parts + r"""
const w={id:'w1',name:'Draft 1',status:'draft',revision:1,validation:{fingerprint:'fp1'}};

// 1. Composable holds: 'checking' + 'unconfirmed' -> removing 'unconfirmed' leaves 'checking' intact (P0-4)!
const submitBtn=el('button',{type:'button','data-rota-step':'','data-step':'','data-step-rota':'w1','data-tip':'Submit tip'},'Submit for review…');
const publishBtn=el('button',{type:'button','data-rota-step':'','data-step-rota':'w1','data-tip':'Publish tip'},'Publish…');
const approveBtn=el('button',{type:'button','data-rota-step':'','data-step-rota':'w1','data-tip':'Approve tip'},'Approve rota');
const bar=el('div',{class:'rota-decisions'},submitBtn,publishBtn,approveBtn);
document.body.append(bar);mirror(document.body);

// Simulate fixBar/schedulePage setting a real 'checking' hold before an unconfirmed save arrives.
submitBtn.dataset.stepTip='Submit tip';
notYet(submitBtn,'Waits for the rota check · 0:02',true);submitBtn.dataset.checkHold='100';mirror(document.body);
saveState={id:'w1',kind:'unconfirmed',words:UNCONFIRMED_CHANGE_MESSAGE};unconfirmedIds=['w1'];
holdStep(submitBtn,w);
holdStep(publishBtn,{...w,status:'approved'});
holdStep(approveBtn,{...w,status:'submitted'});
mirror(document.body);
const whyText=submitBtn.parentElement.querySelector('.why-unavailable')?.textContent||'';
const hasWayOutBtn=!!submitBtn.parentElement.querySelector('button.check-rota-btn');
const holdsWithBoth=submitBtn.dataset.stepHolds;
// Now clear 'unconfirmed' (as Check the rota does) and call releaseSteps: 'checking' MUST STILL hold Submit!
saveState=null;unconfirmedIds=[];
releaseSteps(false,'w1');mirror(document.body);
const afterUnconfirmedClearedWithChecking={
  submitDisabled:submitBtn.getAttribute('aria-disabled'),
  submitHolds:submitBtn.dataset.stepHolds,
  submitTip:submitBtn.dataset.tip,
  publishDisabled:publishBtn.getAttribute('aria-disabled'),
  approveDisabled:approveBtn.getAttribute('aria-disabled'),
};
// Remove 'checking': Submit opens!
removeStepHold(submitBtn,'checking');mirror(document.body);
const afterCheckingRemoved={submitDisabled:submitBtn.getAttribute('aria-disabled'),submitHolds:submitBtn.dataset.stepHolds||null};

// 1b. #4120 'redraw' reason composition: adding 'redraw' (plain string) beside 'saving', removing 'saving' keeps 'redraw',
// removing 'redraw' unlocks open button; adding 'redraw' on an already aria-disabled button preserves 'existing';
// adding 'redraw' during an in-flight holdPress never permanently sticks as 'existing'.
addStepHold(submitBtn,'saving',{why:'Wait until your change finishes saving.',shown:true});
addStepHold(submitBtn,'redraw','The page is being updated. Try again in a moment.');
const reasonsBoth=stepHoldReasons(submitBtn);
removeStepHold(submitBtn,'saving');
const afterSavingRemovedWithCustom={disabled:submitBtn.getAttribute('aria-disabled'),reasons:stepHoldReasons(submitBtn),tip:submitBtn.dataset.tip};
removeStepHold(submitBtn,'redraw');
const afterCustomRemoved={disabled:submitBtn.getAttribute('aria-disabled'),reasons:stepHoldReasons(submitBtn)};
const heldPrimary=notYet(el('button',{type:'button'},'Add session'),'Only a Rota Coordinator can add sessions.');
addStepHold(heldPrimary,'redraw','The page is being updated. Try again in a moment.');
removeStepHold(heldPrimary,'redraw');
const afterRedrawOnStaticDisabled={disabled:heldPrimary.getAttribute('aria-disabled'),tip:heldPrimary.dataset.tip};
let finishPress;
const pressRun=new Promise(r=>{finishPress=r;});
holdPress(submitBtn,pressRun,'Checking…');
addStepHold(submitBtn,'redraw','The page is being updated. Try again in a moment.');
finishPress();await pressRun;await Promise.resolve();
const afterPressDoneRedrawStillHeld={disabled:submitBtn.getAttribute('aria-disabled'),reasons:stepHoldReasons(submitBtn)};
removeStepHold(submitBtn,'redraw');
const afterBothPressAndRedrawDone={disabled:submitBtn.getAttribute('aria-disabled'),reasons:stepHoldReasons(submitBtn),tip:submitBtn.dataset.tip};

// 2. Non-CHECK_DEFERS save shows honest saving message, NEVER 'Waits for the rota check'!
saveState={id:'w1',kind:'saving',words:'Wait until your change finishes saving.'};
applyStepSaveHolds(submitBtn,'w1');
applyStepSaveHolds(publishBtn,'w1');
applyStepSaveHolds(approveBtn,'w1');
const nonDeferTips=[submitBtn,publishBtn,approveBtn].map(b=>b.dataset.tip);
saveState=null;releaseSteps(false,'w1');

// 3. checkRotaAfterUnconfirmed from Home reads THAT rota from server; fails -> keeps unconfirmed; succeeds -> clears!
view='home';workspaceId='';
saveState={id:'w1',kind:'unconfirmed',words:UNCONFIRMED_CHANGE_MESSAGE};unconfirmedIds=['w1'];saveUnconfirmed=true;
wholeFails=true;
await checkRotaAfterUnconfirmed();
const afterFailedHomeCheck={wholeReads:[...wholeReads],stillUnconfirmed:ownUnconfirmedNow('w1'),saveUnconfirmed};
wholeFails=false;
await checkRotaAfterUnconfirmed();
const afterOkHomeCheck={wholeReads:[...wholeReads],stillUnconfirmed:ownUnconfirmedNow('w1'),saveUnconfirmed};

// 4. openStep entry + post-read + publishDialog mid-read + confirm dialog wording!
view='schedule';workspaceId='w1';calls.length=0;
saveState={id:'w1',kind:'unconfirmed',words:UNCONFIRMED_CHANGE_MESSAGE};
let readRan=false;
await openStep(w,async open=>{readRan=true;open({workspace:w,current_fingerprint:'fp1'});});
const openUnconfirmed={readRan,calls:[...calls]};

saveState=null;calls.length=0;
await openStep(w,async open=>{
  saveState={id:'w1',kind:'saving',words:'Wait until your change finishes saving.'};
  open({workspace:w,current_fingerprint:'fp1'});
});
const openAfterRead=[...calls];

saveState=null;calls.length=0;
onReadReview=async()=>{saveState={id:'w1',kind:'saving',words:'Wait until your change finishes saving.'};return {o:{conflict:null,drafts:[]},fix:{revision:1,summary:{}}};};
await publishDialog({workspace:w,current_fingerprint:'fp1'});
const midRead=[...calls];

saveState=null;calls.length=0;capturedConfirm=null;
onReadReview=async()=>({o:{conflict:null,drafts:[]},fix:{revision:1,summary:{}}});
await publishDialog({workspace:w,current_fingerprint:'fp1'});
saveState={id:'w1',kind:'unconfirmed',words:UNCONFIRMED_CHANGE_MESSAGE};
const dialogErr=await capturedConfirm().then(()=>null,e=>({code:e.code,message:e.message}));

console.log(JSON.stringify({
  whyText,hasWayOutBtn,holdsWithBoth,afterUnconfirmedClearedWithChecking,afterCheckingRemoved,
  reasonsBoth,afterSavingRemovedWithCustom,afterCustomRemoved,afterRedrawOnStaticDisabled,
  afterPressDoneRedrawStillHeld,afterBothPressAndRedrawDone,
  nonDeferTips,afterFailedHomeCheck,afterOkHomeCheck,openUnconfirmed,openAfterRead,midRead,dialogErr,
}));
process.exit(0);
""")
    assert 'Couldn’t confirm whether your last change was saved.' in got['whyText']
    assert got['hasWayOutBtn'] is True
    assert set(got['holdsWithBoth'].split(',')) == {'checking', 'unconfirmed'}
    assert got['afterUnconfirmedClearedWithChecking']['submitDisabled'] == 'true'
    assert got['afterUnconfirmedClearedWithChecking']['submitHolds'] == 'checking'
    assert 'Waits for the rota check' in got['afterUnconfirmedClearedWithChecking']['submitTip']
    assert got['afterUnconfirmedClearedWithChecking']['publishDisabled'] is None
    assert got['afterUnconfirmedClearedWithChecking']['approveDisabled'] is None
    assert got['afterCheckingRemoved'] == {'submitDisabled': None, 'submitHolds': None}
    assert set(got['reasonsBoth']) == {'saving', 'redraw'}
    assert got['afterSavingRemovedWithCustom'] == {
        'disabled': 'true', 'reasons': ['redraw'], 'tip': 'The page is being updated. Try again in a moment.'
    }
    assert got['afterCustomRemoved'] == {'disabled': None, 'reasons': []}
    assert got['afterRedrawOnStaticDisabled'] == {'disabled': 'true', 'tip': 'Only a Rota Coordinator can add sessions.'}
    assert got['afterPressDoneRedrawStillHeld'] == {'disabled': 'true', 'reasons': ['redraw']}
    assert got['afterBothPressAndRedrawDone'] == {'disabled': None, 'reasons': [], 'tip': 'Submit tip'}

    assert all('Waits for the rota check' not in t and 'Wait until your change finishes saving' in t for t in got['nonDeferTips'])

    assert got['afterFailedHomeCheck'] == {'wholeReads': [['w1', True]], 'stillUnconfirmed': True, 'saveUnconfirmed': True}
    assert got['afterOkHomeCheck'] == {'wholeReads': [['w1', True], ['w1', True]], 'stillUnconfirmed': False, 'saveUnconfirmed': False}

    assert got['openUnconfirmed']['readRan'] is False
    assert got['openUnconfirmed']['calls'] == [['notify', 'Couldn’t confirm whether your last change was saved. Check the rota before trying again.', 'info', 'Check the rota']]
    assert any(c[0] == 'notify' and 'Wait until your change finishes saving' in c[1] for c in got['openAfterRead']), got['openAfterRead']
    assert any(c[0] == 'notify' and 'Wait until your change finishes saving' in c[1] for c in got['midRead']), got['midRead']
    assert got['dialogErr']['code'] == 'SAVE_UNCONFIRMED'
    assert 'your last change was saved' in got['dialogErr']['message']


def test_approval_dialog_confirm_refuses_with_honest_change_wording(client_modules):
    """approvalDialog in governance.js checks stepSaveBlock before calling command('workspace.approve')."""
    got = node(PAGE + f"""
N.prototype.showModal=function(){{this.setAttribute('open','');}};
N.prototype.close=function(){{this.removeAttribute('open');}};
N.prototype.reportValidity=()=>true;
N.prototype.scrollIntoView=()=>{{}};
globalThis.location={{hash:'#schedule',origin:'http://x',pathname:'/',href:'http://x/'}};
globalThis.document.cookie='rota_csrf=fictional';
const store=new Map();globalThis.sessionStorage={{getItem:k=>store.has(k)?store.get(k):null,setItem:(k,v)=>store.set(k,String(v)),removeItem:k=>store.delete(k)}};
globalThis.localStorage=globalThis.sessionStorage;
{CLOCK}
let releaseSave,mode='hold';const sent=[];
globalThis.fetch=async(path,options)=>{{
  const body=options?.body?JSON.parse(options.body):null;
  sent.push(body?.kind||String(path));
  if(body?.kind==='shift.update'){{
    if(mode==='hold')return await new Promise(resolve=>{{releaseSave=()=>resolve(new Response(JSON.stringify({{workspace:{{id:'w-app',revision:2}}}}),{{headers:{{'Content-Type':'application/json'}}}}));}});
    throw new TypeError('dropped');
  }}
  return new Response(JSON.stringify({{workspace:{{id:'w-app',status:'approved',revision:3}}}}),{{headers:{{'Content-Type':'application/json'}}}});
}};
const api=await import({json.dumps((client_modules / 'api.js').as_uri())});
const gov=await import({json.dumps((client_modules / 'governance.js').as_uri())});
const ctx={{me:{{identity_id:'approver-1',organisation:{{timezone:'UTC'}},department:{{}}}},permits:()=>true,refresh:async()=>{{}}}};
const data={{
  workspace:{{id:'w-app',name:'Rota',status:'submitted',revision:2,created_by:'coord-1',last_edited_by:'coord-1'}},
  review_progress:{{can_decide:true,can_decide_as_self:true,decision_delegations:[],steps:[]}},
}};
gov.approvalDialog(ctx,data,()=>undefined);
const dlg=document.querySelector('dialog');
const form=dlg.querySelector('form');
const submitConfirm=async()=>{{
  const err=form.querySelector('[aria-live="assertive"]'),was=err.textContent;
  form.dispatchEvent(new Event('submit',{{bubbles:true,cancelable:true}}));
  await until('refusal said',()=>err.textContent&&err.textContent!==was);return err.textContent;
}};
const held=api.command('shift.update',{{workspace_id:'w-app',shift_id:'s1'}},undefined,2);
await until('save sent',()=>releaseSave);
const msgSaving=await submitConfirm();
releaseSave();await held;

mode='drop';virtualClock=true;
await api.command('shift.update',{{workspace_id:'w-app',shift_id:'s2'}},undefined,2).catch(()=>{{}});
virtualClock=false;
const msgUnconfirmed=await submitConfirm();
const approveSent=sent.filter(k=>k==='workspace.approve');
console.log(JSON.stringify({{msgSaving,msgUnconfirmed,approveSent}}));
process.exit(0);
""")
    assert 'Wait until your change finishes saving' in got['msgSaving']
    assert 'Couldn’t confirm whether your last change was saved' in got['msgUnconfirmed']
    assert got['approveSent'] == []


def test_say_check_ended_keeps_submit_held_when_unconfirmed_save_stands(client_modules):
    """sayCheckEnded (including #4137 late=true) scopes its ended-check words strictly to the 'checking' hold reason
    and never clears or overwrites 'unconfirmed', 'saving', or '#4120's 'redraw' hold."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    got = node(PAGE + modules(client_modules,
                              ('api.js', 'UNCONFIRMED_CHANGE_MESSAGE'),
                              ('dom.js', 'el,icon,notYet,releaseHold,focusQuietly,addStepHold,removeStepHold,hasStepHold,stepHoldReasons'),
                              ('loading.js', 'elapsed'),
                              ('edit_delta.js', 'checkOfShown'),
                              ('rule_check_api.js', 'checkingWords,waitingWord,CHECK_NOT_STARTED,CHECK_RESULTS_LOADING,CHECK_NEWER,'
                               'CHECK_NEWER_WAIT,CHECK_CANCELLED,CHECK_RESULTS_WAIT,CHECK_RESULTS_FOCUS,CHECK_INCOMPLETE,CHECK_WAIT')) + r"""
const w={id:'w1',revision:5},checkUnstarted='',checkSync=false;let autoCheckKey='w1:5:pending';
const ownSavingNow=()=>false,checkSuperseded=()=>false,checkStopFor=()=>null;
let blockedState={kind:'unconfirmed',words:UNCONFIRMED_CHANGE_MESSAGE};
const stepSaveBlock=id=>id==='w1'?blockedState:null;
""" + app_fn(source, 'staleHealth') + app_fn(source, 'sayCheckEnded') + r"""
const submit=el('button',{'data-tip':'Check it first'},'Submit for review…');
submit.dataset.step='';submit.dataset.stepTip='Check it first';submit.dataset.checkHold='1';
addStepHold(submit,'checking',{why:'Waits for the rota check · 1:30',shown:true});
addStepHold(submit,'unconfirmed',{why:UNCONFIRMED_CHANGE_MESSAGE,shown:true});
addStepHold(submit,'redraw','The page is being updated. Try again in a moment.');
document.body.append(el('div',{class:'rota-decisions'},submit));mirror(document.body);
const shown={workspace:{id:'w1',revision:5,status:'draft',validation:{findings:[],coverage:[]}},shifts:[],
  current_fingerprint:'A',current_input_revision:3,current_availability_revision:1};
const delta={kind:'complete_check',workspace_id:'w1',revision:5,stale:false,partial:false,
  current_input_revision:3,current_availability_revision:1,current_fingerprint:'A',
  health:{summary:{}},validation:{fingerprint:'A',findings:[],coverage:[]}};
// 1. Current check ends with late=true (#4137): removes 'checking' ONLY; 'unconfirmed' and 'redraw' remain intact!
const told=sayCheckEnded(autoCheckKey,w,{id:'j1',status:'succeeded',delta},checkOfShown(shown,{id:'j1',status:'succeeded',delta}),true);
const afterCurrent={told,disabled:submit.getAttribute('aria-disabled'),reasons:stepHoldReasons(submit),tip:submit.dataset.tip};
// 2. Non-current ('newer') check ends with late=true while 'unconfirmed' & 'redraw' stand: updates 'checking' ONLY;
// 'unconfirmed' stays top-priority until cleared, then 'checking' shows CHECK_NEWER_WAIT, then 'redraw' stays!
sayCheckEnded(autoCheckKey,w,{id:'j1',status:'succeeded',delta},'newer',true);
const withNewerAndUnconfirmed={reasons:stepHoldReasons(submit),tip:submit.dataset.tip};
removeStepHold(submit,'unconfirmed');
const afterUnconfirmedCleared={reasons:stepHoldReasons(submit),tip:submit.dataset.tip};
removeStepHold(submit,'checking');
const afterCheckingCleared={disabled:submit.getAttribute('aria-disabled'),reasons:stepHoldReasons(submit),tip:submit.dataset.tip};
console.log(JSON.stringify({afterCurrent,withNewerAndUnconfirmed,afterUnconfirmedCleared,afterCheckingCleared}));
process.exit(0);
""")
    assert got['afterCurrent']['told'] is True
    assert got['afterCurrent']['disabled'] == 'true'
    assert set(got['afterCurrent']['reasons']) == {'unconfirmed', 'redraw'}
    assert 'Couldn’t confirm whether your last change was saved' in got['afterCurrent']['tip']
    assert set(got['withNewerAndUnconfirmed']['reasons']) == {'unconfirmed', 'redraw', 'checking'}
    assert 'Couldn’t confirm whether your last change was saved' in got['withNewerAndUnconfirmed']['tip']
    assert set(got['afterUnconfirmedCleared']['reasons']) == {'redraw', 'checking'}
    assert got['afterUnconfirmedCleared']['tip'] == 'Waits for newer rota information'
    assert got['afterCheckingCleared'] == {
        'disabled': 'true', 'reasons': ['redraw'], 'tip': 'The page is being updated. Try again in a moment.'
    }


def test_step_holds_compose_with_plain_not_yet_and_release_hold_across_repeated_rounds(client_modules):
    """Plain notYet/releaseHold compose cleanly with named step holds in ALL orders across repeated rounds on the same button:
    1. plain notYet -> addStepHold('redraw') -> releaseHold -> removeStepHold('redraw') (run twice consecutively)
    2. plain notYet -> addStepHold('redraw') -> removeStepHold('redraw') -> releaseHold (run twice consecutively)
    3. addStepHold('redraw') -> plain notYet -> removeStepHold('redraw') -> releaseHold (run twice consecutively)
    Asserts aria-disabled, visible words (.why-unavailable text + sr-only/hidden), and data-tip at every step."""
    got = node(PAGE + modules(client_modules,
                              ('dom.js', 'el,notYet,releaseHold,addStepHold,removeStepHold,stepHoldReasons')) + r"""
const REDRAW='The page is being updated. Try again in a moment.';
const snap=b=>{
  const why=b.parentElement.querySelector('.why-unavailable');
  return {
    disabled:b.getAttribute('aria-disabled'),
    tip:b.dataset.tip||'',
    whyText:why?.textContent||'',
    whyVisible:!!why&&!why.hidden&&!why.classList.contains('sr-only'),
    reasons:stepHoldReasons(b),
  };
};
const mk=tip=>{
  const b=el('button',{type:'button','data-tip':tip},'Submit');
  document.body.append(el('div',{class:'rota-decisions'},b));
  mirror(document.body);
  return b;
};

// Order 1: plain notYet -> addStepHold('redraw') -> releaseHold -> removeStepHold('redraw'), TWICE on same button.
const b1=mk('Initial tip 1'), o1=[];
for(const round of [1,2]){
  const plain=`Plain hold R${round}`, rest=`Restored tip R${round}`;
  notYet(b1,plain,true);
  const s1=snap(b1);
  addStepHold(b1,'redraw',REDRAW);
  const s2=snap(b1);
  releaseHold(b1,rest);
  const s3=snap(b1);
  removeStepHold(b1,'redraw');
  const s4=snap(b1);
  o1.push({round,s1,s2,s3,s4});
}

// Order 2: plain notYet -> addStepHold('redraw') -> removeStepHold('redraw') -> releaseHold, TWICE on same button.
const b2=mk('Initial tip 2'), o2=[];
for(const round of [1,2]){
  const plain=`Plain hold R${round}`, rest=`Restored tip R${round}`;
  notYet(b2,plain,true);
  const s1=snap(b2);
  addStepHold(b2,'redraw',REDRAW);
  const s2=snap(b2);
  removeStepHold(b2,'redraw');
  const s3=snap(b2);
  releaseHold(b2,rest);
  const s4=snap(b2);
  o2.push({round,s1,s2,s3,s4});
}

// Order 3: addStepHold('redraw') -> plain notYet -> removeStepHold('redraw') -> releaseHold, TWICE on same button.
const b3=mk('Initial tip 3'), o3=[];
for(const round of [1,2]){
  const plain=`Later plain R${round}`, rest=`Final tip R${round}`;
  addStepHold(b3,'redraw',REDRAW);
  const s1=snap(b3);
  notYet(b3,plain,true);
  const s2=snap(b3);
  removeStepHold(b3,'redraw');
  const s3=snap(b3);
  releaseHold(b3,rest);
  const s4=snap(b3);
  o3.push({round,s1,s2,s3,s4});
}

console.log(JSON.stringify({o1,o2,o3}));
process.exit(0);
""")
    redraw = 'The page is being updated. Try again in a moment.'
    for r in got['o1']:
        plain, rest = f"Plain hold R{r['round']}", f"Restored tip R{r['round']}"
        assert r['s1'] == {'disabled': 'true', 'tip': plain, 'whyText': plain, 'whyVisible': True, 'reasons': []}
        assert r['s2'] == {'disabled': 'true', 'tip': redraw, 'whyText': redraw, 'whyVisible': False, 'reasons': ['existing', 'redraw']}
        # releaseHold MUST NOT open the button while 'redraw' is active, and MUST drop 'existing' so removing 'redraw' opens cleanly.
        assert r['s3'] == {'disabled': 'true', 'tip': redraw, 'whyText': redraw, 'whyVisible': False, 'reasons': ['redraw']}
        assert r['s4'] == {'disabled': None, 'tip': rest, 'whyText': '', 'whyVisible': False, 'reasons': []}

    for r in got['o2']:
        plain, rest = f"Plain hold R{r['round']}", f"Restored tip R{r['round']}"
        assert r['s1'] == {'disabled': 'true', 'tip': plain, 'whyText': plain, 'whyVisible': True, 'reasons': []}
        assert r['s2'] == {'disabled': 'true', 'tip': redraw, 'whyText': redraw, 'whyVisible': False, 'reasons': ['existing', 'redraw']}
        # Removing 'redraw' reveals the plain hold with its visible words & tip intact (even on Round 2!).
        assert r['s3'] == {'disabled': 'true', 'tip': plain, 'whyText': plain, 'whyVisible': True, 'reasons': ['existing']}
        assert r['s4'] == {'disabled': None, 'tip': rest, 'whyText': '', 'whyVisible': False, 'reasons': []}

    for r in got['o3']:
        plain, rest = f"Later plain R{r['round']}", f"Final tip R{r['round']}"
        assert r['s1'] == {'disabled': 'true', 'tip': redraw, 'whyText': redraw, 'whyVisible': False, 'reasons': ['redraw']}
        # Plain notYet while 'redraw' is active records 'existing' without displacing higher-priority 'redraw'.
        assert r['s2'] == {'disabled': 'true', 'tip': redraw, 'whyText': redraw, 'whyVisible': False, 'reasons': ['redraw', 'existing']}
        # Removing 'redraw' keeps button held under the plain notYet with its visible words & tip intact.
        assert r['s3'] == {'disabled': 'true', 'tip': plain, 'whyText': plain, 'whyVisible': True, 'reasons': ['existing']}
        assert r['s4'] == {'disabled': None, 'tip': rest, 'whyText': '', 'whyVisible': False, 'reasons': []}


CALL = re.compile(r"\b(?:request|fetch)\s*(?:<[^()]*>\s*)?\(")
# Questions about the rota, sent as POST for their size: they write nothing.
QUESTIONS = ('/lead-context`', '/adjustment-effect`')


def rota_writes(text):
    """The calls in client source that send something other than a GET to a rota's address. A call is read to its own
    closing bracket: the address and the reply's type hold brackets of their own."""
    found = []
    for call in CALL.finditer(text):
        depth, end = 1, call.end()
        while depth and end < len(text):
            depth += {'(': 1, ')': -1}.get(text[end], 0)
            end += 1
        sent = text[call.start():end]
        if '/api/workspaces/' in sent and re.search(r"method\s*:\s*['\"`](?!GET)", sent, re.I) and not any(q in sent for q in QUESTIONS):
            found.append(sent)
    return found


@pytest.mark.parametrize('write', [
    "request(`/api/workspaces/${encodeURIComponent(id)}/x`,{method:'POST'})",
    "request<T>(`/api/workspaces/${id}/x`,{method:'POST'})",
    "request<{rows:Row[];n:number}>(\n  `/api/workspaces/${encodeURIComponent(String(w.id))}/x`,\n  {body:JSON.stringify(f(x)),method: \"DELETE\"})",
    "fetch('/api/workspaces/A/x', {method: 'put'})"])
def test_a_rota_write_is_found_however_it_is_written(write):
    assert rota_writes('const a=(b);' + write + ';get(`/api/workspaces/${id}/y`);') == [write]


def test_rota_writing_workspace_requests_use_counted_path():
    """The closure reconciliation is the sole non-command rota write and must stay behind api.ts tracking."""
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    closure = (root / 'apps/web/src/closure_proposal.ts').read_text(encoding='utf-8')
    assert 'request(' not in closure and 'fetch(' not in closure
    assert 'reconcileClosures(' in closure
    for source in (root / 'apps/web/src').glob('*.ts'):
        text = source.read_text(encoding='utf-8')
        if source.name == 'api.ts':
            continue
        assert not rota_writes(text), source


def test_leave_preview_is_a_read_even_when_the_connection_drops(client_modules):
    got = run_api(client_modules, r'''
const id='A/B', input={person_ids:['p1'],kind:'recorded_leave',leave_type_id:'annual',
  start:'2026-10-04T00:00:00Z',end:'2026-10-05T00:00:00Z'};
const holds=()=>[api.ownSavingNow(),api.stepSaveBlock(id),api.ownUnconfirmedNow(id)];
let drop;
const sent=[];
globalThis.fetch=(path,options)=>new Promise((resolve,reject)=>{
  sent.push([path,options.method,JSON.parse(options.body)]);
  drop=()=>reject(new TypeError('offline'));
});
const pending=api.previewLeave(id,input).catch(e=>e.code);
const during=holds();
drop();
const outcome=await pending;
console.log(JSON.stringify({sent,during,outcome,after:holds(),input}));
''')
    assert got['sent'] == [['/api/workspaces/A%2FB/leave-preview', 'POST', got['input']]]
    assert got['during'] == got['after'] == [False, None, False]
    assert got['outcome'] == 'READ_UNAVAILABLE'


def test_reconcile_closures_direct_request_is_a_save_hold(client_modules):
    got = run_api(client_modules, r'''
const J=o=>new Response(JSON.stringify(o),{headers:{'Content-Type':'application/json','X-Session-Id':'s1'}});
let held=[];
globalThis.fetch=async(p,o)=>String(p).includes('reconcile-closures')
  ? new Promise(r=>held.push(()=>r(J({workspace:{id:'A',revision:2},applied_count:1,closed_shift_ids:['s1']}))))
  : J({identity_id:'me'});
const save=api.request('/api/workspaces/A/reconcile-closures?expected_revision=1',{method:'POST',body:'{}'});
const blocked=api.command('workspace.submit',{reason:'x'},'A',1).catch(e=>e.code);
const before=[api.ownSavingNow(),api.stepSaveBlock('A')?.kind,await blocked];
await until('closure sent',()=>held.length);
held.splice(0).forEach(f=>f()); await save;
console.log(JSON.stringify({before,after:[api.ownSavingNow(),api.stepSaveBlock('A')]}));
''')
    assert got['before'] == [True, 'saving', 'SAVE_IN_PROGRESS']
    assert got['after'] == [False, None]


def test_worker_merge_hold_survives_job_queue(client_modules):
    got = run_api(client_modules, r'''
const before=api.stepSaveBlock('A');
const release=api.beginSaveHold('workspace.merge.apply',['A']);
const held=api.stepSaveBlock('A');
release();
console.log(JSON.stringify({before,held,after:api.stepSaveBlock('A'),saving:api.ownSavingNow()}));
''')
    assert got['before'] is None
    assert got['held']['kind'] == 'saving'
    assert got['after'] is None and got['saving'] is False


def test_merge_hold_hands_over_to_unconfirmed_when_its_job_cannot_be_read(client_modules):
    """A merge job that can no longer be read has an unknown outcome: the hold ends and leaves a rota check."""
    got = run_api(client_modules, r'''
const hold=api.beginSaveHold('workspace.merge.apply',['A']);
const before=api.stepSaveBlock('A');
hold.unconfirm();
console.log(JSON.stringify({before,after:api.stepSaveBlock('A'),saving:api.ownSavingNow(),unconfirmed:api.ownUnconfirmedNow('A')}));
''')
    assert got['before']['kind'] == 'saving'
    assert got['after']['kind'] == 'unconfirmed'
    assert got['saving'] is False and got['unconfirmed'] is True


def test_closure_timeout_uses_save_budget_and_becomes_unconfirmed(client_modules):
    """The counted closure write has the ordinary 150 s budget and fails closed into an unconfirmed hold."""
    got = run_api(client_modules, r'''
globalThis.fetch=async(_p,o)=>new Promise((_resolve,reject)=>o.signal?.addEventListener('abort',()=>reject(new TypeError('aborted'))));
virtualClock=true;
const save=api.request('/api/workspaces/A/reconcile-closures?expected_revision=1',{method:'POST',body:'{}'}).catch(e=>e.code);
const result=await save;
virtualClock=false;
console.log(JSON.stringify({result,saving:api.ownSavingNow(),unconfirmed:api.ownUnconfirmedNow('A'),block:api.stepSaveBlock('A')}));
''')
    assert got['result'] == 'SAVE_UNCONFIRMED'
    assert got['saving'] is False and got['unconfirmed'] is True
    assert got['block']['kind'] == 'unconfirmed'


def test_bulk_item_target_id_scopes_unconfirmed_hold(client_modules):
    got = run_api(client_modules, r'''
const J=o=>new Response(JSON.stringify(o),{headers:{'Content-Type':'application/json','X-Session-Id':'s1'}});
globalThis.fetch=async()=>{throw new TypeError('connection dropped')};
virtualClock=true;
const result=await api.command('bulk.apply',{items:[{item_kind:'shift.undo_batch',target_id:'B',payload:{}}]}).catch(e=>e.code);
virtualClock=false;
api.clearUnconfirmedSave('A');
console.log(JSON.stringify({result,ids:api.unconfirmedRotaIds(),a:api.stepSaveBlock('A'),b:api.stepSaveBlock('B')}));
''')
    assert got['result'] == 'SAVE_UNCONFIRMED'
    assert got['ids'] == ['B']
    assert got['a'] is None and got['b']['kind'] == 'unconfirmed'


def test_unreadable_unconfirmed_rota_drops_its_hold():
    from pathlib import Path
    source = (Path(__file__).resolve().parents[1] / 'apps/web/src/app.ts').read_text(encoding='utf-8')
    assert "e.status===403||e.status===404||e.code==='NOT_FOUND'" in source
    assert 'clearUnconfirmedSave(id,since)' in source
    assert 'let unreadable:string|undefined' in source
    assert 'clearUnconfirmedSave(unreadable,since)' in source


# Replies are held by hand: `held` has each write on its way, answered with ok() or lose().
HELD_REPLIES = r"""
const J=(o,s=200)=>new Response(JSON.stringify(o),{status:s,headers:{'Content-Type':'application/json','X-Session-Id':'s1'}});
const held=[];
globalThis.fetch=(p,o)=>o?.method==='POST'?new Promise((ok,no)=>{
  held.push({respond:ok,ok:()=>ok(J({workspace:{id:'A',revision:2},
    ...(p.includes('reconcile-closures')?{applied_count:1,closed_shift_ids:['s1']}:{})})),answer:body=>ok(J(body)),lose:()=>no(new TypeError('connection lost')),
    refuse:(status=422)=>ok(J({error:{code:'SYNTHETIC',message:'Refused'}},status))});
  o.signal?.addEventListener('abort',()=>no(new DOMException('aborted','AbortError')));}):Promise.resolve(J({identity_id:'me'}));
const signInAgain=async()=>(await api.probeSession()).adopt();await signInAgain();
const events=[];for(const t of ['rota-save-pending','rota-saving','rota-saved','rota-save-settled','rota-save-failed'])
  window.addEventListener(t,e=>events.push(t+(e.detail?.code?':'+e.detail.code:'')));
const closure=()=>api.request('/api/workspaces/A/reconcile-closures?expected_revision=1',{method:'POST'}).then(()=>'ok',e=>e.code);
const kind=id=>api.stepSaveBlock(id)?.kind??null;
const mark=rotas=>api.beginSaveHold('synthetic.save',rotas).unconfirm();
"""


def test_save_lost_after_signing_in_again_marks_its_own_rota(client_modules):
    """A save still on its way when its account signed in again keeps its hold, then its rota is unconfirmed: an ordinary
    save (retained token in sendCommand) and the counted closure alike, whether the discarded reply said yes or was lost."""
    got = run_api(client_modules, HELD_REPLIES + r"""
const got=[];
for(const [name,send] of [['command',()=>api.command('shift.update',{workspace_id:'A'},undefined,1).catch(e=>e.code)],['closure',closure]])
  for(const how of ['ok','lose']){
    held.length=0;const save=send();await until('write sent',()=>held.length);
    await signInAgain();const during=[kind('A'),kind('B')];
    events.length=0;held[0][how]();const code=await save;
    got.push({name,how,during,code,after:[kind('A'),kind('B')],saving:api.ownSavingNow(),failed:events.filter(e=>e.startsWith('rota-save-failed'))});
    api.clearUnconfirmedSave();
    if(name==='closure'){api.clearSessionState();await signInAgain();}
  }
console.log(JSON.stringify(got));
""")
    assert len(got) == 4
    for r in got:
        assert r['during'] == ['saving', 'saving'], r
        assert r['after'] == ['unconfirmed', None] and r['saving'] is False, r
        if r['name'] == 'closure':
            assert r['code'] == 'SAVE_UNCONFIRMED' and r['failed'] == ['rota-save-failed:SAVE_UNCONFIRMED'], r


# The compiled restart (app.ts startAgain) and what it says of the saves, over the real api.js.
RESTART = r"""
const {SAVE_OUTCOME,SESSION_CHANGED_MESSAGE,ownSavingNow,stepSaveBlock,unsentSaves,onSessionReset,clearSessionState}=api;
let me={identity_id:'me'};const tray=[],nothing=()=>{},applyWrote=()=>true,ownSave=e=>!api.automatic(e.detail?.kind,e.detail?.payload);
const notify=words=>{const t={words,isConnected:true};tray.push(t);return ()=>{t.isConnected=false;tray.splice(tray.indexOf(t),1);};};
const typedWords=()=>[],dropHoverCard=nothing,closePopover=nothing,closeDialogs=nothing,closeDock=nothing,clearOfflineDuties=nothing,manualAccessRead=nothing,showTyped=nothing,el=nothing,note=nothing;
const NO_ROTA_ACCESS='no access',allowed=()=>false,root={replaceChildren(){tray.length=0;}},forgetSession=()=>{me=null;},boot=async()=>{me={identity_id:'me'};};
document.querySelectorAll=q=>q.startsWith('#')?[...tray]:[];
const said=async()=>{for(let i=0;i<40;i++)await new Promise(r=>setImmediate(r));return tray.map(t=>t.words).filter(w=>w!=='access');};
const update=()=>api.command('shift.update',{workspace_id:'A'},undefined,1).catch(e=>e.code);
"""


def restarted(client_modules, body):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    return run_api(client_modules, HELD_REPLIES + RESTART
                   + cut(source, r'\n(const toastsNow = .*?\nonSessionReset\(\(\) => \{ answers = \[\]; outlived = null; \}\);)\n')
                   + cut(source, r'\n(function startAgain\(said\) \{.*?\n\})\n') + body)


NOT_SENT = 'The change you were saving was not sent, so it was not saved.'


@pytest.mark.parametrize('waiting, end, first, last', [
    (1, 'ok', NOT_SENT, 'One change was saved, one was not sent.'),
    (2, 'ok', 'Two changes were not sent.', 'One change was saved, two were not sent.'),
    (1, 'refuse', NOT_SENT, 'One change was not saved, one was not sent.'),
    (1, 'lose', NOT_SENT, 'One change could not be confirmed, one was not sent. Check the page.')])
def test_a_change_waiting_behind_another_is_never_lost_without_a_word(client_modules, waiting, end, first, last):
    """Changes to one rota go one after the other. The app starts again while the first is on its way: the ones waiting
    are dropped, said at once, and never sent afterwards; the first one's answer joins them in one sentence."""
    got = restarted(client_modules, f"const waiting={waiting},end={json.dumps(end)};" + r"""
const all=[update()];for(let i=0;i<waiting;i++)all.push(update());await until('the first is sent',()=>held.length);
startAgain('access');const first=await said();held[0][end]();const codes=await Promise.all(all);
console.log(JSON.stringify({first,last:await said(),codes:[...new Set(codes)],sent:held.length}));process.exit(0);""")
    assert got == {'first': [first], 'last': [last], 'codes': ['SESSION_CHANGED'], 'sent': 1}


def test_a_closure_never_waits_and_both_ends_are_said(client_modules):
    """A closure is sent at once, beside a change of the same rota: neither is counted as waiting."""
    got = restarted(client_modules, r"""
const all=[closure(),update()];await until('both are sent',()=>held.length===2);
startAgain('access');const first=await said();held[0].refuse();held[1].ok();await Promise.all(all);
console.log(JSON.stringify([first,await said(),held.length]));process.exit(0);""")
    assert got == [[], ['One change was saved, one was not saved.'], 2]


OPENING_COMMAND = r"""
const opening={workspace_id:'A',calendar_id:'calendar',date_set_id:'dates',from_on:'2026-10-04',until_on:'2026-10-05',reason:'Synthetic reason'};
const applyOpening=client=>client.command('series.reconcile',opening,undefined,7,'preview-fingerprint',()=>true);
"""


@pytest.mark.parametrize('method', ['policy', 'manual', 'command', 'opening'])
@pytest.mark.parametrize('status,streaming', [(200, False), (200, True), (202, True), (403, False), (403, True)])
def test_restarted_closure_does_not_confirm_or_decode_a_discarded_reply(client_modules, method, status, streaming):
    got = restarted(client_modules, OPENING_COMMAND + f"const method='{method}',status={status},streaming={json.dumps(streaming)};" + r"""
const write=method==='policy'?closure():(method==='opening'?applyOpening(api):method==='manual'
  ?api.command('shift.action',{workspace_id:'A',shift_ids:['s1'],action:'cancel'},undefined,1)
  :api.command('workspace.reconcile_closures',{workspace_id:'A'},'A',1)).catch(e=>e.code);
await until('closure sent',()=>held.length);
const reply=J({},status),outcomes=[];
window.addEventListener('rota-save-outlived',e=>outcomes.push(e.detail));
let finish,reads=0,decoded=0;
const body=JSON.stringify({error:{code:'FORBIDDEN',message:'Private reply'}});
const parse=JSON.parse;
JSON.parse=(s,...args)=>{if(s===body)decoded++;return parse(s,...args);};
reply.text=async()=>{reads++;return streaming?new Promise(done=>{finish=()=>done(body);}):body;};
if(streaming){held[0].respond(reply);await until('body requested',()=>finish);}
startAgain('access');
if(streaming)finish();else held[0].respond(reply);
const code=await write;
console.log(JSON.stringify({code,words:await said(),outcomes,reads,decoded,posts:held.length,
  saved:events.includes('rota-saved')}));process.exit(0);
""")
    message = ('The change you were saving was not saved.' if status == 403 else
               'It is not known whether the change you were saving was saved. Check the page.')
    assert got == {'code': 'SESSION_CHANGED', 'words': [message], 'outcomes': [{'message': message}],
                   'reads': int(streaming), 'decoded': 0, 'posts': 1, 'saved': False}


# `edits` changes are undone together, one step each. `restart` after so many answered steps, before the next one is sent.
UNDO_RUN = r"""
for(let i=0;i<edits;i++){const saved=api.command('workspace.archive',{reason:'x'},'A',1);await until('archived',()=>held.length);held.shift().ok();await saved;}
const now=Date.now;Date.now=()=>now()+60_000;  // all were said long ago
let answered=0;const restartAfter=n=>window.addEventListener('rota-saved',()=>{if(++answered===n)queueMicrotask(()=>startAgain('access'));});
const undo=api.takeUndo(),next=async n=>{await until('step '+n+' is sent',()=>held.length===n);return held[n-1];};
"""


@pytest.mark.parametrize('edits, restart, said, sent', [
    (2, "startAgain('access');await undo.run().catch(()=>{});", 'Two changes were not sent.', 0),
    (2, "restartAfter(1);const run=undo.run().catch(()=>{});(await next(1)).ok();await run;", 'One change was saved, one was not sent.', 1),
    (3, "restartAfter(2);const run=undo.run().catch(()=>{});(await next(1)).ok();(await next(2)).ok();await run;",
     'Two changes were saved, one was not sent.', 2),
    (3, "const run=undo.run().catch(()=>{});const step=await next(1);startAgain('access');step.ok();await run;", 'One change was saved, two were not sent.', 1),
    # On its way: its own answer tells it, and it is not counted a second time.
    (2, "const run=undo.run().catch(()=>{});(await next(1)).ok();const step=await next(2);startAgain('access');step.ok();await run;", 'Two changes were saved.', 2),
    (2, "const run=undo.run().catch(()=>{});(await next(1)).ok();const step=await next(2);startAgain('access');step.refuse();await run;",
     'One change was saved, one was not saved.', 2),
    # Stopped on purpose: another approver is still to agree, so the next step was never meant to be sent.
    (2, "restartAfter(1);const run=undo.run().catch(()=>{});(await next(1)).answer({record:{id:'A',revision:2},approval:{complete:false}});await run;",
     'The change you were saving was saved.', 1)],
    ids=['before the first', 'after the first of two', 'after the second of three', 'during the first of three', 'during the last, saved', 'during the last, refused', 'stopped on purpose'])
def test_an_undo_in_steps_says_each_step_it_never_sent(client_modules, edits, restart, said, sent):
    """What counts is whether a step was handed over to be sent, whichever step it is."""
    got = restarted(client_modules, f"const edits={edits};" + UNDO_RUN + restart + r"""
console.log(JSON.stringify([await said(),held.length]));process.exit(0);""")
    assert got == [[said], sent]


def test_closure_of_a_signed_out_account_says_nothing_to_the_next_person(client_modules):
    """Signed out while a closure is on its way: neither its lost reply nor its 150 s limit marks or paints anything."""
    got = run_api(client_modules, HELD_REPLIES + r"""
const got=[];
for(const how of ['lose','limit']){
  held.length=0;const save=closure();await until('write sent',()=>held.length);
  api.clearSessionState();await signInAgain();events.length=0;
  if(how==='lose')held[0].lose();else virtualClock=true,setTimeout(()=>{},0);
  await save;virtualClock=false;
  got.push({how,events:[...events],A:kind('A'),ids:api.unconfirmedRotaIds(),any:api.ownUnconfirmedNow()});
}
console.log(JSON.stringify(got));
""")
    assert got == [{'how': how, 'events': [], 'A': None, 'ids': [], 'any': False} for how in ('lose', 'limit')]


def test_signing_in_again_ends_the_checking_words_at_once(client_modules):
    """`confirming` starts anew with the session: "Checking whether it saved…" ends while the old request goes on."""
    got = run_api(client_modules, HELD_REPLIES + r"""
const save=api.command('shift.update',{workspace_id:'A'},undefined,1).catch(e=>e.code);
await until('write sent',()=>held.length);held[0].lose();await until('checking',()=>api.confirmingNow());
await signInAgain();
const now=[api.confirmingNow(),kind('A'),api.stepSaveBlock('A').words];
virtualClock=true;setTimeout(()=>{},0);await save;virtualClock=false;
console.log(JSON.stringify({now,after:[api.confirmingNow(),kind('A')]}));
""")
    assert got['now'] == [False, 'saving', 'Wait until your change finishes saving.']
    assert got['after'] == [False, 'unconfirmed']


def test_new_global_mark_holds_a_rota_read_for_the_earlier_one(client_modules):
    """Reading X answers for the '*' mark that stood then; the next '*' in the same session holds X again."""
    got = run_api(client_modules, HELD_REPLIES + r"""
mark([]);const first=[kind('X'),kind('W')];api.clearUnconfirmedSave('X');const read=[kind('X'),kind('W')];
mark([]);console.log(JSON.stringify({first,read,again:[kind('X'),kind('W')]}));
""")
    assert got == {'first': ['unconfirmed'] * 2, 'read': [None, 'unconfirmed'], 'again': ['unconfirmed'] * 2}


def test_discarded_write_is_known_to_have_been_sent_without_giving_the_next_account_its_receipt(client_modules):
    got = run_api(client_modules, HELD_REPLIES + r"""
const write=api.command('shift.copy',{workspace_id:'A',reason:'Synthetic'},undefined,1).catch(e=>e);
await until('copy sent',()=>held.length);
api.clearSessionState();events.length=0;held[0].ok();
const error=await write,requests=[];
globalThis.fetch=async path=>{requests.push(path);return J({status:'committed',result:{}});};
console.log(JSON.stringify({code:error.code,unsent:api.neverSent(error),saved:await api.savedAfterAll(error),
  requests,events,held:kind('A')}));
""")
    assert got == {'code': 'SESSION_CHANGED', 'unsent': False, 'saved': False, 'requests': [], 'events': [], 'held': None}


CHECK_FRAGMENT = r'\n(let unconfirmedSaid = .*?\nasync function checkRotaAfterUnconfirmed\(.*?\n\})\n'
CHECK_STUBS = r"""
const {sessionKey,unconfirmedRotaIds,unconfirmedMark,clearUnconfirmedSave,ownUnconfirmedNow,unconfirmedReceipts,settleUnconfirmed,sessionChanged,ApiError}=api;
let saveError='',saveUnconfirmed=false,inPlace=true,refreshFailed=false,pageFailed=false,bootAttempt=0,workspaceId='X',during=()=>{},reads=0,unreadable=false;
const checkViewDraft=()=>workspaceId,forgetSchedule=()=>{},paintSave=()=>{},settleRefusal=()=>{},releaseSteps=()=>{},holdSteps=()=>{};
const notify=()=>{},couldntLoad=x=>x,readsDone=()=>reads,refresh=async()=>{await null;if(!workspaceId)during();reads++;};
const wholeRota=async()=>{during();if(unreadable)throw new ApiError('NOT_FOUND','gone',404);};
"""


@pytest.mark.parametrize('where', ['rota', 'unreadable', 'home'])
@pytest.mark.parametrize('renew', [False, True])
def test_a_check_overtaken_by_a_new_start_clears_nothing(client_modules, where, renew):
    """The rota answered, was no longer readable, or (on a page without one) the refresh was the reading, after the page
    started again for other roles: the save stays unconfirmed, with its words and the hold, until the next check."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    got = run_api(client_modules, HELD_REPLIES + CHECK_STUBS.replace('releaseSteps=()=>{}', 'releaseSteps=()=>{released++;}') + "let saveErrorIn=null,released=0;\n" + cut(source, CHECK_FRAGMENT)
                  + f"const where={json.dumps(where)},renew={json.dumps(renew)};" + r"""
workspaceId=where==='home'?'':'X';unreadable=where==='unreadable';mark(where==='home'?[]:['X']);saveError='Couldn’t confirm';saveUnconfirmed=true;
const restart=renew?(await api.probeSession()).adopt:()=>bootAttempt++;
during=()=>{restart();during=()=>{};};const now=()=>[kind('X'),saveError,saveUnconfirmed,released];
await checkRotaAfterUnconfirmed(workspaceId||undefined);const overtaken=now();await checkRotaAfterUnconfirmed(workspaceId||undefined);
console.log(JSON.stringify([overtaken,now()]));process.exit(0);""")
    assert got == [['unconfirmed', 'Couldn’t confirm', True, 0], [None, '', False, 1]]


def test_a_save_lost_during_the_closure_receipt_check_needs_its_own_check(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    got = run_api(client_modules, HELD_REPLIES + CHECK_STUBS + "let saveErrorIn=null;\n" + cut(source, CHECK_FRAGMENT) + r"""
const write=closure();await until('closure sent',()=>held.length);held[0].lose();const code=await write;
const requests=[];
globalThis.fetch=async path=>{
  requests.push(path.split('/')[2]);
  if(path.startsWith('/api/workspaces/'))return J({workspace:{id:'A',revision:2}});
  mark([]);
  return J({status:'committed',result:{workspace:{id:'A',revision:2},applied_count:1,closed_shift_ids:['s1']}});
};
await checkRotaAfterUnconfirmed('A');const first=kind('A');
await checkRotaAfterUnconfirmed('A');
console.log(JSON.stringify({code,requests,first,after:kind('A'),elsewhere:kind('B'),posts:held.length}));
""")
    assert got == {'code': 'SAVE_UNCONFIRMED', 'requests': ['workspaces', 'commands'], 'first': 'unconfirmed',
                   'after': None, 'elsewhere': 'unconfirmed', 'posts': 1}


def test_read_answered_before_a_mark_never_clears_it(client_modules):
    """Check the rota: a save marked unconfirmed after the read started stands ('*' and the rota's own mark, on a rota, on
    one no longer readable and on a page without one); the next check, started after the mark, clears it."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    got = run_api(client_modules, HELD_REPLIES + CHECK_STUBS + "let saveErrorIn=null;\n" + cut(source, CHECK_FRAGMENT) + r"""
const got=[];
for(const [where,rotas] of [['rota',[]],['rota',['X']],['unreadable',['X']],['home',[]]]){
  workspaceId=where==='home'?'':'X';unreadable=where==='unreadable';mark(where==='home'?[]:['X']);
  during=()=>{during=()=>{};mark(rotas);};
  await checkRotaAfterUnconfirmed(workspaceId||undefined);const old=kind('X');
  await checkRotaAfterUnconfirmed(workspaceId||undefined);got.push([where,rotas.length,old,kind('X')]);api.clearUnconfirmedSave();
}
console.log(JSON.stringify(got));
""")
    assert got == [['rota', 0, 'unconfirmed', None], ['rota', 1, 'unconfirmed', None],
                   ['unreadable', 1, 'unconfirmed', None], ['home', 0, 'unconfirmed', None]]


def test_footer_says_a_refused_save_while_another_is_unconfirmed(client_modules):
    """A refused save is said in the footer although '*' stands; once its dialog closes, the unconfirmed one is said again
    (unless the rota in view was checked)."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    got = run_api(client_modules, HELD_REPLIES + CHECK_STUBS + r"""
// The sign-in over a kept page is never the window a save was refused in, though it stands on top.
const cover=new EventTarget();let dialogs=[];document.querySelectorAll=q=>q.includes(':not(.login-resume)')?dialogs:[...dialogs,cover];
const {automatic}=api,ownSave=()=>true;
""" + cut(source, CHECK_FRAGMENT) + cut(source, r"\n(let saveErrorIn = null;\nwindow\.addEventListener\('rota-save-failed'.*?)\nwindow\.setInterval") + r"""
const footer=()=>[saveUnconfirmed,saveError],refuse=()=>window.dispatchEvent(new CustomEvent('rota-save-failed',{detail:{kind:'shift.action',code:'INVALID',message:'Refused'}}));
const closed=()=>{const d=new EventTarget();dialogs=[d];return ()=>{dialogs=[];d.dispatchEvent(new Event('close'));};};
mark([]);const marked=footer();let close=closed();refuse();const refused=footer();close();const again=footer();
await checkRotaAfterUnconfirmed('X');const checked=footer();close=closed();refuse();const later=footer();close();
const end=footer(),W=kind('W'),overlap=[];
for(const where of ['rota','unreadable','home']){
  workspaceId=where==='home'?'':'X';unreadable=where==='unreadable';
  mark([]);close=closed();during=refuse;
  await checkRotaAfterUnconfirmed(workspaceId||undefined);
  const afterRead=footer();close();overlap.push([where,afterRead,footer()]);
}
console.log(JSON.stringify({marked,refused,again,checked,later,end,W,overlap}));
""")
    assert got['marked'][0] is True and 'Couldn’t confirm' in got['marked'][1]
    assert got['refused'] == [False, 'Refused'] and got['again'] == got['marked']
    assert got['checked'] == [False, ''] and got['later'] == [False, 'Refused'] and got['end'] == [False, '']
    assert got['W'] == 'unconfirmed'
    assert got['overlap'] == [[where, [False, 'Refused'], [False, '']] for where in ('rota', 'unreadable', 'home')]


@pytest.mark.parametrize('late_ms', [0, 60])
def test_applied_merge_holds_steps_until_its_job_has_ended(client_modules, late_ms):
    """An apply is followed to its end through a page left, a new sign-in and a server down past the retry window; its
    hold offers Cancel merge and ends when the job succeeded, failed or was cancelled. A job that cannot be read any more
    leaves a rota check, and a sign-out leaves nothing."""
    source = (client_modules / 'drafts.js').read_text(encoding='utf-8')
    got = run_api(client_modules, f"const LATE={late_ms};" + r"""
const J=(o,s=200)=>new Response(JSON.stringify(o),{status:s,headers:{'Content-Type':'application/json','X-Session-Id':'s1'}});
let status='queued',down=false,polls=0;const sent=[];
globalThis.fetch=async(p,o)=>{
  const b=o?.body?JSON.parse(o.body):null;if(b)sent.push(b.kind);
  if(b?.kind==='workspace.merge.apply'){await answerLate(LATE);status='queued';return J({job:{id:'j1',status}});}
  if(b?.kind==='job.cancel'){status='cancelled';return J({});}
  if(String(p).startsWith('/api/jobs/j1/status')){polls++;
    if(down)return J({error:{code:'SERVICE_UNAVAILABLE',message:'x'}},503);
    if(status==='gone')return J({error:{code:'NOT_FOUND',message:'x'}},404);
    return J({job:{id:'j1',status,error_code:status==='failed'?'MERGE_CONFLICT':null}});}
  if(String(p)==='/api/jobs/j1')return J({job:{result:{merged:true}}});
  return J({identity_id:'me'});
};
const {get,background,command,sessionChanged,onSessionChange,awaitJob,ApiError,beginSaveHold,UNCONFIRMED_MESSAGE}=api;
const STAGE={checking:'Checking'},elapsed=()=>null,reportError=e=>{throw e;};
""" + cut(source, r'\n(function mergeFailed\(.*?\nasync function mergeJob\(.*?\n\})\n') + r"""
const more=async n=>{const at=polls;await until('more job reads',()=>polls>=at+n);};
const signInAgain=async()=>(await api.probeSession()).adopt();await signInAgain();
virtualClock=true;const got={};
for(const end of ['succeeded','failed','cancelled','gone','signed out']){
  const seen=[],look=()=>{const b=api.stepSaveBlock('A');seen.push(b&&[b.kind,b.way?.label??null]);};
  const done=mergeJob('workspace.merge.apply',{},{id:'A'},1,()=>{}).then(r=>r,e=>e.code);
  await until('way out offered',()=>api.stepSaveBlock('A')?.way);look();
  await more(2);api.leavePage();await more(2);look();
  await signInAgain();await more(2);look();
  const at=clock;down=true;await until('retry window over',()=>clock>at+400_000);look();down=false;
  if(end==='signed out')api.clearSessionState();else if(end==='cancelled')await api.stepSaveBlock('A').way.run();else status=end;
  const result=await done;look();got[end]={seen,result,saving:api.ownSavingNow()};api.clearUnconfirmedSave();
  if(end==='signed out')await signInAgain();
}
virtualClock=false;console.log(JSON.stringify({got,sent}));
""")
    held = [['saving', 'Cancel merge']] * 4
    results = {'succeeded': {'merged': True}, 'failed': 'MERGE_CONFLICT', 'cancelled': 'CANCELLED', 'gone': 'SAVE_UNCONFIRMED', 'signed out': None}
    for end, result in results.items():
        after = ['unconfirmed', None] if end == 'gone' else None
        assert got['got'][end] == {'seen': [*held, after], 'result': result, 'saving': False}, end
    assert got['sent'].count('job.cancel') == 1
    assert got['sent'].count('workspace.merge.apply') == len(results)  # each answered in time, however late: never sent again


def test_closure_sends_its_key_and_is_known_as_an_own_save(client_modules):
    """The server refuses a write without an Idempotency-Key, and its live update names that key: it is sent, known as
    the page's own (ownChange) and in 'rota-saved' with what the reply says. A live update waits for the reply meanwhile."""
    got = run_api(client_modules, r"""
const seen=[];let sent,answer;
globalThis.fetch=(p,o)=>{sent=o.headers.get('Idempotency-Key');return new Promise(r=>{answer=()=>r(new Response(JSON.stringify(
  {workspace:{id:'A',revision:2},applied_count:1,closed_shift_ids:['s1'],activity:7,inputs_moved:true}),{headers:{'Content-Type':'application/json'}}));});};
window.addEventListener('rota-saved',e=>{const d=e.detail;
  seen.push([d.key===sent,d.activity,d.result.inputs_moved,d.rotas,d.replayed,api.ownChange({command:d.key})]);});
const save=api.reconcileClosures('A',new URLSearchParams({expected_revision:'1'}));
await until('closure sent',()=>answer);
const during=[api.savingNow(),api.ownChange({command:sent})];answer();await save;
console.log(JSON.stringify({length:sent?.length,during,seen,after:api.savingNow()}));
""")
    assert got == {'length': 36, 'during': [True, False], 'seen': [[True, 7, True, ['A'], False, True]], 'after': False}


def test_a_reason_behind_the_one_said_leaves_its_button_alone_and_never_becomes_the_buttons_own_tip(client_modules):
    """A redraw waiting for a press joins a merge's hold: the merge's words and its Cancel are not drawn again (a press or
    the focus on Cancel would be lost). An edit's check that joins a waiting redraw never takes the redraw's words for the
    button's own tip."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    got = node(PAGE + modules(client_modules,
                              ('dom.js', 'el,addStepHold,removeStepHold,hasStepHold')) + r"""
const workspaceId='w1',checkViewDraft=()=>workspaceId,saveCheckClock={start:()=>100},checkWait=()=>'Waits for the rota check';
""" + cut(source, r'\n(const holdCheckSteps = .*?\n\};)\n') + r"""
const REDRAW='The page is being updated. Try again in a moment.',b=el('button',{type:'button'},'Submit');
Object.assign(b.dataset,{step:'',stepRota:'w1',tip:'Submit tip'});
document.body.append(el('div',{class:'rota-decisions'},b));mirror(document.body);
const cancel=el('button',{type:'button'},'Cancel merge');
addStepHold(b,'saving',{why:'Drafts are being merged.',shown:true,more:[' ',cancel]});mirror(document.body);
const words=b.parentElement.querySelector('.why-unavailable'),draw=words.replaceChildren;let drawn=0;
words.replaceChildren=(...nodes)=>{drawn++;return draw.apply(words,nodes);};
addStepHold(b,'redraw',REDRAW);const beside=[drawn,b.dataset.tip];
removeStepHold(b,'redraw');beside.push(drawn,b.dataset.tip);
removeStepHold(b,'saving');beside.push(b.getAttribute('aria-disabled'),b.dataset.tip);
const tips=[];
for(let round=0;round<2;round++){
  addStepHold(b,'redraw',REDRAW);holdCheckSteps();removeStepHold(b,'redraw');tips.push(b.dataset.tip);
  removeStepHold(b,'checking');tips.push(b.dataset.tip);
}
console.log(JSON.stringify({beside,tips}));
""")
    merging = 'Drafts are being merged.'
    assert got['beside'] == [0, merging, 0, merging, None, 'Submit tip']
    assert got['tips'] == ['Waits for the rota check', 'Submit tip'] * 2


def test_an_undo_or_redo_under_way_holds_every_step(client_modules):
    """The top bar's Undo (undoLatestDraft), a message's Undo and a Redo hold Submit, Approve, Publish and Merge like any
    other save: from the press, while it waits behind another save, until its reply. A lost reply, or one that comes after
    signing in again, leaves the rota unconfirmed."""
    got = run_api(client_modules, HELD_REPLIES + r"""
const steps=['workspace.submit','workspace.approve','workspace.publish','workspace.merge.apply'],got={},slow=fetch;
globalThis.fetch=(p,o)=>steps.includes(JSON.parse(o?.body||'{}').kind)?Promise.resolve(J({})):slow(p,o);  // a step sent is answered at once
const press=async()=>{const all=new Set();for(const k of steps)all.add(await api.command(k,{reason:'x'},'A',1).then(()=>'SENT',e=>e.code));return [...all];};
const next=()=>until('write sent',()=>held.length),went=send=>send().then(()=>'ok',()=>0);
const ways={bar:()=>api.undoLatestDraft('A',{id:'e1',revision:1,own:false}),message:()=>api.command('workspace.undo',{reason:'Undo',undo_of:'e1'},'A',1),
  redo:()=>api.redoDraft({id:'A',revision:1})};
for(const [name,send] of Object.entries(ways)){
  const row=got[name]={};
  let save=went(send);row.pressed=kind('A');await next();row.steps=await press();held.shift().ok();await save;row.done=[kind('A'),...await press()];
  const first=api.command('shift.action',{workspace_id:'A'},undefined,1);save=went(send);await next();
  window.addEventListener('rota-saved',()=>{row.queued=kind('A');},{once:true});held.shift().ok();await first;await next();held.shift().ok();await save;
  save=went(send);await next();await signInAgain();row.signedInAgain=[kind('A')];held.shift().ok();await save;row.signedInAgain.push(kind('A'));api.clearUnconfirmedSave();
  save=went(send);await next();held.shift().lose();await until('checking',()=>api.confirmingNow());
  virtualClock=true;setTimeout(()=>{},0);const drop=async()=>{while(virtualClock){held.splice(0).forEach(h=>h.lose());await new Promise(r=>setImmediate(r));}};void drop();
  await save;virtualClock=false;row.lost=kind('A');api.clearUnconfirmedSave();
}
console.log(JSON.stringify(got));process.exit(0);
""")
    row = {'pressed': 'saving', 'steps': ['SAVE_IN_PROGRESS'], 'done': [None, 'SENT'], 'queued': 'saving',
           'signedInAgain': ['saving', 'unconfirmed'], 'lost': 'unconfirmed'}
    assert got == {'bar': row, 'message': row, 'redo': row}


def test_a_refusal_that_may_wait_for_a_redraw_leaves_no_listener_behind(client_modules):
    """orHeld ends with the refresh, or at once when that refresh waits for a press (dom.ts). Either way, and when the
    refresh fails, it listens no longer."""
    got = node(PAGE + modules(client_modules, ('dom.js', 'el,orHeld,setBehind')) + r"""
const listening=new Set(),add=window.addEventListener.bind(window),remove=window.removeEventListener.bind(window);
window.addEventListener=(type,run,...o)=>{if(type==='page-behind')listening.add(run);return add(type,run,...o);};
window.removeEventListener=(type,run,...o)=>{if(type==='page-behind')listening.delete(run);return remove(type,run,...o);};
const got={};
for(let i=0;i<3;i++)await orHeld(Promise.resolve());
got.ended=listening.size;
got.failed=await orHeld(Promise.reject(new Error('Refused'))).then(()=>'',e=>e.message);got.afterFailure=listening.size;
const waits=orHeld(new Promise(()=>{}));got.meanwhile=listening.size;
const part=el('div');setBehind(part,true);await waits;got.told=listening.size;
await orHeld(new Promise(()=>{}));got.already=listening.size;
setBehind(part,false);console.log(JSON.stringify(got));process.exit(0);
""")
    assert got == {'ended': 0, 'failed': 'Refused', 'afterFailure': 0, 'meanwhile': 1, 'told': 0, 'already': 0}


@pytest.mark.parametrize('body', [
    "{items:[{target_id:'p1'},{target_id:'p2'}],item_kind:'catalogue.update',common:{catalogue:'people'}}",
    "{items:[{item_kind:'rule.propose',target_id:'p1',payload:{}}]}",
])
def test_an_unconfirmed_bulk_edit_of_records_holds_every_rota_and_names_none(client_modules, body):
    """As the same edit sent for one record: a person's or a rule's id is never read as a rota's."""
    got = run_api(client_modules, r'''
globalThis.fetch=async()=>{throw new TypeError('connection dropped')};
virtualClock=true;
const result=await api.command('bulk.apply',''' + body + r''').catch(e=>e.code);
virtualClock=false;
console.log(JSON.stringify({result,ids:api.unconfirmedRotaIds(),a:api.stepSaveBlock('A')?.kind}));
''')
    assert got == {'result': 'SAVE_UNCONFIRMED', 'ids': [], 'a': 'unconfirmed'}


@pytest.mark.parametrize('then,noted', [('signed out', False), ('signed out, another person', False),
    ('signed out, the same person', True), ('signed in again over the page', True)])
def test_a_lost_edit_is_remembered_for_its_own_person_only(client_modules, then, noted):
    """An edit still on its way when the session ends, and lost after it: who sent it is told that it may be stored; the
    next person is not."""
    got = run_api(client_modules, f"const then={json.dumps(then)};" + r'''
let lose,sent,who='first';const onItsWay=new Promise(r=>{sent=r;});
globalThis.fetch=async path=>path==='/api/me'
  ?new Response(JSON.stringify({identity_id:who,department:{id:'d1'}}),{headers:{'Content-Type':'application/json','X-Session-Id':'session of '+who}})
  :new Promise((_ok,no)=>{lose=()=>no(new TypeError('connection dropped'));sent();});
await api.request('/api/me');
const edit=api.command('shift.update',{workspace_id:'A',shift_id:'s1'},undefined,4).catch(e=>e.code);
await onItsWay;const before=api.mayLackOwnSave('A',4);
if(then==='signed in again over the page')(await api.probeSession()).adopt();
else{api.clearSessionState();if(then.endsWith('person')){if(then.includes('another'))who='second';await api.request('/api/me');}}
lose();await edit;api.clearUnconfirmedSave('A');  // the page has read the rota since; a window opened before has not
console.log(JSON.stringify({before,after:api.mayLackOwnSave('A',4),newer:api.mayLackOwnSave('A',5)}));
''')
    assert got == {'before': False, 'after': noted, 'newer': False}
