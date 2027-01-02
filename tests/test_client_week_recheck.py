"""Exercise the compiled Week press, mounted footer and live job wait together."""
import json

import pytest

from .test_client_app_fragments import cut
from .test_client_server_checking import run


def recheck(client_modules, **scenario):
    app = (client_modules / 'app.js').read_text(encoding='utf-8')
    callers = '\n'.join(cut(app, pattern) for pattern in (
        r'\n(function savedChecked\(.*?\n\})\n',
        r'\n(let autoCheckKey = .*?\nconst checkStalled = [^\n]+)',
        r'\n(const checkBusy = .*?\nconst DONE_JOB = [^\n]+)',
        r'\n(let checkDueTimer.*?\nfunction workerEvidence\(.*?\n\})\n',
        r'\n(function workerSummary\(.*?\nasync function runManualCheck\(.*?\n\})\n',
        r'\n(const issuesDraft = .*?\nfunction autoCheck\(.*?\n\})\n',
        r'\n(const jobsOf = .*?;\nconst confirmedJobs = .*?;)\n',
        r'\n(async function readJobs\(.*?\n\})\n',
        r'\n(function plannerFieldBusy\(.*?\n\})\n',
    ))
    mounted = cut(app,
                  r'\n +(const d = draftData;.*?autoCheck\(d, check\);\n +\}\)\);)')
    return run(client_modules, f"""
const scenario = {json.dumps(scenario)};
const {{applyCheckDelta}} = await import(
  {json.dumps((client_modules / 'edit_delta.js').as_uri())});
""" + r"""
const {ApiError,automatic,awaitJob,forgetReads,freshBackground,get,knownRevision,
  ownSavingNow,probeWorkers,
  readAfresh,reprobeWorkers,rotaMeta,serverChecking,serverRefused,
  sessionChanged,sessionKey,transientRead,workersKnown}=a;
const {createSaveCheckClock,checkBoundMs,checkCancellable,checkEndedStopped,
  checkUnfinished,checkMissedStart}=r;
const {frame=100,health=350,save=false,cancel,reset,newer,
  queued=false,proof=1,wake='j'}=scenario;
let now=0,seq=0;
const timers=new Map(),at=(when,fn)=>{timers.set(++seq,{when,fn});return seq};
Date.now=()=>1e12+now;
globalThis.setTimeout=(fn,ms)=>at(now+ms,fn);
globalThis.clearTimeout=id=>timers.delete(id);
const later=when=>new Promise(resolve=>at(when,resolve));
const requestAnimationFrame=fn=>at(frame,fn);
async function advance(end){
  for(;;){
    await new Promise(resolve=>setImmediate(resolve));
    const next=[...timers].sort((a,b)=>a[1].when-b[1].when)[0];
    if(!next||next[1].when>end)break;
    timers.delete(next[0]);now=next[1].when;next[1].fn();
  }
}
const noop=()=>{},yes=()=>true,no=()=>false;
document.querySelector=()=>null;
let me={identity_id:'u'},workspaceId='w',view='schedule',
  renderSerial=1,renderedSerial=1,seenActivity=1,
  refreshFailed=false,redrawOwed=false,heldRenderSerial=0,
  seenAt='',latestRender=Promise.resolve();
const routeParts=[],schedSubPage=no,CAPABILITY={COORDINATOR:'coordinator'},
  permits=yes,editableDraft=yes,fixPanelRota='',
  saveCheckClock=createSaveCheckClock(),fixCache=new Map(),
  scheduleCache={drafts:new Map()},deferredPulse=null,
  forgetDayNumbers=noop,forgetWholeRead=noop,sayCheck=noop,
  sayCancel=noop,sayChecked=noop,loadNavBadges=noop,
  markProposal=noop,reportError=e=>{throw e};
const w={id:'w',revision:1,status:'draft',validation_current:false,
  validation:save?{scope:'command_changes'}:{}};
const data={workspace:w,current_fingerprint:'fp',partial:!save};
let plannerMemo=save?null:{id:'w',window:data},
  lastJobs={id:'w',activity:1,outcome:{status:'empty',data:{jobs:[]}}};
if(save)scheduleCache.drafts.set('w',data);
const job={id:'j',kind:'validation',status:queued?'queued':'running',workspace_id:'w'};
const validation={fingerprint:'fp',evaluated_at:'2026-01-01T00:00:00Z',
  findings:[],coverage:[]};
const done={...job,status:'succeeded',delta:{kind:'complete_check',
  workspace_id:'w',revision:1,stale:false,
  partial:false,validation,health:{summary:{}}}};
const gets=[],proofs=[],healths=[],commands=[],reads=[],watches=[],patches=[];
const command=async kind=>{commands.push(kind)};
const takeOverJob=async id=>{
  commands.push('take:'+id);return {cancelled:false,job:{...job,status:'running'}}};
const reply=body=>new Response(JSON.stringify(body));
globalThis.fetch=async path=>{
  if(path==='/health/service'){healths.push(now);
    if(now<health)await later(health);return reply({})}
  if(path==='/api/workspaces/w/summary?view=worker'){
    proofs.push(now);
    return reply({workspace_id:'w',revision:proof,worker_liveness:'running',
      worker_heartbeat_max_age_seconds:10});
  }
  if(path.startsWith('/api/jobs?')){
    const status=new URL(path,'https://example.org').searchParams.get('status');
    return reply({jobs:status===job.status?[job]:[]});
  }
  if(path==='/api/jobs/j/status'){
    gets.push(now);const live=now<40;
    if(!live&&now<370)await later(370);
    return reply({job:live?{...job,status:'running'}:done});
  }
  if(path==='/api/workspaces/w?view=compact'){
    reads.push(now);
    return reply({workspace:now<40?w:{...w,validation,validation_current:true}});
  }
  throw Error(path);
};
""" + callers + r"""
const forgetSchedule=()=>{plannerMemo=null};
const redraw=async()=>{
  renderedSerial=++renderSerial;
  if(scheduleCache.drafts.get('w')?.workspace.validation_current)patches.push(now);
  if(!plannerMemo&&!save)await rotaMeta('w');
};
async function refresh(quiet){
  const draft=true,draftData={...data,...await rotaMeta('w')},
    viewPanel={isConnected:true},mySerial=++renderSerial;
  renderedSerial=mySerial;
  if(quiet)return;
""" + mounted + r"""
}
window.addEventListener('job-subscriptions-changed',()=>
  watches.push([now,...a.watchedJobs()]));
const pulse=id=>window.dispatchEvent(new CustomEvent('jobs-changed',{detail:[id]}));
if(save){
  window.dispatchEvent(new CustomEvent('rota-saved',{detail:{
    kind:'shift.update',payload:{workspace_id:'w'},
    result:{workspace:w,delta:{revision:1,validation_job_id:'j'}}}}));
  autoCheck(data);
}else void runManualCheck(w);
at(5,()=>pulse('j'));
at(340,()=>pulse(wake));
if(cancel)at(cancel,()=>cancelCheck(autoCheckKey,'j'));
if(reset)at(reset,()=>{
  me=null;autoChecking=false;autoCheckKey='';checkJob=null;
  checksFollowed.clear();workerReads.clear();jobWorkers.clear();
  a.clearSessionState();
  if(scenario.rejoin){
    me={identity_id:'new'};
    autoCheck(data,job);
    at(380,()=>{out.canCancel=checkCancelShown(autoCheckKey);pulse('j')});
  }
});
if(newer)at(newer,()=>{plannerMemo.window={workspace:{...w,revision:2}}});
await advance(60000);
Object.assign(out,{gets,reads,proofs,healths,commands,watches,patches,
  ended:[...checksEnded.keys()],
  remaining:[timers.size,checksFollowed.size,a.watchedJobs().length]});
""")


@pytest.mark.parametrize(('frame', 'health'), [(100, 330), (100, 350), (345, 350)])
def test_week_footer_keeps_the_manual_check_wait(client_modules, frame, health):
    # The live wake can precede the health answer or the footer itself.
    got = recheck(client_modules, frame=frame, health=health)
    assert got['reads'] == [0, 370], got
    assert got['gets'] == [5, 340]
    assert got['proofs'] == got['healths'] == [frame]
    assert got['watches'] == [[0, 'j'], [370]]
    assert got['ended'] == ['j'] and got['commands'] == got['patches'] == []
    assert got['remaining'] == [0, 0, 0]


def test_unclaimed_week_check_finishes_before_mount(client_modules):
    got = recheck(client_modules, frame=380)
    assert got['reads'] == [0, 370] and got['gets'] == [5, 340]
    assert got['healths'] == got['proofs'] == got['commands'] == []
    assert got['remaining'] == [0, 0, 0]


def test_unrelated_wake_keeps_the_original_validation_poll(client_modules):
    got = recheck(client_modules, wake='other')
    # The 5 ms progress read advanced the original wait to its 1 s target.
    assert got['gets'] == [5, 1000] and got['reads'] == [0, 1000]
    assert got['watches'] == [[0, 'j'], [1000]]


@pytest.mark.parametrize(('health', 'gets'), [(0, [0, 5, 340]), (350, [350])])
def test_named_save_keeps_its_lookup_and_delta(client_modules, health, gets):
    got = recheck(client_modules, save=True, health=health)
    assert got['gets'] == gets and got['patches'] == [370]
    assert got['reads'] == got['commands'] == []
    assert got['remaining'] == [0, 0, 0]


def test_worker_winning_queued_takeover_is_followed_once(client_modules):
    got = recheck(client_modules, queued=True)
    assert got['proofs'] == [0] and got['commands'] == ['take:j']
    assert got['gets'] == [5, 340] and got['reads'] == [0, 370]
    assert got['watches'] == [[0, 'j'], [370]]


@pytest.mark.parametrize(('change', 'gets', 'commands'), [
    ({'cancel': 120}, [5], ['job.cancel']),
    ({'cancel': 355}, [5, 340], ['job.cancel']),
    ({'reset': 345}, [5, 340], []),
    ({'newer': 350}, [5, 340], []),
])
def test_abandoned_week_wait_does_not_refresh(change, gets, commands, client_modules):
    got = recheck(client_modules, **change)
    assert got['reads'] == [0] and got['patches'] == []
    assert got['gets'] == gets and got['commands'] == commands
    assert got['remaining'] == [0, 0, 0]


def test_cancel_requires_worker_proof_for_this_revision(client_modules):
    got = recheck(client_modules, proof=2, cancel=120)
    assert got['commands'] == [] and got['proofs'] == [100]
    assert got['gets'] == [5, 340] and got['reads'] == [0, 370]


def test_reset_during_status_read_cannot_settle_same_job_in_new_session(client_modules):
    got = recheck(client_modules, reset=345, rejoin=True)
    assert got['canCancel'] is True
    assert got['gets'] == [5, 340, 380] and got['reads'] == [0, 380]
    assert got['proofs'] == [100, 345] and got['remaining'] == [0, 0, 0]
