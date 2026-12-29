"""app.ts behaviours run from the compiled app.js in Node: app.js boots the whole app on import, so (as in
test_perf_frontend_audit.py) the functions under test are cut from the compiled source and run with controlled I/O.
A cut that no longer matches fails loudly (the regex finds nothing), never silently."""
import json
import re
import subprocess

import pytest

from .test_client_bidi import DOM_GLOBALS


def cut(source, pattern):
    found = re.findall(pattern, source, re.S)
    assert len(found) == 1, f'{pattern!r} matched {len(found)} times in the compiled app.js'
    return found[0]


def live_state(source):
    """What onPulse and refreshOnce remember between runs, as compiled: a harness that cuts either starts from it."""
    names = ('const ownActivities', 'const inputSaves', 'const NO_INPUTS', 'const heardRotas', 'let refreshHeard',
             'let heldUntold', 'let streamBack', 'let seenAt', 'const followedEnd')
    return AGAIN + 'let billingOnly=()=>false;\n' + '\n'.join([*(cut(source, rf'\n({name} = [^\n]*;)\n') for name in names), read_again(source)]) + '\n'


# The pause before the page is read again (read_again.ts), without its clock: `AGAIN_RUNS()` is the pause running out.
AGAIN = 'let againOn=false;const again={failed(){againOn=true;},paused:()=>againOn,anew(){againOn=false;},read(){againOn=false;},later(){againOn=true;},during:p=>p,trying:()=>false,failing:()=>againOn,back(){againOn=false;return true;},shown(){}};'


def read_again(source):
    """What a failed read owes, and what ends it, as compiled."""
    return '\n'.join([cut(source, r'\n(let againAll = [^\n]*;)\n'), cut(source, r'\n(const readAgain = .*? \};)\n'), cut(source, r'\n(const againRead = .*? \};)\n'), cut(source, r'\n(const againAnew = [^\n]*;)\n'), cut(source, r'\n(const againBack = [^\n]*;)\n'),
                      cut(source, r'\n(const readingAgain = .*?return read;\s*\};)\n'),
                      'const AGAIN_RUNS=' + cut(source, r'\nconst again = readAgainAfter\((\(\) => \{.*?\n\})\);\n').replace('() => {', '() => {againOn=false;', 1) + ';'])


def node(script):
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stdout + out.stderr
    return json.loads(out.stdout)


# No button is held down and no person's panel is open: refreshOnce as compiled finds no press to wait for, nothing marked
# as out of date (dom.ts) and no panel to bring up to date.
NO_PRESS = r"""
const frameKey=()=>JSON.stringify([me.identity_id,me.roles]),pressing=()=>false,behind=new Map(),setBehind=()=>{},endPresses=()=>{},
  pressEnds=async()=>{throw new Error('waited for a press that is not there');},payWhenFree=()=>{},personPanel=null;
"""


def test_audit_feed_renders_rule_names_and_versions(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    words = cut(source, r'\n(const AUDIT_NOUN = .*?\nfunction auditWords\(.*?\n\})\n')
    feed = cut(source, r'\n(function auditFeed\(.*?\n\})\n')
    setup = f"""
const {{AUDIT_ACTION_CATALOGUE}}=await import({json.dumps((client_modules/'generated.js').as_uri())});
const {{aOrAn,el,isolate,badge}}=await import({json.dumps((client_modules/'dom.js').as_uri())});
document.createDocumentFragment=()=>new N('fragment');
const zone=()=> 'UTC', toLocal=value=>value, formatTime=value=>value.slice(11,16);
const rovingList=()=>{{}}, iconButton=()=>el('button',{{}});
const auditReference = () => '';
"""
    shown = node(DOM_GLOBALS + setup + words + feed + r"""
const event={kind:'policy',action:'policy.activate',target_label:'Workload limit v3',actor_id:'a',
  actor_display_name:'Approver',created_at:'2028-01-03T10:10:00Z',detail:{}};
const history=auditFeed([event,event,{...event,kind:'rule',action:'rule.propose',actor_display_name:'Administrator'},
  {...event,target_label:null}]);
const changes=history.children.filter(child=>child.className==='audit-row').map(row=>row.children[2]);
console.log(JSON.stringify(changes.map(change=>[change.textContent,change.querySelectorAll('bdi').map(n=>n.textContent)])));
""")
    assert shown == [
        ['Approver activated Workload limit v3', ['Workload limit v3']],
        ['Approver activated Workload limit v3', ['Workload limit v3']],
        ['Administrator proposed Workload limit v3', ['Workload limit v3']],
        ['Approver activated a rule', []],
    ]


def test_succeeded_sequence_step_has_no_standalone_review_controls(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    linked = cut(source, r'\n(const LINKED_STEP_RESULT = .*?;\nconst sequenceStepResult = .*?;)\n')
    current = cut(source, r'\n(const currentGeneration = .*?;)\n')
    jobs_helpers = cut(source, r'\n(const jobsOf = .*?;\nconst confirmedJobs = .*?;)\n')
    waiting = cut(source, r'\n(function waitingJob\(data\) \{.*?\n\})\n')
    finish = cut(source, r'\n\s*(const finishLive = async \(id\) => \{.*?\n\s*\};)\n')
    panel = cut(source, r'else (if \(latestRead && sequenceStepResult\(latestRead\)\) \{.*?\}\s*)else if \(latestRead\)')
    got = node(r"""
const data={workspace:{id:'draft',status:'draft'}},editable=true,target={hidden:true};
const outcome=(_tone,_label,action)=>action,allocationQualityHeld=receipt=>receipt?.status==='allocation_quality_held';
const currency=()=>'',nothingToApply=()=>false,dismissedJobs=new Set(),DONE_JOB=['succeeded','applied'];
let job,lastJobs,finished,wasRunning;
const ours=x=>x,get=async()=>({job}),liveHooks=()=>({}),scoreDelta=()=>0;
const liveCode={load:async()=>({liveRun:()=>({finish:(_,card)=>{finished=card;}})})};
""" + '\n'.join((linked, jobs_helpers, current, waiting, finish)) + r"""
function panelActions(latestRead){
  const actions=[],feedback={append:action=>actions.push(action)},sub={},w=data.workspace;
  const st=()=>({step:3}),solverReceipt=()=>null,button=label=>label,formButton=button;
  let latestRun,staleNote;
""" + panel + r"""
  return actions;
}
async function controls(status,bound){
  job={id:'run',kind:'generation',status,outcome:'complete',sequence_bound:bound,
    result:{status:'candidate_feasible',validation:{valid:true},additions:[{}]}};
  lastJobs={id:'draft',outcome:{status:'loaded',data:{jobs:[job]}}};
  await finishLive(job.id);
  return {panel:currentGeneration(job,data),panelActions:panelActions(job),proposalBadge:!!waitingJob(data),
    cardReview:!!finished?.review,cardApply:!!finished?.apply};
}
console.log(JSON.stringify({
  standalone:await controls('succeeded',false),linked:await controls('succeeded',true),
  applied:await controls('applied',true)
}));""")
    hidden = dict.fromkeys(('panel', 'proposalBadge', 'cardReview', 'cardApply'), False)
    assert got == {
        'standalone': {**dict.fromkeys(hidden, True), 'panelActions': []},
        'linked': {**hidden, 'panelActions': ['View run details']},
        'applied': {**hidden, 'panelActions': []},
    }


def tab_alert_script(client_modules):
    app = (client_modules / 'app.js').read_text(encoding='utf-8')
    pwa = (client_modules / 'pwa.js').read_text(encoding='utf-8')
    show_unread = cut(app, r'\n(function showUnread\(unread\) \{.*?\n\})\n')
    inbox_pulse = cut(app, r'\n(async function inboxPulse\(unread, pushEnabled\) \{.*?\n\})\n')
    tab_alerts = cut(pwa, r'\nexport (const tabAlertsOn = .*?;)\n')
    set_badge = cut('\n' + (client_modules / 'badge.js').read_text(encoding='utf-8'), r'\nexport (function setBadge\(unread\) \{.*?\n\})\n')
    apply_pulse = cut(app, r'\n\s*(if \(typeof pulse.unread === .number.\)\s+void inboxPulse\(pulse.unread, pulse.push_enabled === true\)'
                           r'\.catch\(.*?\}\);)')
    return (
        "globalThis.document={cookie:'',hidden:false};"
        "globalThis.matchMedia=()=>({matches:false,addEventListener(){}});"
        f"const n=await import({json.dumps((client_modules / 'notifications.js').as_uri())});"
        f"const {{DUTY_REMINDER_EVENT_ID}}=await import({json.dumps((client_modules / 'generated.js').as_uri())});"
        r"""
const {freshInboxAlerts,beginInboxRise,takeInboxArrivals,failInboxRise}=n;
let inboxAlerts=freshInboxAlerts(),seenUnread=null,tabPushEnabled=false,wanted=true,pushOnDevice=false,release,reads=0,unreadShown=0;
let session=0;const sessionKey=()=>session;
const navBadges={},unreadCount=n=>n,applyNavBadges=()=>{},badges=[],alerts=[];
const document={hidden:true},Notification={permission:'granted'},window={Notification};
const tabAlertsWanted=()=>wanted,pushOnHere=()=>pushOnDevice;
const sessionChanged=()=>false,reportError=e=>{throw e;};  // An unexpected failure fails the check.
const worker={showNotification:async title=>alerts.push(title)};
const location={origin:'https://rota.example.test'},brand=()=>({short_name:'Rota'}),alertNotification=async()=>({tab_alert_title:'Update',tab_alert:'Open the app.'});
const LEAST_ALERT='Open the app.';
let getRegistration=async()=>worker;
const navigator={setAppBadge:async n=>badges.push(n),clearAppBadge:async()=>badges.push(0),
  serviceWorker:{getRegistration:()=>getRegistration()}};
""" + '\n'.join([show_unread, inbox_pulse, tab_alerts, set_badge]) + r"""
function applyPulse(pulse){""" + apply_pulse + r"""}
""")


def test_hidden_tab_keeps_muted_inbox_rise_in_app_when_push_resumes(client_modules):
    got = node(tab_alert_script(client_modules) + r"""
const view='home',toasts=[],runShown=()=>false,notify=title=>toasts.push(title);
const freshBackground=()=>new Promise(resolve=>{release=resolve;});
await inboxPulse(0,false);
const muted=inboxPulse(1,false);
release({notifications:[{id:'1',title:'While off'}]});
await muted;

const pending=inboxPulse(2,false);
await inboxPulse(2,true);  // Push resumes while the second read is still pending.
release({notifications:[{id:'2',title:'Before restart'}]});
await pending;
console.log(JSON.stringify({alerts,toasts}));""")
    assert got['alerts'] == []
    assert got['toasts'] == ['While off', 'Before restart']


def test_tab_alert_and_app_badge_follow_push_switches(client_modules):
    got = node(tab_alert_script(client_modules) + r"""
const view='inbox';
// Each read names a new message, so only the switches (not repeat suppression) can hold an alert back.
const freshBackground=async()=>({notifications:[{title:'Update',id:String(++reads)}]});
applyPulse({unread:0});                       // A mixed-version server omits the switch.
await inboxPulse(1,false);                     // The inbox count still rises.
const off={bell:navBadges.inbox,alerts:alerts.length};
await inboxPulse(1,true);                      // Re-enabling does not replay the muted rise.
await inboxPulse(2,true);
wanted=false;
await inboxPulse(3,true);
wanted=true;pushOnDevice=true;
await inboxPulse(4,true);
pushOnDevice=false;
const waiting=new Promise(ready=>{getRegistration=()=>new Promise(resolve=>{release=resolve;ready();});});
const pending=inboxPulse(5,true);
await waiting;
await inboxPulse(5,false);                     // The shutdown arrives before the browser call.
release(worker);
await pending;
const changing=new Promise(ready=>{getRegistration=()=>new Promise(resolve=>{release=resolve;ready();});});
const previousAccount=inboxPulse(6,true);
await changing;
session++;                                     // Sign-in moved the session before the account's state was reset.
await inboxPulse(5,true);                      // The new account also allows alerts.
release(worker);
await previousAccount;
console.log(JSON.stringify({off,bell:navBadges.inbox,badges,alerts,reads}));""")
    assert got == {'off': {'bell': 1, 'alerts': 0}, 'bell': 5, 'badges': [0, 0, 1, 2, 3, 4, 5, 0, 6, 5],
                   'alerts': ['Update'], 'reads': 6}


def test_model_proven_stop_hides_continue_search(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    allowed = cut(source, r'const continuationAllowed\s*=\s*(.*?);')
    resumable = cut(source, r'const resumable\s*=\s*(.*?);')
    got = node(r"""
const check=(reason,bound=false)=>{
  const editable=true,cpSat=true,currentDraft=true,stale=false,discarded=false,canContinue=false;
  const latest={currency:'',status:'succeeded',sequence_bound:bound},result={resume_available:true,status:'candidate_feasible',search_stop:{reason}};
  const continuationAllowed=(""" + allowed + r""");
  return (""" + resumable + r""");
};
console.log(JSON.stringify({optimal:check('optimal'),model:check('model_proven'),plateau:check('plateau'),bound:check('plateau',true)}));""")
    # A run bound to a scheduling sequence never offers Continue, even after a plateau.
    assert got == {'optimal': False, 'model': False, 'plateau': True, 'bound': False}


def test_fill_rest_refreshes_only_a_replaced_schedule_missing_the_queued_job(client_modules):
    """A conflict can be requeued under the same job ID. Only the replacement panel's revision proves freshness."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    queued = cut(source, r'\n\s*(const loadQueuedJob = async .*?)\n\s*const queue = async ')
    fill = cut(source, r'\n\s*(const fillRest = async .*?\n\s*\};)\n')
    drawn = cut(source, r'\n\s*(lastSchedulingBody = \{ .*? \};)\n')
    got = node(r"""
async function run(change){
  const w={id:'draft'},serial=1,session=1,events=[],feedback={childNodes:[]},history={childNodes:[]};
  let renderSerial=serial,account=session,view='schedule',workspaceId=w.id,subpage=false,lastSchedulingBody;
  const sessionKey=()=>account,schedSubPage=()=>subpage;
  const stillShown=id=>events.push(['still shown',id]);  // asked right before the same run is sent
  const load=async()=>events.push('load'),renderPage=async()=>events.push('redraw');
  const job={id:'conflict',revision:3},command=async(kind,options,id)=>{
    events.push([kind,id]);
    if(change!=='current')renderSerial++;
    if(change==='session')account++;
    if(change==='rota')workspaceId='other';
    if(change==='view')view='inbox';
    if(change==='subpage')subpage=true;
    const revision=change==='newer'?4:['fresh','oldPanel'].includes(change)?3:2;
    draw(change==='oldPanel'?serial:renderSerial, [{...job,revision}]);
    return {job};
  };
  function draw(serial,jobs){
""" + drawn + r"""
  }
""" + queued + '\n' + fill + r"""
  await fillRest({id:job.id,result:{resume_available:true}});
  return events;
}
const cases=['current','stale','oldPanel','fresh','newer','session','rota','view','subpage'];
console.log(JSON.stringify(Object.fromEntries(await Promise.all(cases.map(async c=>[c,await run(c)])))));
""")
    loaded = [['still shown', 'conflict'], ['job.continue', 'conflict'], 'load']
    assert got['stale'] == got['oldPanel'] == [*loaded, 'redraw']
    for case in ('current', 'fresh', 'newer', 'session', 'rota', 'view', 'subpage'):
        assert got[case] == loaded, case


def test_a_run_button_drawn_before_the_panel_moved_on_sends_nothing(client_modules):
    """A screen reader's click has no tracked press, so watchPanelPresses lets it through: a button that acts on a run
    asks by itself whether the panel still shows its run. A panel that names no run (its first read is on its way, or
    its rota has none) must be the same rota's. On the run shown each button sends its request once."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    asks = cut(source, r'\n(const shown(?:Panel|Run) = .*?\nconst stillShown = .*?;\s*\};)\n')
    resume = cut(source, r'\n\s*(const continueJob = async .*?\n\s*\};)\n')
    fill = cut(source, r'\n\s*(const fillRest = async .*?\n\s*\};)\n')
    footer = cut(source, r'\n\s*else if \(step === 3 && shortfall && editable && cpSat\)(.*?)'
                         r'\n\s*(?://[^\n]*\n\s*)*else if \(active')
    choice = cut(source, r"button\('Fill everything else', (\(\) => fillRest\(latest\)),")
    leave_open = cut(source, r'leaveOpen: (\(\) => fillRest\(latest\))')
    changes = cut(source, r"button\('Run again with the changes', (\(\) => .*?), 'link-button'\)")
    discard = cut(source, r"button\('Discard', (async \(\) => \{.*?await renderPage\(\);\s*\}), 'link-button'\)")
    again = cut(source, r"const again = button\(`Run again for \$\{said\(\)\}`, (\(\) => \{.*?\}), 'primary'\);")
    got = node(r"""
let shown;  // the open panel's data-rota and data-run; none while the panel is closed
const document={querySelector:()=>shown?{dataset:shown}:null};
""" + asks + r"""
async function press(name,checkpoint,after){
  const w={id:'rota-1'},latest={id:'run-1',revision:1,result:{resume_available:checkpoint}},job=latest,sent=[];
  const settings={},st=()=>settings,editable=true,cpSat=true,dismissedJobs=new Set();
  let shortfall=latest,proposal=null,jobsKey='',liveCode={now:()=>null},drawn=null;
  const command=async(kind,_,id)=>{sent.push([kind,id]);return {};},loadQueuedJob=async()=>{},renderPage=async()=>{};
  const queue=async(kind,diagnostic,extra)=>{sent.push(['job.create',w.id,extra?.on_conflict??null]);};
  const button=(_,action)=>{drawn=action;},el=()=>null,validate=null,foot={replaceChildren(){}},runnable=()=>true,runReason=()=>'';
  const minutes={set(){}},more={value:()=>5,input:{reportValidity:()=>true}};
""" + '\n'.join((resume, fill)) + r"""
  const footer=()=>{""" + footer + r"""};
  footer();
  const old={footer:drawn,choice:""" + choice + ',leaveOpen:' + leave_open + ',changes:' + changes + r""",
    discard:""" + discard + ',again:' + again + r"""}[name];
  shown={rota:'rota-1',run:'run-1'};
  if(after==='run'){shown={rota:'rota-1',run:'run-2'};shortfall={...latest,id:'run-2'};}  // it stopped at a conflict too
  if(after==='running'){shown={rota:'rota-1',run:'run-2'};shortfall=null;}
  if(after==='rota')shown={rota:'rota-2',run:'run-3'};
  if(after==='rota without runs')shown={rota:'rota-2',run:''};
  if(after==='rota being read')shown={rota:'rota-2'};
  let said='';
  try{await old();}catch(e){said=e.message;}  // dom.ts button: a thrown message is shown (reportError)
  return {sent,said};
}
const out={};
for(const name of ['footer','choice','leaveOpen','changes','discard','again'])for(const checkpoint of [false,true])
  for(const after of ['same','run','running','rota','rota without runs','rota being read'])
    out[[name,checkpoint?'checkpoint':'none',after].join('|')]=await press(name,checkpoint,after);
console.log(JSON.stringify(out));
""")
    fills = {'none': ['job.create', 'rota-1', 'continue_flagged'], 'checkpoint': ['job.continue', 'run-1']}
    sends = {'changes': ['job.create', 'rota-1', None], 'again': ['job.create', 'rota-1', None],
             'discard': ['job.dismiss', 'run-1']}
    refused = {'sent': [], 'said': 'The panel now shows another run · nothing was done.'}
    wrong = {}
    for case, result in got.items():
        name, checkpoint, after = case.split('|')
        wanted = {'sent': [sends.get(name) or fills[checkpoint]], 'said': ''} if after == 'same' else refused
        if result != wanted:
            wrong[case] = result
    assert len(got) == 72 and wrong == {}


def test_queued_job_already_drawn_during_load_needs_no_second_redraw(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    queue = cut(source, r'\n\s*(const loadQueuedJob = async .*?)\n\s*function runScope\(')
    resume = cut(source, r'\n\s*(const resumeControls = .*?)\n\s*const load = async \(firstRead,')
    twice = cut(source, r'\n\s*(const twice = formButton\(.*?;)\n\s*if \(reviewable\)')
    got = node(r"""
const w={id:'draft'},workspaceId=w.id,view='schedule',serial=1,session=1,sessionKey=()=>session,schedSubPage=()=>false;
const latest={id:'prior'},job={id:'queued',revision:1},events=[],settings={},st=()=>settings,cpSat=true,drawStep=()=>{};
let active=false,renderSerial=serial,lastSchedulingBody,pending;
const command=async(kind,options,id)=>{events.push([kind,id,options.minutes]);renderSerial++;return {job};};
const renderPage=async()=>events.push('redraw');
const load=async()=>{events.push('load');lastSchedulingBody={id:w.id,serial:renderSerial,revisions:new Map([[job.id,job.revision]])};};
const stillShown=id=>events.push(['still shown',id]);
const defaults={search_minutes:5},maxMinutes=30,doubled=10,reviewable=false,duration=String;
const button=(_,press)=>press,formButton=button,confirmAction=(_,text,accept)=>{pending=accept('Continue search');};
const timeField=()=>({value:()=>7,input:{reportValidity:()=>true,addEventListener:()=>{}}});
// No other check request of the draft on its way, and no check of it going (app.ts claimCheckRequest,
// checkObserved): the background check is asked for, and its job followed (followCheckJob).
const claimCheckRequest=row=>({id:row.id}),releaseManualCheck=()=>{},checkObserved=()=>false,followCheckJob=()=>{};
""" + '\n'.join((queue, resume, twice)) + r"""
await queue('validation');
resumeControls(latest,'primary').go();
await pending;
twice();
await pending;
console.log(JSON.stringify(events));
""")
    assert got == [['job.create', None, None], 'load', ['still shown', 'prior'], ['job.continue', 'prior', 7], 'load',
                   ['still shown', 'prior'], ['job.continue', 'prior', 10], 'load']


def test_a_background_check_is_one_of_the_drafts_check_requests(client_modules):
    """Auto-schedule's Run background check (queue('validation')) is one of the draft's check requests (app.ts
    claimCheckRequest): one on its way (Check again, Submit, a readiness check), or a check of the draft already going
    (checkObserved: the automatic check, a job the rota's list holds or this page follows), holds it, so no job is
    created and no run starts. Its own job.create holds the others until the job list read after it (loadQueuedJob)
    names the new job, so nothing is asked in the gap before the page knows the job; a refused job.create lets them go
    at once. v8 review finding 1: the job job.create returned is followed (followCheckJob, which checkObserved names)
    before the request is given back, so a job list read after it that fails or is dropped never frees another check
    of the draft beside it."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    queue = cut(source, r'\n\s*(const loadQueuedJob = async .*?)\n\s*function runScope\(')
    got = node(r"""
const w={id:'draft'},workspaceId=w.id,view='schedule',serial=1,session=1,sessionKey=()=>session,schedSubPage=()=>false;
const job={id:'queued',revision:1},events=[],settings={},st=()=>settings,cpSat=true,drawStep=()=>{};
let active=false,renderSerial=serial,lastSchedulingBody,jobsKey='',fail=null,observed=false;
const held=new Set(),heldAtLoad=[];
const claimCheckRequest=row=>held.has(row.id)?null:(held.add(row.id),{id:row.id}),releaseManualCheck=request=>held.delete(request.id);
const checkObserved=()=>observed;
const command=async(kind,options)=>{events.push([kind,options.kind,held.has(w.id)]);if(fail)throw fail;return {job};};
const renderPage=async()=>events.push('redraw');
// The created job is followed (app.ts followCheckJob) while the request still holds the draft.
const followCheckJob=(id,row,created)=>events.push(['follow',id,created.id,held.has(row.id)]);
let readFails=null;
const load=async()=>{events.push('load');heldAtLoad.push(held.has(w.id));if(readFails)throw readFails;
  lastSchedulingBody={id:w.id,serial:renderSerial,revisions:new Map([[job.id,job.revision]])};};
const feedback={isConnected:false,setAttribute(){},replaceChildren(){},querySelector:()=>null,prepend(){}};
const announceRun=()=>{},sessionChanged=()=>false,failed=()=>{},orHeld=read=>read,ApiError=class extends Error {};
""" + queue + r"""
const out={};
observed=true;await queue('validation');out.observed={events:events.splice(0),starting:settings.starting??null,after:held.size};
observed=false;
held.add(w.id);await queue('validation');out.held={events:events.splice(0),starting:settings.starting??null};
held.clear();await queue('validation');out.free={events:events.splice(0),after:held.size,heldAtLoad:heldAtLoad.splice(0)};
active=false;fail=new Error('down');
out.failed={error:await queue('validation').then(()=>null,e=>e.message),events:events.splice(0),after:held.size,heldAtLoad:heldAtLoad.splice(0)};
// job.create answered, then the job list read after it fails: the job was followed before the request was given back.
active=false;fail=null;readFails=new Error('jobs down');
out.readFailed={error:await queue('validation').then(()=>null,e=>e.message),events:events.splice(0),after:held.size};
console.log(JSON.stringify(out));
""")
    assert got['observed'] == {'events': [], 'starting': None, 'after': 0}, got
    assert got['held'] == {'events': [], 'starting': None}, got
    # The registration gap: the request is still held while the job list read after job.create names the job.
    assert got['free'] == {'events': [['job.create', 'validation', True], ['follow', 'draft', 'queued', True], 'load'],
                           'after': 0, 'heldAtLoad': [True]}, got
    assert got['failed'] == {'error': 'down', 'events': [['job.create', 'validation', True], 'load'], 'after': 0,
                             'heldAtLoad': [False]}, got
    assert got['readFailed'] == {'error': 'jobs down', 'events': [['job.create', 'validation', True],
                                 ['follow', 'draft', 'queued', True], 'load'], 'after': 0}, got


def test_your_own_stop_or_add_time_on_a_queued_run_is_read_back_within_3_s(client_modules):
    """Restore ee3c5da9f (schedulingPanel): a queued run is read back 3 → 10 → 30 s apart. Your own Stop and keep best
    or Add time restarts that back-off, so its outcome is read 3 s later, not after a 30 s wait. The poll step (the
    queued count and the delay it chooses) and both confirm handlers are the compiled app's own; time never passes."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    count = cut(source, r"\n\s*(queuedPolls = running\?\.status === 'queued' \? queuedPolls \+ 1 : 0;)")
    poll = cut(source, r"\n\s*(rearmPoll = \(\) => \{.*?\n\s*\};\n\s*rearmPoll\(\);)\n")
    stop = cut(source, r"(async \(reason\) => \{ stillShown\(running\.id\); await command\('job\.stop_keep_best'.*?await load\(\); \})")
    add = cut(source, r"(async \(reason\) => \{ stillShown\(running\.id\); await command\('job\.add_time'.*?await load\(\); \})")
    got = node(r"""
let queuedPolls=0,timer,rearmPoll;
const target={hidden:false},document={hidden:false},editable=true,searching=false,streamSeen=0,more={value:()=>15};
const running={id:'run-1',kind:'generation',status:'queued'},response={jobs:[running]},sent=[],delays=[];
const window={clearTimeout:()=>{},setTimeout:(_,delay)=>delays.push(delay)};
const command=async kind=>{sent.push(kind);},stillShown=()=>{};
// One poll of the open panel, as schedulingPanel's load: count the queued reads, then choose when to read next.
async function load(){""" + count + poll + r"""}
const stop=""" + stop + ",addTime=" + add + r""";
await load();await load();await load();       // queued for three reads: backed off to 30 s
await stop('Fictional reason');              // your own Stop and keep best
await load();await load();await load();
await addTime('Fictional reason');           // your own Add time
console.log(JSON.stringify({sent,delays}));""")
    assert got['sent'] == ['job.stop_keep_best', 'job.add_time']
    assert got['delays'] == [3000, 10000, 30000, 3000, 10000, 30000, 30000, 3000], got


def test_planner_rechecks_for_a_dialog_at_the_background_swap(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    guard = cut(source, r'\n\s*(const savedMeanwhile = .*?\n\s*if \(serial === renderSerial && .*?\n\s*\})\n\s*if \(serial === renderSerial\) \{')
    editing = cut(source, r'\n(const EDITABLE_INPUT = .*?\nconst plannerEditingNow = .*?;\n)')
    read_workers_call = cut(source, r'\n\s*(if \(listed\?\.status === \'queued\' .*?readWorkers\(.*?;)')
    check_due_call = cut(source, r'\n(const checkDue = .*?\n\};)')
    check_seen_call = cut(source, r'\n\s*(if \(was\)\s*\n?\s*void redraw\(.*?;)')
    assert 'redraw(true)' in read_workers_call, read_workers_call
    assert 'redraw(true)' in check_due_call, check_due_call
    assert 'redraw(true)' in check_seen_call, check_seen_call
    got = node(r"""
const serial=4, renderSerial=4, keep=true, sameRota=false, frameShown=null, homeNow=null, view='schedule', routeParts=[];
const main={setAttribute(){}}, restoreFrame=()=>{}, buildingPage=()=>{}, waitToolbar=()=>{}, waitDrafts=()=>{};
function swap({quiet, open=false, active=null, saved=false, dirty=false}){
  const ownSaveCount=saved?1:0, savesAtStart=0;
  const leaveCheck=null, dockDirty=()=>dirty;
  const document={
    activeElement:active,
    querySelector:s=>open&&s==='dialog[open]',
  };
  let quietRenderSerial=serial,heldRenderSerial=0,deferredPlannerBar={},redrawOwed=false,refreshSkipped=false,shown=true,refreshed=false;
  const refresh=q=>{refreshed=q;};
  const drawnGuard=(_,commit)=>{shown=commit;};
  const heldBack=false,rotaGone=false,popoverWouldClose=()=>false,behind=new Map(),payWhenFree=()=>{};
""" + editing + r"""
  function commit(){
""" + guard + r"""
  }
  commit();
  return [shown,redrawOwed,refreshSkipped,!!deferredPlannerBar,refreshed,heldRenderSerial];
}
const autoInput={matches:s=>s.includes('input:not([readonly])'), closest:()=>null};
const panelSearch={matches:s=>s.includes('input:not([readonly])')||s==='.wk-panel input[type=search]', closest:()=>null};
const targetsInput={matches:s=>s.includes('input:not([readonly])'), closest:s=>s==='[data-rota-targets]'};
console.log(JSON.stringify({
  quietDialog: swap({quiet:true, open:true}),
  quietIdle: swap({quiet:true}),
  explicitDialogAndEdit: swap({quiet:false, open:true, active:autoInput, saved:true}),
  quietAutoInput: swap({quiet:true, active:autoInput}),
  quietSaved: swap({quiet:true, saved:true}),
  quietPanelSearch: swap({quiet:true, active:panelSearch}),
  quietTargetsInput: swap({quiet:true, active:targetsInput}),
  quietPanelSearchDirtyDock: swap({quiet:true, active:panelSearch, dirty:true}),
}));
""")
    held = [False, True, True, False, False, 4]
    swapped = [True, False, False, True, False, 0]
    assert got == {
        'quietDialog': held,
        'quietIdle': swapped,
        'explicitDialogAndEdit': swapped,
        'quietAutoInput': held,
        'quietSaved': [False, True, True, False, True, 4],
        'quietPanelSearch': swapped,
        'quietTargetsInput': swapped,
        'quietPanelSearchDirtyDock': held,
    }, got


def pulse_timer(source):
    return cut(source, r'\n(window\.setInterval\(\(\) => \{\n\s*if \(!me \|\| document\.visibilityState.*?\}, 10_000\);)\n')


def test_a_live_update_waits_while_your_command_is_on_its_way_then_the_owed_redraw_runs(client_modules):
    """Restore df743f4d7 (readerBusy, onPulse): a live update that would redraw the page arrives while one of your own
    commands is still on its way; the page is not redrawn under it (an approval panel would close before the activation
    commits). The update is kept, and the redraw it owes runs once the command has finished: the 10 s live tick
    replays it. onPulse, readerBusy, deferPulse/mergePulse and the tick are the compiled app's own."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    merge = cut(source, r'\n(function mergePulse\(older, newer\) \{.*?\n\})\n')
    defer = cut(source, r'\n(const deferPulse = \(pulse\) => \{.*?\};)\n')
    busy = cut(source, r'\n(const readerBusy = \(\) => .*?;)\n')
    on_pulse = live_state(source) + cut(source, r'\n(async function onPulse\(given\) \{.*?\n\})\n')
    tick = pulse_timer(source)
    got = node(f"const {{withoutOwnCheck,hasListChange}}=await import({json.dumps((client_modules / 'edit_delta.js').as_uri())});" + r"""
let me={identity_id:'i',roles:['coordinator'],organisation:{input_revision:1,availability_revision:1}};
let polling=false,drops=0,reconnectQueued=false,connectionInterrupted=false,redrawOwed=false,pulseOwed=false,refreshFailed=false,drawFailure=null,
  deferredPulse=null,seenActivity=5,catalogues={},catalogueDirty=0,catalogueClean=0,inboxPulseKey='',inboxPending=null,burst=null,burstTimer=0,lastPoll=0,plannerMemo=null;
const LIST_SCOPES=['catalogue','people','rules','access'],missingCatalogueIds=new Set();
const ownChange=()=>false;  // someone else's change
const view='people',routeParts=[],opsBusy=false,connected=true,refreshSkipped=false,workspaceId='',
  autoChecking=false,checkJob=null,autoCheckKey='',renderSerial=0,stream={},streamResume=0,streamSeen=Date.now(),
  checkSettled=new Map(),BADGE_SOURCES={},paths={people:{live:['people']},home:{live:[]},schedule:{live:['workspace']}};
let saving=true;const savingNow=()=>saving,editingNow=()=>false;  // your command is on its way; nothing else is open
const document={visibilityState:'visible',querySelector:()=>null,querySelectorAll:()=>[]};
const refreshes=[],refresh=async(_,scopes)=>{refreshes.push([...scopes]);};
const nothing=()=>{},sessionKey=()=>1,resuming=()=>false,sessionChanged=()=>false,background=async()=>{throw new Error('no read expected');};
const noticeNewVersion=nothing,inboxPulse=nothing,heldAlready=()=>false,remoteEdit=nothing,applyRemoteEdit=nothing,forgetSchedule=nothing,
  forgetReads=nothing,loadNavBadges=nothing,boot=nothing,showConnection=nothing,flushPulse=nothing,redraw=nothing,renderPage=nothing,listen=nothing,
  applyDriftInputs=nothing;
let liveTick;const window={setInterval:fn=>{liveTick=fn;}};
const settle=async()=>{for(let i=0;i<20;i++)await new Promise(r=>setImmediate(r));};
function liveNeeds(c){return paths[view].live.includes(c.scope);}
""" + merge + defer + busy + on_pulse + tick + r"""
// Someone else's change to People (the page on screen) arrives while your command is on its way.
await onPulse({activity:5,input_revision:2,availability_revision:1,roles:['coordinator'],changes:[{scope:'people',id:null}]});
const during=refreshes.length,kept=!!deferredPulse;
liveTick();await settle();const stillSaving=refreshes.length;   // the next tick, the command still on its way
saving=false;liveTick();await settle();                          // the command has finished: the next tick
console.log(JSON.stringify({during,kept,stillSaving,after:refreshes,left:deferredPulse}));""")
    assert (got['during'], got['kept'], got['stillSaving']) == (0, True, 0), got  # no redraw under the command
    assert got['after'] == [['people']] and got['left'] is None, got             # the owed redraw ran, once


@pytest.mark.parametrize('lost', [True, False], ids=['a role is lost', 'no role is lost'])
def test_a_check_that_finds_a_lost_role_ends_there(client_modules, lost):
    """An update is kept, and the page's own check hears of the next one. With a role lost the page has started again
    (followAccess), which reads everything: nothing more is read or drawn for the old account, and nothing is left kept.
    Otherwise the kept update goes along with the next one."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    merge = cut(source, r'\n(function mergePulse\(older, newer\) \{.*?\n\})\n')
    defer = cut(source, r'\n(const deferPulse = \(pulse\) => \{.*?\};)\n')
    busy = cut(source, r'\n(const readerBusy = \(\) => .*?;)\n')
    on_pulse = live_state(source) + cut(source, r'\n(async function onPulse\(given\) \{.*?\n\})\n')
    tick = pulse_timer(source)
    got = node(f"const {{withoutOwnCheck,hasListChange}}=await import({json.dumps((client_modules / 'edit_delta.js').as_uri())});" + r"""
let me={identity_id:'i',roles:['coordinator'],organisation:{input_revision:1,availability_revision:1}};
let polling=false,drops=0,reconnectQueued=false,connectionInterrupted=false,redrawOwed=false,pulseOwed=false,refreshFailed=false,drawFailure=null,
  deferredPulse=null,seenActivity=5,catalogues={},catalogueDirty=0,catalogueClean=0,inboxPulseKey='',inboxPending=null,burst=null,burstTimer=0,lastPoll=0,plannerMemo=null;
const LIST_SCOPES=['catalogue','people','rules','access'],missingCatalogueIds=new Set();
const ownChange=()=>false;  // someone else's change
const view='people',routeParts=[],opsBusy=false,connected=true,refreshSkipped=false,workspaceId='',
  autoChecking=false,checkJob=null,autoCheckKey='',renderSerial=0,stream={},streamResume=0,streamSeen=Date.now(),
  checkSettled=new Map(),BADGE_SOURCES={},paths={people:{live:['people']},home:{live:[]},schedule:{live:['workspace']}};
let saving=false,poll;const savingNow=()=>saving,editingNow=()=>false;  // your command is on its way; nothing else is open
const document={visibilityState:'visible',querySelector:()=>null,querySelectorAll:()=>[]};
const refreshes=[],refresh=async(_,scopes)=>{refreshes.push(scopes?[...scopes]:null);};
const nothing=()=>{},sessionKey=()=>1,resuming=()=>false,sessionChanged=()=>false,background=async()=>poll;
const noticeNewVersion=nothing,inboxPulse=nothing,heldAlready=()=>false,remoteEdit=nothing,applyRemoteEdit=nothing,forgetSchedule=nothing,
  forgetReads=nothing,loadNavBadges=nothing,boot=nothing,showConnection=nothing,flushPulse=nothing,redraw=nothing,renderPage=nothing,listen=nothing,
  applyDriftInputs=nothing;
let liveTick;const window={setInterval:fn=>{liveTick=fn;}};
const settle=async()=>{for(let i=0;i<20;i++)await new Promise(r=>setImmediate(r));};
function liveNeeds(c){return paths[view].live.includes(c.scope);}
""" + merge + defer + busy + on_pulse + tick + r"""
const noteDriftInputs=nothing,sayLiveChanges=pulse=>{if(LOST){me={...me,roles:pulse.roles};drops++;deferredPulse=null;}return LOST;};  // as drawForRoles
deferPulse({activity:5,input_revision:1,availability_revision:1,roles:['coordinator'],changes:[{scope:'catalogue',id:'c'}]});
poll={activity:6,input_revision:1,availability_revision:1,roles:LOST?[]:['coordinator'],changes:[{scope:'people',id:null}]};
await onPulse();await settle();
console.log(JSON.stringify({refreshes,left:deferredPulse,polling,seenActivity,dirty:catalogueDirty}));""".replace('LOST', json.dumps(lost)))
    if lost:
        assert got == {'refreshes': [], 'left': None, 'polling': False, 'seenActivity': 5, 'dirty': 0}, got
    else:
        assert got['refreshes'] == [['people']] and got['left'] is None and got['dirty'] == 1, got


def test_your_own_writes_live_changes_redraw_nothing_in_any_order_or_merge(client_modules):
    """Issue 2435: each live change names the write behind it (LiveChange.command). Your acknowledge and its Undo, both
    pushed while the write was still on its way and merged into one kept update, redraw nothing when the tick replays
    it; someone else's change merged with yours still redraws. onPulse, mergePulse, deferPulse, readerBusy and the tick
    are the compiled app's own; ownChange is api.ts's own match on the keys this page sent."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    merge = cut(source, r'\n(function mergePulse\(older, newer\) \{.*?\n\})\n')
    defer = cut(source, r'\n(const deferPulse = \(pulse\) => \{.*?\};)\n')
    busy = cut(source, r'\n(const readerBusy = \(\) => .*?;)\n')
    on_pulse = live_state(source) + cut(source, r'\n(async function onPulse\(given\) \{.*?\n\})\n')
    tick = pulse_timer(source)
    api = (client_modules / 'api.js').read_text(encoding='utf-8')
    own = cut(api, r'\n(const ownKeys = new Set\(\);)\n') + cut(api, r'\n(export const ownChange = .*?;)\n').replace('export ', '')
    got = node(f"const {{withoutOwnCheck,hasListChange}}=await import({json.dumps((client_modules / 'edit_delta.js').as_uri())});" + r"""
let me={identity_id:'i',roles:['coordinator'],organisation:{input_revision:1,availability_revision:1}};
let polling=false,drops=0,reconnectQueued=false,connectionInterrupted=false,redrawOwed=false,pulseOwed=false,refreshFailed=false,drawFailure=null,
  deferredPulse=null,seenActivity=5,catalogues={},catalogueDirty=0,catalogueClean=0,inboxPulseKey='',inboxPending=null,burst=null,burstTimer=0,lastPoll=Date.now(),plannerMemo=null;
const LIST_SCOPES=['catalogue','people','rules','access'],missingCatalogueIds=new Set();
const view='rules',routeParts=[],opsBusy=false,connected=true,refreshSkipped=false,workspaceId='',
  autoChecking=false,checkJob=null,autoCheckKey='',renderSerial=0,stream={},streamResume=0,streamSeen=Date.now(),
  checkSettled=new Map(),BADGE_SOURCES={},paths={rules:{live:['rules']},home:{live:[]},schedule:{live:['workspace']}};
let saving=false;const savingNow=()=>saving,editingNow=()=>false;
const document={visibilityState:'visible',querySelector:()=>null,querySelectorAll:()=>[]};
const refreshes=[],refresh=async(_,scopes)=>{refreshes.push([...scopes]);};
const nothing=()=>{},sessionKey=()=>1,resuming=()=>false,sessionChanged=()=>false,background=async()=>{throw new Error('no read expected');};
const noticeNewVersion=nothing,inboxPulse=nothing,heldAlready=()=>false,remoteEdit=nothing,applyRemoteEdit=nothing,forgetSchedule=nothing,
  forgetReads=nothing,loadNavBadges=nothing,boot=nothing,showConnection=nothing,flushPulse=nothing,redraw=nothing,renderPage=nothing,listen=nothing,
  applyDriftInputs=nothing;
let liveTick;const window={setInterval:fn=>{liveTick=fn;}};
const settle=async()=>{for(let i=0;i<20;i++)await new Promise(r=>setImmediate(r));};
function liveNeeds(c){return paths[view].live.includes(c.scope);}
""" + own + merge + defer + busy + on_pulse + tick + r"""
const pulse=changes=>({activity:5,input_revision:1,availability_revision:1,roles:['coordinator'],changes});
const ack={scope:'rules',id:null,command:'k-ack'},undo={scope:'rules',id:null,command:'k-undo'},
  other={scope:'rules',id:null},unconfirmed={scope:'rules',id:null,command:'k-unconfirmed'};
saving=true;await onPulse(pulse([ack]));                 // the pulse arrives before the reply
const ackHeld=!!deferredPulse;
ownKeys.add('k-ack');ownKeys.add('k-undo');saving=false;  // the replies arrived (api.ts command)
await onPulse(mergePulse(pulse([ack]),pulse([undo])));  // your acknowledge and Undo in one burst
liveTick();await settle();                               // the tick that replays a kept update
const own={ackHeld,refreshes:refreshes.slice(),left:deferredPulse};
await onPulse(mergePulse(pulse([other]),pulse([undo]))); // someone else's change, then yours, in one burst
const mixed=refreshes.splice(0);
saving=true;await onPulse(pulse([unconfirmed]));
const failedHeld=!!deferredPulse,during=refreshes.length;
saving=false;liveTick();await settle();                  // the write ended without a reply: apply its held pulse
console.log(JSON.stringify({own,mixed,failed:{failedHeld,during,refreshes,left:deferredPulse}}));""")
    assert got['own'] == {'ackHeld': True, 'refreshes': [], 'left': None}, got
    assert got['mixed'] == [['rules']], got
    assert got['failed'] == {'failedHeld': True, 'during': 0, 'refreshes': [['rules']], 'left': None}, got


def test_off_page_list_pulse_dirties_catalogues_for_next_ensure_catalogues(client_modules):
    """Issue 3078: a catalogue/people pulse arriving on a view that does not subscribe to those scopes (Requests) reads
    nothing immediately, consumes seenActivity, and marks held catalogues dirty so the next ensureCatalogues() reloads."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    merge = cut(source, r'\n(function mergePulse\(older, newer\) \{.*?\n\})\n')
    defer = cut(source, r'\n(const deferPulse = \(pulse\) => \{.*?\};)\n')
    busy = cut(source, r'\n(const readerBusy = \(\) => .*?;)\n')
    on_pulse = live_state(source) + cut(source, r'\n(async function onPulse\(given\) \{.*?\n\})\n')
    hydrated_fn = cut(source, r'\n(const hydrated = .*?;)\n')
    current_fn = cut(source, r'\n(const cataloguesCurrent = .*?;)\n')
    ensure_fn = cut(source, r'\n(function ensureCatalogues\(\) \{.*?\n\})\n')
    got = node(f"const {{withoutOwnCheck,hasListChange}}=await import({json.dumps((client_modules / 'edit_delta.js').as_uri())});" + r"""
let me={identity_id:'i',roles:['coordinator'],organisation:{input_revision:1,availability_revision:1}};
let polling=false,drops=0,reconnectQueued=false,connectionInterrupted=false,redrawOwed=false,pulseOwed=false,refreshFailed=false,drawFailure=null,
  deferredPulse=null,seenActivity=5,catalogues={_versions:{policies:'v1'}},catalogueDirty=0,catalogueClean=0,hydrating=null,
  inboxPulseKey='',inboxPending=null,burst=null,burstTimer=0,lastPoll=Date.now(),plannerMemo=null;
const LIST_SCOPES=['catalogue','people','rules','access'],LIST_ROLES=['coordinator'],missingCatalogueIds=new Set();
const permits=()=>true,ownChange=()=>false;
const view='requests',routeParts=[],opsBusy=false,connected=true,refreshSkipped=false,workspaceId='',
  autoChecking=false,checkJob=null,autoCheckKey='',renderSerial=0,stream={},streamResume=0,streamSeen=Date.now(),
  checkSettled=new Map(),BADGE_SOURCES={},paths={requests:{live:['requests','swaps','availability','rules']},home:{live:[]},schedule:{live:['workspace','catalogue','people']}};
const savingNow=()=>false,editingNow=()=>false;
const document={visibilityState:'visible',querySelector:()=>null,querySelectorAll:()=>[]};
const refreshes=[],listLoads=[];
const refresh=async(_,scopes)=>{refreshes.push(scopes?[...scopes]:null);};
const loadLists=async full=>{const d=catalogueDirty;listLoads.push(full);catalogueClean=Math.max(catalogueClean,d);return true;};
const nothing=()=>{},sessionKey=()=>1,resuming=()=>false,sessionChanged=()=>false,background=async()=>{throw new Error('no read expected');};
const noticeNewVersion=nothing,inboxPulse=nothing,heldAlready=()=>false,remoteEdit=nothing,applyRemoteEdit=nothing,forgetSchedule=nothing,
  forgetReads=nothing,loadNavBadges=nothing,boot=nothing,showConnection=(ok,e)=>{if(!ok&&e)throw e;},flushPulse=nothing,redraw=nothing,
  renderPage=nothing,listen=nothing,applyDriftInputs=nothing;
function liveNeeds(c){return paths[view].live.includes(c.scope);}
""" + merge + defer + busy + hydrated_fn + current_fn + ensure_fn + on_pulse + r"""
await ensureCatalogues();
const beforePulse=listLoads.length;
await onPulse({activity:6,input_revision:2,availability_revision:1,roles:['coordinator'],changes:[{scope:'catalogue',id:null},{scope:'people',id:null}]});
const onRequests={refreshes:refreshes.slice(),loads:listLoads.length,seenActivity,dirty:catalogueDirty>catalogueClean};
await ensureCatalogues();
const afterFirstNav={loads:listLoads.length,dirty:catalogueDirty>catalogueClean};
await ensureCatalogues();
const afterSecondNav={loads:listLoads.length};
console.log(JSON.stringify({beforePulse,onRequests,afterFirstNav,afterSecondNav}));""")
    assert got == {
        'beforePulse': 0,
        'onRequests': {'refreshes': [], 'loads': 0, 'seenActivity': 6, 'dirty': True},
        'afterFirstNav': {'loads': 1, 'dirty': False},
        'afterSecondNav': {'loads': 1},
    }, got

def test_the_draw_that_first_shows_a_page_gives_it_the_focus_whichever_it_is(client_modules):
    """A live update while a page loads starts a second draw, which overtakes the first: then the second one opens the page.
    What a person holds by then is theirs, and a page that stands already is not opened again."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    held = cut(source, r"\n(let unopened = [^\n]*;)\n")
    draw = cut(source, r"\n( *const composite = active\?\.closest.*?else if \(pageHeld\)\s*focusRedrawnMain\(main\);.*?\n *\};)\n")
    out = node(r"""
class E{constructor(tag,area=''){this.tag=tag;this.area=area;this.isConnected=true;}
  closest(s){return s.split(',').some(p=>p.trim()===this.area)?this:null;}matches(s){return s.split(',').some(p=>p.trim().split('[')[0]===this.tag);}
  getAttribute(){return null;}get textContent(){return '';}querySelectorAll(){return [];}focus(){document.activeElement=this;given.push(this.name||this.tag);}}
class HTMLInputElement extends E{}
const body=new E('body'),document={body,activeElement:body,querySelector:()=>shown,querySelectorAll:()=>[]},root=body,paths={home:{title:''}};
let viewKeyHeld=false,replacedHeld=false,given=[],frames=[],scrolls=[],view='home',renderedView='home',shown=null;
const requestAnimationFrame=f=>frames.push(f),setTimeout=f=>f(),scrollTo=(x,y)=>scrolls.push(y),documentTitle=()=>{},viewTitle=()=>'',pageStep=()=>view+'/',focusRedrawnMain=m=>m.focus();
""" + held + r"""
const page=name=>{const main=new E('main','#main');main.id='main';main.name=name;return main;};
// As drawPage: what it knows when it starts, and `show()`, its end when no newer draw overtook it.
function begin(name){const main=page(name),changedPage=view!==renderedView,active=document.activeElement;
""" + draw + r"""
  renderedView=view;
  return {main,show(){const was=shown;shown=main;if(was){was.isConnected=false;if(document.activeElement===was)document.activeElement=body;}orient();frames.splice(0).forEach(f=>f());}};}
const start=(at=body)=>{given=[];scrolls=[];renderedView='home';view='home';shown=page('home');document.activeElement=at;view='inbox';};
const result=()=>({given:[...given],holds:document.activeElement.name||document.activeElement.tag,scrolled:scrolls.length});
const out={},nav=Object.assign(new E('a','.sidebar'),{name:'nav'}),field=Object.assign(new HTMLInputElement('input','dialog'),{name:'field'});
start();begin('one').show();out.plain=result();
start();begin('one');begin('two').show();out.overtaken=result();
start();begin('one');begin('two');begin('three').show();out.twice=result();
start(nav);begin('one');begin('two').show();out.fromTheMenu=result();
start();begin('one');document.activeElement=field;begin('two').show();out.inAField=result();
start();begin('one');document.activeElement=Object.assign(new HTMLInputElement('input','.topbar'),{name:'field above'});begin('two').show();out.inAFieldAbove=result();
start();begin('one');document.activeElement=Object.assign(new E('button','.dock-panel'),{name:'panel'});begin('two').show();begin('live').show();out.inAPanel=result();
start();begin('one');begin('two').show();given=[];document.activeElement=body;begin('live').show();out.liveAfterwards=result();
start();begin('one');view='home';begin('home again').show();given=[];document.activeElement=body;begin('live').show();out.leftBeforeItWasShown=result();
start();begin('one').show();given=[];begin('live').show();out.heldByThePage=result();
// A view letter: the new view takes the focus its control had, once, and never from someone who went on.
start();begin('one').show();given=[];document.activeElement=body;viewKeyHeld=true;begin('letter').show();out.letter=result();
given=[];document.activeElement=body;begin('live').show();out.letterOnce=result();
start();begin('one').show();given=[];viewKeyHeld=true;const next=begin('letter');document.activeElement=field;next.show();out.letterMovedOn=result();
console.log(JSON.stringify(out));
""")
    assert out['plain'] == {'given': ['one'], 'holds': 'one', 'scrolled': 1}
    assert out['overtaken'] == {'given': ['two'], 'holds': 'two', 'scrolled': 1}
    assert out['twice'] == {'given': ['three'], 'holds': 'three', 'scrolled': 1}
    assert out['fromTheMenu'] == {'given': ['two'], 'holds': 'two', 'scrolled': 1}
    # A person who went on, a page that stood there already and a page left again keep what they have.
    assert out['inAField'] == {'given': [], 'holds': 'field', 'scrolled': 0}
    assert out['inAFieldAbove'] == {'given': [], 'holds': 'field above', 'scrolled': 0}
    assert out['inAPanel'] == {'given': [], 'holds': 'panel', 'scrolled': 0}
    assert out['liveAfterwards'] == {'given': [], 'holds': 'body', 'scrolled': 1}
    assert out['leftBeforeItWasShown'] == {'given': [], 'holds': 'body', 'scrolled': 1}
    assert out['heldByThePage'] == {'given': ['live'], 'holds': 'live', 'scrolled': 1}
    assert out['letter'] == {'given': ['letter'], 'holds': 'letter', 'scrolled': 1}
    assert out['letterOnce'] == {'given': [], 'holds': 'body', 'scrolled': 1}
    assert out['letterMovedOn'] == {'given': [], 'holds': 'field', 'scrolled': 1}


def test_a_draw_overtaken_while_it_waits_for_the_lists_builds_no_page(client_modules):
    """Two draws of one page wait for the same lists. Only the newer one may be the page being built: an older one that
    went on took that place, and the newer page's panels, waiting to be mounted, never opened (a rule line's link)."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    build = cut(source, r'\n\s*(if \(needsDeferredCatalogues\(\) && !keepHeldCatalogues\(keepScheduleCatalogues\)\) \{.*?buildingPage\(content\);)')
    assert node(r"""
let renderSerial=0,quietRenderSerial=0,deferredPlannerBar=null,answer;
const lists=new Promise(done=>{answer=done;}),built=[],stopped=[],window={removeEventListener:(_,f)=>stopped.push(f.draw)};
const needsDeferredCatalogues=()=>true,keepHeldCatalogues=()=>false,keepScheduleCatalogues=false,ensureCatalogues=()=>lists,
  frameShown=false,keep=false,quiet=false,code=null;
const draw=async()=>{const serial=++renderSerial,el=()=>serial,buildingPage=page=>built.push(page),updating=Object.assign(()=>{},{draw:serial});
""" + build + r"""
};
const draws=[draw(),draw()];
answer();await Promise.all(draws);
console.log(JSON.stringify({built,stopped}));""") == {'built': [2], 'stopped': [1]}


def test_the_wait_for_the_page_that_shows_a_save_always_ends(client_modules):
    """#5136: a save's message waits for the Schedule drawn after it; a page left or a read that fails ends the wait."""
    asks = cut((client_modules / 'app.js').read_text(encoding='utf-8'), r'\n(onSaveDrawn\(.*?\n\}\);)')
    assert node(r"""
let ask,view,ownSaveCount,shownSaves,refreshFailed,redrawOwed,latestRender,reading;
const onSaveDrawn=f=>{ask=f;},schedSubPage=()=>false,refreshes={running:()=>reading};
""" + asks + r"""
async function said(end){
  view='schedule';ownSaveCount=1;shownSaves=0;refreshFailed=redrawOwed=false;latestRender=Promise.resolve();
  let settle,answer='waits';reading=new Promise((ok,no)=>{settle=error=>{reading=null;error?no(error):ok();};});
  void ask().then(fresh=>{answer=fresh;});
  await new Promise(done=>setTimeout(done,5));const before=answer;end(settle);
  await new Promise(done=>setTimeout(done,5));return [before,answer];
}
const out={shown:await said(settle=>{shownSaves=1;settle();}),
  left:await said(settle=>{view='home';settle(new Error('PAGE_LEFT'));}),  // leaving a page aborts its reads
  failed:await said(settle=>{refreshFailed=true;settle(new Error('offline'));}),
  heldBack:await said(settle=>{redrawOwed=true;settle();})};
shownSaves=1;out.there=ask();shownSaves=0;view='home';out.elsewhere=ask();
console.log(JSON.stringify(out));""") == {'shown': ['waits', True], 'left': ['waits', True], 'failed': ['waits', False],
                                          'heldBack': ['waits', False], 'there': None, 'elsewhere': None}


def test_in_place_schedule_redraw_under_held_pulse_keeps_hydrated_catalogues_until_popover_closes_or_navigation(client_modules):
    """Regression for PR 3098: while a Filter popover holds a non-own catalogue pulse on the loaded Schedule, an in-place
    Schedule redraw keeps already-hydrated catalogues without reading /api/catalogues, while navigating to another route
    or rota, closing the popover, or hydrating unhydrated catalogues still refreshes them."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    merge = cut(source, r'\n(function mergePulse\(older, newer\) \{.*?\n\})\n')
    defer = cut(source, r'\n(const deferPulse = \(pulse\) => \{.*?\};)\n')
    busy = cut(source, r'\n(const readerBusy = \(\) => .*?;)\n')
    on_pulse = live_state(source) + cut(source, r'\n(async function onPulse\(given\) \{.*?\n\})\n')
    hydrated_fn = cut(source, r'\n(const hydrated = .*?;)\n')
    current_fn = cut(source, r'\n(const cataloguesCurrent = .*?;)\n')
    needs_fn = cut(source, r'\n(const needsDeferredCatalogues = .*?;)\n')
    keep_fn = cut(source, r'\n(const keepHeldCatalogues = .*?;)\n')
    ensure_fn = cut(source, r'\n(function ensureCatalogues\(\) \{.*?\n\})\n')
    draw_gate = cut(source, r'\n\s*(const keepScheduleCatalogues = .*?;\n\s*try \{\n\s*if \(denied\)\n\s*throw denied;\n\s*if \(needsDeferredCatalogues\(\) && !keepHeldCatalogues\(keepScheduleCatalogues\)\) \{\n\s*await ensureCatalogues\(\);)')
    got = node(f"const {{withoutOwnCheck,hasListChange}}=await import({json.dumps((client_modules / 'edit_delta.js').as_uri())});" + r"""
let me={identity_id:'i',roles:['coordinator'],organisation:{input_revision:1,availability_revision:1}};
let polling=false,drops=0,reconnectQueued=false,connectionInterrupted=false,redrawOwed=false,pulseOwed=false,refreshFailed=false,drawFailure=null,
  deferredPulse=null,seenActivity=5,catalogues={_versions:{policies:'v1'}},catalogueDirty=0,catalogueClean=0,hydrating=null,
  inboxPulseKey='',inboxPending=null,burst=null,burstTimer=0,lastPoll=Date.now();
let view='schedule',routeParts=[],workspaceId='w1',workspaceListOffset=0,plannerMemo={id:'w1',offset:0};
const checkViewDraft=()=>workspaceId;
let popoverOpen=true;
const LIST_SCOPES=['catalogue','people','rules','access'],LIST_ROLES=['coordinator'],missingCatalogueIds=new Set();
const permits=()=>true,ownChange=()=>false,savingNow=()=>false,editingNow=()=>false;
const opsBusy=false,connected=true,refreshSkipped=false,autoChecking=false,checkJob=null,autoCheckKey='',
  renderSerial=0,stream={},streamResume=0,streamSeen=Date.now(),checkSettled=new Map(),BADGE_SOURCES={},
  paths={schedule:{live:['workspace','catalogue','people']},home:{live:[]},people:{live:['people','catalogue']}};
const document={visibilityState:'visible',querySelector:sel=>popoverOpen&&sel.includes('.popover')?{}:null,querySelectorAll:()=>[]};
const refreshes=[],listLoads=[];
const refresh=async(_,scopes)=>{refreshes.push(scopes?[...scopes]:null);};
const loadLists=async full=>{const d=catalogueDirty;listLoads.push(full);catalogueClean=Math.max(catalogueClean,d);catalogues={_versions:{policies:'v2'}};return true;};
const nothing=()=>{},sessionKey=()=>1,resuming=()=>false,sessionChanged=()=>false,background=async()=>{throw new Error('no read expected');};
const noticeNewVersion=nothing,inboxPulse=nothing,heldAlready=()=>false,remoteEdit=nothing,applyRemoteEdit=nothing,forgetSchedule=nothing,
  forgetReads=nothing,loadNavBadges=nothing,boot=nothing,showConnection=(ok,e)=>{if(!ok&&e)throw e;},flushPulse=nothing,redraw=nothing,
  renderPage=nothing,listen=nothing,applyDriftInputs=nothing,notifyChangedWhileEditing=nothing;
function liveNeeds(c){return paths[view].live.includes(c.scope);}
""" + merge + defer + busy + hydrated_fn + current_fn + needs_fn + keep_fn + ensure_fn + on_pulse + r"""
async function drawCatalogues({keep,reuseFor,serial,denied}){
""" + draw_gate + r"""
  }}catch(e){throw e;}
}
// 1. Non-own catalogue pulse arrives while Filter popover is open: pulse is held, catalogues marked dirty.
await onPulse({activity:6,input_revision:2,availability_revision:1,roles:['coordinator'],changes:[{scope:'catalogue',id:null}]});
// 10 s replay while popover stays open still holds it.
await onPulse(deferredPulse);
const afterHeld={held:!!deferredPulse,refreshes:refreshes.length,loads:listLoads.length,dirty:catalogueDirty>catalogueClean};
// 2. In-place Schedule redraw (filter change while popover is open) reads nothing and preserves dirty flag.
await drawCatalogues({keep:true,reuseFor:10,serial:10});
const inPlaceWhileOpen={loads:listLoads.length,dirty:catalogueDirty>catalogueClean};
// 3. Switching to a different rota (even before popover closes) refreshes catalogues.
workspaceId='w2';
await drawCatalogues({keep:true,reuseFor:11,serial:11});
const differentRota={loads:listLoads.length,dirty:catalogueDirty>catalogueClean};
// 4. Dirty again while popover open on w2, then navigating (reuseFor=0) refreshes catalogues.
plannerMemo={id:'w2',offset:0};
await onPulse({activity:7,input_revision:3,availability_revision:1,roles:['coordinator'],changes:[{scope:'catalogue',id:null}]});
await drawCatalogues({keep:true,reuseFor:0,serial:12});
const navRefresh={loads:listLoads.length,dirty:catalogueDirty>catalogueClean};
// 5. Dirty again while popover open, then popover closes -> in-place redraw refreshes immediately.
await onPulse({activity:8,input_revision:4,availability_revision:1,roles:['coordinator'],changes:[{scope:'catalogue',id:null}]});
popoverOpen=false;
await drawCatalogues({keep:true,reuseFor:13,serial:13});
const afterClose={loads:listLoads.length,dirty:catalogueDirty>catalogueClean};
// 6. Unhydrated catalogues always load even during an in-place Schedule redraw while busy.
popoverOpen=true;catalogues={people:[]};
await drawCatalogues({keep:true,reuseFor:14,serial:14});
const unhydratedLoad={loads:listLoads.length,hydrated:hydrated()};
// 7. Replaying held pulse after popover closes triggers refresh.
popoverOpen=false;
await onPulse(deferredPulse);
const replayedAfterClose={held:!!deferredPulse,refreshes:refreshes.slice()};
// A refusal handed over is told as it is: the lists, still waiting to be read, are not asked for again.
catalogueDirty++;const beforeRefusal=listLoads.length,refusal=new Error('Not available for your role.');
const told=await drawCatalogues({keep:true,reuseFor:0,serial:15,denied:refusal}).catch(e=>e===refusal);
const refusedDraw={told,asked:listLoads.length-beforeRefusal};catalogueClean=catalogueDirty;
// A foreign edit with no session rows waits behind the same popover, then invalidates this rota's Fix list.
const discarded=[],forgetDraftFixes=id=>discarded.push(id);
popoverOpen=true;
await onPulse({activity:9,input_revision:4,availability_revision:1,roles:['coordinator'],changes:[{scope:'workspace',id:'w2'}]});
const waiting=[discarded.length,refreshes.length];
popoverOpen=false;await onPulse(deferredPulse);
const bare={waiting,discarded,refreshes:refreshes.slice(1)};
console.log(JSON.stringify({afterHeld,inPlaceWhileOpen,differentRota,navRefresh,afterClose,unhydratedLoad,replayedAfterClose,refusedDraw,bare}));""")
    assert got == {
        'afterHeld': {'held': True, 'refreshes': 0, 'loads': 0, 'dirty': True},
        'inPlaceWhileOpen': {'loads': 0, 'dirty': True},
        'differentRota': {'loads': 1, 'dirty': False},
        'navRefresh': {'loads': 2, 'dirty': False},
        'afterClose': {'loads': 3, 'dirty': False},
        'unhydratedLoad': {'loads': 4, 'hydrated': True},
        'replayedAfterClose': {'held': False, 'refreshes': [['catalogue']]},
        'refusedDraw': {'told': True, 'asked': 0},
        'bare': {'waiting': [0, 1], 'discarded': ['w2'], 'refreshes': [['workspace']]},
    }, got


def test_people_only_live_pulse_forgets_kept_replies_without_forgetting_own_or_held_pulses(client_modules):
    """Issue 803: a non-own people-only live change on Home (pulse.activity unchanged) forgets kept replies even though
    Home does not redraw for people; own-actor changes do not spuriously forget kept replies, and a held pulse under an
    open dialog forgets only when applied."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    merge = cut(source, r'\n(function mergePulse\(older, newer\) \{.*?\n\})\n')
    defer = cut(source, r'\n(const deferPulse = \(pulse\) => \{.*?\};)\n')
    busy = cut(source, r'\n(const readerBusy = \(\) => .*?;)\n')
    on_pulse = live_state(source) + cut(source, r'\n(async function onPulse\(given\) \{.*?\n\})\n')
    api = (client_modules / 'api.js').read_text(encoding='utf-8')
    own = cut(api, r'\n(const ownKeys = new Set\(\);)\n') + cut(api, r'\n(export const ownChange = .*?;)\n').replace('export ', '')
    got = node(f"const {{withoutOwnCheck,hasListChange}}=await import({json.dumps((client_modules / 'edit_delta.js').as_uri())});" + r"""
let me={identity_id:'i',roles:['coordinator'],organisation:{input_revision:1,availability_revision:1}};
let polling=false,drops=0,reconnectQueued=false,connectionInterrupted=false,redrawOwed=false,pulseOwed=false,refreshFailed=false,drawFailure=null,
  deferredPulse=null,seenActivity=5,catalogues={},catalogueDirty=0,catalogueClean=0,inboxPulseKey='',inboxPending=null,
  burst=null,burstTimer=0,lastPoll=Date.now(),plannerMemo=null;
const LIST_SCOPES=['catalogue','people','rules','access'],missingCatalogueIds=new Set();
const view='home',routeParts=[],opsBusy=false,connected=true,refreshSkipped=false,workspaceId='',
  autoChecking=false,checkJob=null,autoCheckKey='',renderSerial=0,stream={},streamResume=0,streamSeen=Date.now(),
  checkSettled=new Map(),BADGE_SOURCES={},paths={home:{live:['catalogue']},schedule:{live:['workspace','catalogue','people']}};
let dialogOpen=false;
const savingNow=()=>false,editingNow=()=>false;
const document={visibilityState:'visible',querySelector:sel=>dialogOpen&&sel.includes('dialog')?{}:null,querySelectorAll:()=>[]};
const refreshes=[],forgot=[];
const refresh=async(_,scopes)=>{refreshes.push(scopes?[...scopes]:null);};
const forgetReads=(scopes,changes)=>{forgot.push({scopes:scopes?[...scopes]:null,changes:changes?changes.map(c=>({scope:c.scope,id:c.id})):null});};
const nothing=()=>{},sessionKey=()=>1,resuming=()=>false,sessionChanged=()=>false,background=async()=>{throw new Error('no read expected');};
const noticeNewVersion=nothing,inboxPulse=nothing,heldAlready=()=>false,remoteEdit=nothing,applyRemoteEdit=nothing,forgetSchedule=nothing,
  loadNavBadges=nothing,boot=nothing,showConnection=(ok,e)=>{if(!ok&&e)throw e;},flushPulse=nothing,redraw=nothing,
  renderPage=nothing,listen=nothing,applyDriftInputs=nothing,notifyChangedWhileEditing=nothing;
function liveNeeds(c){return paths[view].live.includes(c.scope);}
""" + own + merge + defer + busy + on_pulse + r"""
const pulse=changes=>({activity:5,input_revision:1,availability_revision:1,roles:['coordinator'],changes});
// 1. Own-actor people change (unchanged activity): neither redraws nor forgets kept replies.
ownKeys.add('k-own');
await onPulse(pulse([{scope:'people',id:'p1',command:'k-own'}]));
const afterOwn={forgot:forgot.splice(0),refreshes:refreshes.splice(0)};
// 2. Non-own people-only change on Home (unchanged activity): forgets kept replies without redrawing Home.
await onPulse(pulse([{scope:'people',id:'p2'}]));
const afterForeignPeople={forgot:forgot.splice(0),refreshes:refreshes.splice(0)};
// 3. Mixed own + non-own change with unchanged activity: forgets only the non-own change.
await onPulse(pulse([{scope:'people',id:'p1',command:'k-own'},{scope:'people',id:'p3'}]));
const afterMixed={forgot:forgot.splice(0),refreshes:refreshes.splice(0)};
// 4. Held pulse under open dialog: does not forget while held, forgets when replayed after dialog closes.
dialogOpen=true;
await onPulse(pulse([{scope:'catalogue',id:'people'},{scope:'people',id:null}]));
const whileHeld={held:!!deferredPulse,forgot:forgot.splice(0),refreshes:refreshes.splice(0)};
dialogOpen=false;
await onPulse(deferredPulse);
const afterReplay={held:!!deferredPulse,forgot:forgot.splice(0),refreshes:refreshes.splice(0)};
console.log(JSON.stringify({afterOwn,afterForeignPeople,afterMixed,whileHeld,afterReplay}));""")
    assert got == {
        'afterOwn': {'forgot': [], 'refreshes': []},
        'afterForeignPeople': {'forgot': [{'scopes': ['people'], 'changes': [{'scope': 'people', 'id': 'p2'}]}], 'refreshes': []},
        'afterMixed': {'forgot': [{'scopes': ['people'], 'changes': [{'scope': 'people', 'id': 'p3'}]}], 'refreshes': []},
        'whileHeld': {'held': True, 'forgot': [], 'refreshes': []},
        'afterReplay': {'held': False, 'forgot': [{'scopes': ['catalogue', 'people'], 'changes': [{'scope': 'catalogue', 'id': 'people'}, {'scope': 'people', 'id': None}]}], 'refreshes': [['catalogue']]},
    }, got


def test_save_refresh_does_not_rebuild_the_page_opened_during_its_reads(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    refresh = live_state(source) + cut(source, r'\n(async function refreshOnce\(stale.*?\n\})\n')
    got = node(r"""
let me={}, bootAttempt=0, drops=0, page='schedule/', release, refreshForeground=page, refreshScopes, refreshSteady='', refreshChanges=[],
  accessRead, inPlace=true, refreshSkipped, refreshFailed, redrawOwed=false, foregroundRender=false, pageFailed=false;
const savedKinds=new Set(['workspace.publish']), routeParts=[], draws=[];
const pageStep=()=>page, sessionKey=()=>1, view='insights', manualAccessRead=()=>{};
const forgetReads=()=>{}, readAfresh=()=>{}, applyDisplay=()=>{}, showConnection=()=>{}, loadNavBadges=()=>{};
const ME_SCOPES=[], LIST_SCOPES=[], loadCatalogues=async()=>{}, readerBusy=()=>false;
const background=()=>new Promise(resolve=>{release=()=>resolve(me);});
const renderPage=async()=>draws.push([page,foregroundRender]);
const sessionChanged=()=>false, document={querySelector:()=>null}, followAccess=()=>false;
const notify=message=>{throw new Error(message);};
""" + NO_PRESS + refresh + r"""
const pending=refreshOnce();
page='insights/workload';
release();
await pending;
refreshForeground=page;
const samePage=refreshOnce();
release();
await samePage;
console.log(JSON.stringify(draws));""")
    assert got == [['insights/workload', True]]


@pytest.mark.parametrize('foreground', [True, False], ids=['own_refresh', 'live_update'])
def test_a_refusal_for_a_page_left_meanwhile_is_not_shown_on_the_next_one(client_modules, foreground):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    refresh = live_state(source) + cut(source, r'\n(async function refreshOnce\(stale.*?\n\})\n')
    got = node(r"""
let me={}, bootAttempt=0, drops=0, page='people/', refuse, refreshForeground=null, refreshScopes, refreshSteady='', refreshChanges=[], accessRead,
  inPlace=true, refreshSkipped, refreshFailed=false, redrawOwed=false, foregroundRender=false, pageFailed=false, drawFailure=null;
const savedKinds=new Set(), routeParts=[], shown=[];
const pageStep=()=>page, sessionKey=()=>1, view='people', refused=e=>e.status===403, failedPageName=()=>'People';
const forgetReads=()=>{}, readAfresh=()=>{}, applyDisplay=()=>{}, loadNavBadges=()=>{}, readerBusy=()=>false;
const showConnection=()=>shown.push('banner'), notify=()=>shown.push('message');
const renderPage=async(_quiet,_before,denied)=>shown.push(denied?.message||'drawn');
const ME_SCOPES=[], LIST_SCOPES=[], loadCatalogues=async()=>{}, sessionChanged=()=>false, document={querySelector:()=>null};
const background=()=>new Promise((_,reject)=>{refuse=()=>reject(Object.assign(new Error('Not available for your role.'),{status:403}));});
""" + refresh + r"""
const runs=[];
for(const next of ['home/','people/']){
  shown.length=0;refreshFailed=false;page='people/';refreshForeground=""" + json.dumps(foreground) + r"""?page:null;
  const run=refreshOnce();page=next;refuse();await run;runs.push([...shown,refreshFailed]);}
console.log(JSON.stringify(runs));""")
    assert got == [[True], ['Not available for your role.', True]]  # and never counts as a refresh that read


def test_schedule_does_not_choose_its_opening_rota_from_a_kept_list(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    read_list = cut(source, r'\n\s*(const readList = .*?\n\s*const page = .*?;)\n')
    got = node(r"""
const planner=true, memo=null, listAhead=null, workspaceListOffset=0;
const get=async()=>({workspaces:[{status:'draft'}]});
const background=async()=>({workspaces:[{status:'submitted'}]});
async function read(workspaceId='',draftNone=false,sourcePublication='',bareSchedule=false){
""" + read_list + r"""
  return page.workspaces[0].status;
}
console.log(JSON.stringify([await read(),await read('selected'),await read('',true),await read('',false,'version'),await read('',false,'',true)]));
""")
    assert got == ['submitted', 'draft', 'draft', 'draft', 'draft']


def test_the_auto_schedule_panel_starts_from_the_settings_captured_with_the_rota(client_modules):
    """The set-up panel's defaults are the ones the rota's job list returns (captured with the draft), over the
    engine's; only a reply without them falls back to the department's current values. A baseline capture or refresh,
    or a department settings save, drops the jobs read. Apply updates the run already held. Undo or Redo drops it and
    counts an epoch, so a jobs read begun before it (one that still says the run is applied) is never drawn after it."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    defaults = cut(source, r'\n\s*(const defaults = \{ \.\.\.capability\.default_options, .*?\};)\n')
    patch_jobs = cut(source, r"\n\s*(if \(kind === 'generation\.apply'\).*?)\n\s*const id = r\?")
    got = node(r"""
const me={department:{generation_defaults:{search_minutes:6,max_search_minutes:30}}};
const capability={default_options:{search_minutes:5,max_search_minutes:60,mode:'fill_gaps'}};
const panel=initialJobs=>{""" + defaults + r"""return defaults;};
const old={id:'run',workspace_id:'draft',status:'succeeded',revision:2};
const job={...old,status:'applied',revision:3};
const applyWrote=reply=>reply?.reconciliation?.status==='applied';
let generationApplyEpoch=0;
const seenActivity=4;
const patched=(kind,r={})=>{let lastJobs={id:'draft',activity:4,outcome:{status:'loaded',data:{jobs:[old]}}};""" + patch_jobs + r"""return lastJobs;};
console.log(JSON.stringify({
  captured:panel({generation_defaults:{search_minutes:4}}),
  none:panel({generation_defaults:{}}),
  older:panel({jobs:[]}),
  drops:['workspace.baseline.capture','workspace.baseline.refresh.apply','department.settings','generation.apply','shift.update'].map(kind=>patched(kind)===null),
  applied:patched('generation.apply',{reconciliation:{status:'applied'},job}).outcome.data.jobs[0].status,
  undone:['workspace.undo','workspace.redo'].map(kind=>{const before=generationApplyEpoch;return [patched(kind)===null,generationApplyEpoch-before];})}));""")
    assert got['captured'] == {'search_minutes': 4, 'max_search_minutes': 60, 'mode': 'fill_gaps'}
    assert got['none'] == {'search_minutes': 5, 'max_search_minutes': 60, 'mode': 'fill_gaps'}
    assert got['older'] == {'search_minutes': 6, 'max_search_minutes': 30, 'mode': 'fill_gaps'}
    assert got['drops'] == [True, True, True, True, False]
    assert got['applied'] == 'applied'
    assert got['undone'] == [[True, 1], [True, 1]]


def test_a_failed_refresh_toasts_only_when_the_page_shows_nothing_of_its_own(client_modules):
    """A refresh failing over rows keeps their stale banner, over a page that did not load its own Retry: no toast,
    so a pulse after pulse does not repeat one. Only a page with neither says the refresh failed."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    refresh = live_state(source) + cut(source, r'\n(async function refreshOnce\(stale.*?\n\})\n')
    got = node(r"""
let me={}, bootAttempt=0, drops=0, refreshForeground=null, refreshScopes, refreshSteady='', refreshChanges=[], accessRead, inPlace=true, refreshSkipped,
  refreshFailed=false, redrawOwed=false, foregroundRender=false, pageFailed=false, banner=null, drawFailure=null;
const savedKinds=new Set(), routeParts=[], toasts=[];
const pageStep=()=>'people/', sessionKey=()=>1, view='people';
const refused=e=>e.status===403, failedPageName=()=>'People';
const forgetReads=()=>{}, readAfresh=()=>{}, applyDisplay=()=>{}, showConnection=()=>{}, loadNavBadges=()=>{}, transientRead=()=>true;
const ME_SCOPES=[], LIST_SCOPES=[], loadCatalogues=async()=>{}, readerBusy=()=>false, renderPage=async()=>{};
const background=async()=>{throw new Error('Connection lost.');};
const sessionChanged=()=>false, document={querySelector:()=>banner};
const notify=message=>toasts.push(message);
""" + refresh + r"""
const runs=[];
for(const [failed,shown] of [[false,null],[false,{}],[true,null],[true,null]]){
  pageFailed=failed;banner=shown;toasts.length=0;await refreshOnce();runs.push([toasts.length,refreshFailed]);}
console.log(JSON.stringify(runs));""")
    assert got == [[1, True], [0, True], [0, True], [0, True]]


def test_a_start_whose_lists_fail_says_the_page_did_not_load(client_modules):
    """Signed in with the frame drawn, People, Requests or Rules whose lists fail at start-up say only that the page did
    not load, in the page with Retry; before the frame (the account unread) and on the Schedule, the start-up screen."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    start = cut(source, r'\n(function startFailed\(.*?\n\})\n')
    got = node(r"""
let view='people', pageFailed=false, shown=null;
const calls=[], boot=async()=>calls.push('boot');
const bootFailure=(e,retry,signedIn)=>calls.push(['start-up screen',signedIn]);
const el=(tag,attrs,...children)=>children[0];
const readFailed=(name,e,retry)=>({name,message:e.message,retry:typeof retry});
const failedPageName=()=>view==='people'?'People':'the schedule';
const endPresses=()=>{};  // no button is held down
const document={querySelector:()=>({replaceChildren:node=>{shown=node;}})};
""" + start + r"""
const e=new Error('Connection lost.'),runs=[];
for(const [page,framed] of [['people',false],['people',true],['schedule',true]]){
  view=page;pageFailed=false;shown=null;calls.length=0;startFailed(e,framed);runs.push([calls.slice(),shown,pageFailed]);}
console.log(JSON.stringify(runs));""")
    assert got == [
        [[['start-up screen', True]], None, False],
        [[], {'name': 'People', 'message': 'Connection lost.', 'retry': 'function'}, True],
        [[['start-up screen', True]], None, False],
    ]


def test_requests_badge_requires_a_person_link_for_staff_only(client_modules):
    """Unlinked staff accounts have no personal requests or swaps, so loadNavBadges must not query
    /api/requests/all for them; linked staff and unlinked coordinators/approvers still fetch the badge."""
    from apps.api.auth import effective_roles

    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    permits_fn = cut(source, r'\n(const permits = .*?;)\n')
    badge_sources = cut(source, r'\n(const ROTA_KINDS = .*?;\s*const BADGE_SOURCES = \{.*?\};)\n')
    load_badges = 'const allowed=()=>true;\n' + cut(source, r'\n(async function loadNavBadges\(force.*?\n\})\n')
    cases = [
        ('unlinked_staff', ['staff'], None, False),
        ('linked_staff', ['staff'], 'person-1', True),
        ('unlinked_coordinator', ['coordinator'], None, True),
        ('unlinked_approver', ['approver'], None, True),
        ('unlinked_staff_coordinator', ['staff', 'coordinator'], None, True),
        ('unlinked_staff_approver', ['staff', 'approver'], None, True),
        ('unlinked_staff_credentialer', ['staff', 'credentialer'], None, False),
        ('unlinked_admin', sorted(effective_roles({'admin'})), None, True),
        ('linked_programme_lead', ['programme_lead'], 'person-1', False),
        ('linked_auditor', ['auditor'], 'person-1', False),
        ('linked_credentialer', ['credentialer'], 'person-1', False),
    ]
    got = node(
        f"const {{CAPABILITY,hasAccess}}=await import({json.dumps((client_modules / 'dom.js').as_uri())});\n"
        f"const cases={json.dumps([[name, roles, pid] for name, roles, pid, _ in cases])};\n"
        + r"""
let me=null,navBadges={},badgesLoaded=0,badgesRun=0,badgesLoading=false,badgesOwed=null,rotaTotal=0,applied=0,unreadShown=0;
const view='people',seenUnread=null,urls=[];
const scheduleBadge=()=>undefined,setScheduleReviews=()=>{},reviewAttention=()=>null,
  unreadCount=n=>({text:String(n),label:`${n} unread`}),
  setupCounts=async()=>null,ctx=()=>({}),requiredSteps=()=>[],stepDone=()=>true,
  applyNavBadges=()=>{applied+=1;};
const background=async path=>{
  urls.push(path);
  if(path.startsWith('/api/requests/all'))return {counts:{to_decide:2}};
  if(path.startsWith('/api/notifications'))return {unread_total:1};
  if(path.startsWith('/api/workspaces'))return {total:0,workspaces:[]};
  return {};
};
""" + permits_fn + "\n" + badge_sources + "\n" + load_badges + r"""
const results={};
for(const [name,roles,person_id] of cases){
  me={roles,person_id};navBadges={};badgesLoaded=0;badgesLoading=false;badgesOwed=null;applied=0;urls.length=0;
  await loadNavBadges(true);
  const full=urls.slice(),fullBadge=navBadges.requests??null;
  urls.length=0;
  await loadNavBadges(true,[],new Set(['requests']));
  results[name]={full,scoped:urls.slice(),badge:fullBadge,applied};
}
console.log(JSON.stringify(results));""")
    for name, _, _, wants_requests in cases:
        entry = got[name]
        assert '/api/notifications?limit=1' in entry['full'], (name, entry)
        assert entry['applied'] == 2, (name, entry)
        fetched_full = '/api/requests/all?status=waiting&limit=1' in entry['full']
        fetched_scoped = '/api/requests/all?status=waiting&limit=1' in entry['scoped']
        assert fetched_full is wants_requests, (name, entry)
        assert fetched_scoped is wants_requests, (name, entry)
        if wants_requests:
            assert entry['badge'] == {'text': '2', 'label': '2 waiting for you'}, (name, entry)
        else:
            assert entry['badge'] is None, (name, entry)


def test_audit_words_account_and_invitation_sentences_are_grammatical(client_modules):
    """Invitation and account audit actions produce natural sentences without appending 'an account' awkwardly."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    audit_noun = cut(source, r'\n(const AUDIT_NOUN = \{.*?\};)\n')
    audit_verb = cut(source, r'\n(const AUDIT_VERB = \{.*?\};)\n')
    audit_words = cut(source, r'\n(function auditWords\(action, n = 1, e\) \{.*?\n\})\n')
    got = node(
        f"const {{AUDIT_ACTION_CATALOGUE}}=await import({json.dumps((client_modules / 'generated.js').as_uri())});\n"
        + f"const {{aOrAn}}=await import({json.dumps((client_modules / 'dom.js').as_uri())});\n"
        + r"""
const singularOf=()=>'record',kindLabel=()=>'',find=()=>undefined,plural=(n,one,many)=>`${n} ${n===1?one:many}`;
""" + audit_noun + "\n" + audit_verb + "\n" + audit_words + r"""
const line=(actor,action,n,e)=>{const w=auditWords(action,n,e);return `${actor} ${w.verb}${w.what?` ${w.what}`:''}`;};
console.log(JSON.stringify({
  accepted_self: line('Staff 01', 'account.invite_accepted', 1, {actor_display_name:'Staff 01', target_label:'Staff 01'}),
  accepted_other: line('Staff 01', 'account.invite_accepted', 1, {actor_display_name:'Staff 01', target_label:'Staff 01 · Staff'}),
  linked_self: line('Staff 01', 'account.invite_accepted', 1, {actor_id:'a', target_id:'a', actor_display_name:'Staff 01', target_label:'Staff'}),
  same_name: line('Staff 01', 'account.invite_accepted', 1, {actor_id:'a', target_id:'b', actor_display_name:'Staff 01', target_label:'Staff 01'}),
  accepted_no_row: line('Staff 01', 'account.invite_accepted', 1),
  accepted_many: line('Staff 01', 'account.invite_accepted', 2),
  invite_named: line('Admin', 'account.invite', 1, {actor_display_name:'Admin', target_label:'Invited Person (test) · Staff'}),
  invite_unnamed: line('Admin', 'account.invite', 1),
  invite_many: line('Admin', 'account.invite', 3),
  resend_named: line('Admin', 'account.resend', 1, {actor_display_name:'Admin', target_label:'Invited Person (test)'}),
  resend_unnamed: line('Admin', 'account.resend', 1),
  revoke_named: line('Admin', 'account.revoke_invite', 1, {actor_display_name:'Admin', target_label:'Invited Person (test)'}),
}));""")
    assert got == {
        'accepted_self': 'Staff 01 accepted their invitation',
        'accepted_other': 'Staff 01 accepted their invitation for “Staff 01 · Staff”',
        'linked_self': 'Staff 01 accepted their invitation',
        'same_name': 'Staff 01 accepted their invitation for “Staff 01”',
        'accepted_no_row': 'Staff 01 accepted their invitation',
        'accepted_many': 'Staff 01 accepted their invitation 2 times',
        'invite_named': 'Admin invited “Invited Person (test) · Staff”',
        'invite_unnamed': 'Admin invited a person',
        'invite_many': 'Admin invited 3 people',
        'resend_named': 'Admin resent an invitation for “Invited Person (test)”',
        'resend_unnamed': 'Admin resent an invitation for an account',
        'revoke_named': 'Admin revoked an invitation for “Invited Person (test)”',
    }, got


def test_reveal_selected_tab_scrolls_horizontally_to_keep_selected_tab_in_view(client_modules):
    """revealSelectedTab adjusts strip.scrollLeft to bring a clipped right or left tab fully inside the strip."""
    got = node(
        f"globalThis.document={{cookie:''}};globalThis.matchMedia=()=>({{matches:false,addEventListener(){{}}}});"
        f"globalThis.getComputedStyle=()=>({{paddingLeft:'3px',paddingRight:'3px'}});"
        f"const {{revealSelectedTab}}=await import({json.dumps((client_modules / 'dom.js').as_uri())});"
        r"""
function fakeStrip(tabRect, scrollLeft){
  const tab={getBoundingClientRect:()=>tabRect};
  const strip={
    isConnected:true,scrollWidth:420,clientLeft:1,clientWidth:354,scrollLeft,
    querySelector:()=>tab,
    getBoundingClientRect:()=>({left:17,right:373,top:0,bottom:36,width:356,height:36}),
  };
  revealSelectedTab(strip);
  return strip.scrollLeft;
}
console.log(JSON.stringify({
  rightClipped: fakeStrip({left:345,right:433}, 0),
  leftClipped: fakeStrip({left:5,right:80}, 60),
  alreadyVisible: fakeStrip({left:50,right:130}, 20),
}));""")
    assert got == {'rightClipped': 64, 'leftClipped': 44, 'alreadyVisible': 20}, got


def test_reveal_selected_tab_updates_scroll_fade_cues_and_tracks_scroll_events(client_modules):
    """Issue 1395: revealSelectedTab keeps fade-start/fade-end in sync for overflowing tab strips, clears them when all
    tabs fit, and attaches one passive scroll listener to keep cues live during manual horizontal scrolling."""
    got = node(
        f"globalThis.document={{cookie:''}};globalThis.matchMedia=()=>({{matches:false,addEventListener(){{}}}});"
        f"globalThis.getComputedStyle=()=>({{paddingLeft:'2px',paddingRight:'2px'}});"
        f"const {{revealSelectedTab}}=await import({json.dumps((client_modules / 'dom.js').as_uri())});"
        r"""
function makeStrip(scrollWidth, clientWidth, tabRect, scrollLeft = 0) {
  const classes = new Set();
  const listeners = [];
  const tab = { getBoundingClientRect: () => tabRect };
  const strip = {
    isConnected: true, scrollWidth, clientLeft: 1, clientWidth, scrollLeft,
    querySelector: () => tab,
    getBoundingClientRect: () => ({ left: 16, right: 16 + clientWidth + 2, top: 0, bottom: 48, width: clientWidth + 2, height: 48 }),
    classList: {
      toggle: (name, on) => { if (on) classes.add(name); else classes.delete(name); },
      contains: name => classes.has(name),
    },
    addEventListener: (ev, fn, opts) => { listeners.push({ ev, fn, opts }); },
  };
  const snap = () => ({ scrollLeft: strip.scrollLeft, start: classes.has('fade-start'), end: classes.has('fade-end'), listeners: listeners.length });
  return { strip, listeners, snap };
}

// 1. Overflowing strip on first tab (e.g., Access with wide counts): shows fade-end cue.
const first = makeStrip(380, 356, { left: 19, right: 145 }, 0);
revealSelectedTab(first.strip);
const atStart = first.snap();
// Scrolling to middle fires the passive scroll listener and shows both cues.
first.strip.scrollLeft = 12;
first.listeners[0]?.fn();
const atMiddle = first.snap();
// Scrolling to the far right clears fade-end and keeps fade-start.
first.strip.scrollLeft = 24;
first.listeners[0]?.fn();
const atEnd = first.snap();
// Calling revealSelectedTab again does not register a second scroll listener.
revealSelectedTab(first.strip);
const listenerCountAfterRepeat = first.listeners.length;

// 2. Last tab selected and clipped on right: scrolls fully into view, sets fade-start and clears fade-end.
const last = makeStrip(380, 356, { left: 265, right: 395 }, 0);
revealSelectedTab(last.strip);
const selectedLast = last.snap();

// 3. Non-overflowing strip (all tabs fit): neither fade cue is set.
const fits = makeStrip(340, 356, { left: 19, right: 130 }, 0);
revealSelectedTab(fits.strip);
const allFit = fits.snap();

console.log(JSON.stringify({ atStart, atMiddle, atEnd, listenerCountAfterRepeat, selectedLast, allFit }));""")
    assert got == {
        'atStart': {'scrollLeft': 0, 'start': False, 'end': True, 'listeners': 1},
        'atMiddle': {'scrollLeft': 12, 'start': True, 'end': True, 'listeners': 1},
        'atEnd': {'scrollLeft': 24, 'start': True, 'end': False, 'listeners': 1},
        'listenerCountAfterRepeat': 1,
        'selectedLast': {'scrollLeft': 24, 'start': True, 'end': False, 'listeners': 1},
        'allFit': {'scrollLeft': 0, 'start': False, 'end': False, 'listeners': 1},
    }, got


def test_rule_effects_draft_selection_prefers_open_schedule_draft_ahead_of_sooner_upcoming_draft(client_modules):
    """Rule effects choose covering-today first, else the open Schedule draft, else nearest upcoming, else newest."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    current_drafts = cut(source, r'\n(let draftChoice = null;\nconst currentDrafts = .*?Promise\.resolve\(null\)\);)\n')
    got = node(r"""
const CAPABILITY={COORDINATOR:'coordinator',APPROVER:'approver'};
const departmentToday=()=> '2026-10-03';
let workspaceId='',allowed=true,workspaces=[],reads=[];
const permits=()=>allowed;
const get=async path=>{reads.push(path);return {workspaces};};
""" + current_drafts + r"""
async function pick(list,openId='',canRead=true){
  draftChoice=null;workspaces=list;workspaceId=openId;allowed=canRead;reads=[];
  const res=await currentDrafts();
  return {chosen:res?.chosen??null,order:res?.drafts.map(w=>w.id)??[],reads};
}
const nov={id:'nov',status:'draft',starts_on:'2026-11-01',ends_on:'2026-12-01',base_publication_id:null};
const dec={id:'dec',status:'draft',starts_on:'2026-12-01',ends_on:'2027-01-01',base_publication_id:null};
const cov={id:'cov',status:'draft',starts_on:'2026-09-27',ends_on:'2026-10-04',base_publication_id:null};
const cov2={id:'cov2',status:'draft',starts_on:'2026-10-01',ends_on:'2026-10-10',base_publication_id:null};
const ended={id:'oct',status:'draft',starts_on:'2026-09-01',ends_on:'2026-10-01',base_publication_id:null};
const amend={id:'amd',status:'draft',starts_on:'2026-09-27',ends_on:'2026-10-04',base_publication_id:'pub-1'};
const pub={id:'pub',status:'published',starts_on:'2026-09-27',ends_on:'2026-10-04',base_publication_id:null};
console.log(JSON.stringify({
  upcoming_open_later:await pick([nov,dec],'dec'),
  upcoming_none_open:await pick([nov,dec],''),
  covering_beats_upcoming_open:await pick([cov,dec],'dec'),
  covering_prefers_open_covering:await pick([cov,cov2],'cov2'),
  ended_open_beats_upcoming:await pick([ended,nov],'oct'),
  amendment_skipped_when_not_open:await pick([amend,nov],''),
  amendment_chosen_when_open:await pick([amend,nov],'amd'),
  ignores_non_draft:await pick([pub],'pub'),
  no_permission:await pick([nov,dec],'dec',false),
}));""")
    assert got['upcoming_open_later'] == {'chosen': 'dec', 'order': ['dec', 'nov'], 'reads': ['/api/workspaces?limit=50&offset=0']}
    assert got['upcoming_none_open']['chosen'] == 'nov'
    assert got['covering_beats_upcoming_open']['chosen'] == 'cov'
    assert got['covering_prefers_open_covering']['chosen'] == 'cov2'
    assert got['ended_open_beats_upcoming']['chosen'] == 'oct'
    assert got['amendment_skipped_when_not_open']['chosen'] == 'nov'
    assert got['amendment_chosen_when_open']['chosen'] == 'amd'
    assert got['ignores_non_draft'] == {'chosen': None, 'order': [], 'reads': ['/api/workspaces?limit=50&offset=0']}
    assert got['no_permission'] == {'chosen': None, 'order': [], 'reads': []}


def test_guard_draft_edits_retry_handoff_waits_for_proposal_confirmation(client_modules):
    """When Pending proposal status unavailable retries and finds a waiting proposal, closing the first dialog must
    not trigger its onClose cancellation before askProposalEdit resolves."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    guard = cut(source, r'\n(guardDraftEdits\(async \(kind, payload, target\) => \{.*?\n\}\);)\n')
    got = node(r"""
let registeredGuard;
const guardDraftEdits = fn => { registeredGuard = fn; };
const CAPABILITY = { COORDINATOR: 'coordinator' };
const permits = () => true;
const view = 'schedule', workspaceId = 'draft-1', seenActivity = 1;
const data = { workspace: { id: 'draft-1', status: 'draft', archived_at: null } };
const scheduleCache = { drafts: new Map([['draft-1', data]]) };
let lastJobs = null;
const letStale = new Set();
const waiting = { id: 'gen-1', kind: 'generation', status: 'succeeded' };
let showProposal = true;
const proposalShown = () => showProposal;
const waitingJob = () => waiting;
const el = (tag, _attrs, ...children) => ({ tag, children, replaceChildren() {} });
const button = (label, onClick) => ({ label, onClick });
const unavailableNote = () => ({ note: true });
let retryCalls = 0, askCalls = 0, nextAskAnswer = true;
const readJobs = async () => {
  retryCalls++;
  if (retryCalls === 1) return { status: 'unavailable', error: new Error('network down') };
  return { status: 'loaded', data: { jobs: [waiting] } };
};
const askProposalEdit = async (_d, job) => { askCalls++; return nextAskAnswer && job.id === 'gen-1'; };
let activeActions = [];
let activeClose = () => {};
const showDialog = (_title, _sub, build) => {
  const closeHooks = [];
  const close = () => { for (const fn of closeHooks) fn(); };
  const body = { append(...nodes) { activeActions = nodes.flatMap(n => n.children || [n]).filter(x => x && typeof x.onClick === 'function'); } };
  activeClose = close;
  build(body, close, null, fn => closeHooks.push(fn));
};
""" + guard + r"""
// Case 1: Retry finds waiting proposal -> hands off to askProposalEdit -> Edit anyway returns true
const p1 = registeredGuard('shift.update', { workspace_id: 'draft-1' }, '');
await new Promise(r => setImmediate(r));
const retryBtn = activeActions.find(b => b.label === 'Retry check');
await retryBtn.onClick();
const allowAfterRetry = await p1;

// Case 2: Dismissing the unavailable dialog without handoff returns false
retryCalls = 0; askCalls = 0;
const p2 = registeredGuard('shift.update', { workspace_id: 'draft-1' }, '');
await new Promise(r => setImmediate(r));
activeClose();
const dismissResult = await p2;

// Case 3: Retry when proposalShown is false allows edit without opening askProposalEdit
retryCalls = 0; askCalls = 0; showProposal = false;
const p3 = registeredGuard('shift.update', { workspace_id: 'draft-1' }, '');
await new Promise(r => setImmediate(r));
await activeActions.find(b => b.label === 'Retry check').onClick();
const hiddenProposalResult = await p3;

console.log(JSON.stringify({ allowAfterRetry, dismissResult, hiddenProposalResult, askCallsWhenHidden: askCalls }));""")
    assert got == {
        'allowAfterRetry': True,
        'dismissResult': False,
        'hiddenProposalResult': True,
        'askCallsWhenHidden': 0,
    }, got


def test_a_lower_counter_is_taken_from_a_newer_message_and_never_from_an_older_one(client_modules):
    """#5124: somebody deletes a draft and the counter goes down. The page takes the lower number from the live stream, so
    that a later change is seen even when its own message was lost and it leads back to the number held before. A
    message from before the person's own save arrives late: its lower number is old and is not taken."""
    got = reconnect_pulse(client_modules, r"""
dropping=false;
const message=(activity,second,changes=null)=>onPulse({activity,as_of:`2026-10-05T08:00:${second}+00:00`,input_revision:1,availability_revision:1,roles:['coordinator'],changes});
const seen=async()=>{await settle();return [seenActivity,refreshes.length];};
await message(15,'01');const start=await seen();
await message(9,'02');const deleted=await seen();      // a draft of revision 5 is gone
await message(15,'03');const back=await seen();        // changes whose messages were lost
await message(15,'04');const quiet=await seen();       // nothing since: nothing is read
seenActivity=20;seenAt='';                             // the person's own save: its reply names 20
await message(15,'05');const late=(await seen())[0];   // worked out before that save
await message(20,'06');await message(15,'05');const older=(await seen())[0];
console.log(JSON.stringify({start,deleted,back,quiet,late,older}));""")
    read = got['start'][1]
    assert got['start'][0] == 15 and got['deleted'] == [9, read + 1], got
    assert got['back'] == got['quiet'] == [15, read + 2], got
    assert got['late'] == got['older'] == 20, got


def test_worker_completion_pulse_does_not_advance_seen_activity_before_check_settles(client_modules):
    """Issue 3092: when onPulse skips a worker completion pulse because autoChecking is still waiting on that job, it
    must not prematurely advance seenActivity before settle() succeeds; otherwise a dropped status read or redraw leaves
    reconnect/periodic pulses seeing moved=false and never refreshing the stuck footer."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    merge = cut(source, r'\n(function mergePulse\(older, newer\) \{.*?\n\})\n')
    defer = cut(source, r'\n(const deferPulse = \(pulse\) => \{.*?\};)\n')
    busy = cut(source, r'\n(const readerBusy = \(\) => .*?;)\n')
    on_pulse = live_state(source) + cut(source, r'\n(async function onPulse\(given\) \{.*?\n\})\n')
    got = node(f"const {{withoutOwnCheck,hasListChange}}=await import({json.dumps((client_modules / 'edit_delta.js').as_uri())});" + r"""
let me={identity_id:'i',roles:['coordinator'],organisation:{input_revision:1,availability_revision:1}};
let polling=false,drops=0,reconnectQueued=false,connectionInterrupted=false,redrawOwed=false,pulseOwed=false,refreshFailed=false,drawFailure=null,
  deferredPulse=null,seenActivity=5,catalogues={},catalogueDirty=0,catalogueClean=0,inboxPulseKey='',inboxPending=null,burst=null,burstTimer=0,lastPoll=Date.now(),plannerMemo=null;
const LIST_SCOPES=['catalogue','people','rules','access'],missingCatalogueIds=new Set();
const view='schedule',routeParts=[],opsBusy=false,connected=true,refreshSkipped=false,workspaceId='w1',
  autoCheckKey='w1:4:pending',renderSerial=0,stream={},streamResume=0,streamSeen=Date.now(),
  checkSettled=new Map(),BADGE_SOURCES={},paths={schedule:{live:['workspace']},home:{live:[]}};
let autoChecking=true,checkJob={id:'job-1',key:'w1:4:pending',status:'running',since:0,w:{id:'w1'}};
const savingNow=()=>false,editingNow=()=>false,checkViewDraft=()=>'w1',ownChange=()=>false;
const document={visibilityState:'visible',querySelector:()=>null,querySelectorAll:()=>[]};
const refreshes=[],refresh=async()=>{refreshes.push(seenActivity);};
const nothing=()=>{},sessionKey=()=>1,sessionChanged=()=>false,background=async()=>{throw new Error('no read expected');};
const noticeNewVersion=nothing,inboxPulse=nothing,heldAlready=()=>false,remoteEdit=nothing,applyRemoteEdit=nothing,forgetSchedule=nothing,
  forgetReads=nothing,loadNavBadges=nothing,boot=nothing,showConnection=nothing,flushPulse=nothing,redraw=nothing,
  renderPage=nothing,applyDriftInputs=nothing,notifyChangedWhileEditing=nothing;
function liveNeeds(c){return paths[view].live.includes(c.scope);}
""" + merge + defer + busy + on_pulse + r"""
// 1. Worker completion pulse arrives while autoChecking is still awaiting job-1 (not settled yet).
await onPulse({activity:6,input_revision:1,availability_revision:1,roles:['coordinator'],
  changes:[{scope:'workspace',id:'w1',job_id:'job-1'}]});
const afterInFlight={seenActivity,refreshes:refreshes.length,recorded:checkJob.activity??null};
// 2. Suppose job-1's status read dropped and did not settle; reconnect pulse arrives with activity 6, changes null.
autoChecking=false;checkJob=null;
await onPulse({activity:6,input_revision:1,availability_revision:1,roles:['coordinator'],changes:null});
const afterReconnect={seenActivity,refreshes:refreshes.length};
// 3. Once a job IS in checkSettled, its completion pulse skips and advances seenActivity so no second refresh runs.
checkSettled.set('job-2',Date.now());
await onPulse({activity:7,input_revision:1,availability_revision:1,roles:['coordinator'],
  changes:[{scope:'workspace',id:'w1',job_id:'job-2'}]});
const afterSettled={seenActivity,refreshes:refreshes.length};
console.log(JSON.stringify({afterInFlight,afterReconnect,afterSettled}));""")
    assert got['afterInFlight'] == {'seenActivity': 5, 'refreshes': 0, 'recorded': 6}, got
    assert got['afterReconnect'] == {'seenActivity': 6, 'refreshes': 1}, got
    assert got['afterSettled'] == {'seenActivity': 7, 'refreshes': 1}, got


def reconnect_pulse(client_modules, body):
    """onPulse, readerBusy, deferPulse/mergePulse and staleAfterOutage as compiled, on a Schedule page whose check
    settle failed: `refresh` stands for refreshOnce + drawPage (it pays the owed redraw, then either fails on a dropped
    read, as drawPage's 'stale' outcome does, or draws and takes the check footer away). `server` is the next
    /api/pulse; reconnectQueued=true represents the `online` event."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    merge = cut(source, r'\n(function mergePulse\(older, newer\) \{.*?\n\})\n')
    defer = cut(source, r'\n(const deferPulse = \(pulse\) => \{.*?\};)\n')
    busy = cut(source, r'\n(const readerBusy = \(\) => .*?;)\n')
    left = cut(source, r'\n(const staleAfterOutage = \(\) => .*?;)\n')
    on_pulse = live_state(source) + cut(source, r'\n(async function onPulse\(given\) \{.*?\n\})\n')
    return node(f"const {{withoutOwnCheck,hasListChange}}=await import({json.dumps((client_modules / 'edit_delta.js').as_uri())});"
                f"const {{transientRead,ApiError}}=await import({json.dumps((client_modules / 'api.js').as_uri())});" + r"""
let me={identity_id:'i',roles:['coordinator'],organisation:{input_revision:1,availability_revision:1}};
let now=1_000_000;const Date={now:()=>now};
let polling=false,drops=0,reconnectQueued=false,connectionInterrupted=false,redrawOwed=true,pulseOwed=false,
  refreshFailed=true,drawFailure={what:'the rota',cause:new ApiError('READ_UNAVAILABLE','Connection lost.',0)},
  deferredPulse=null,seenActivity=5,catalogues={},catalogueDirty=0,catalogueClean=0,inboxPulseKey='',inboxPending=null,
  burst=null,burstTimer=0,lastPoll=Date.now(),plannerMemo=null,autoChecking=false;
const LIST_SCOPES=['catalogue','people','rules','access'],missingCatalogueIds=new Set();
let connected=true,stream=null,streamLost=false;
const view='schedule',routeParts=[],opsBusy=false,refreshSkipped=false,workspaceId='w1',
  checkJob=null,autoCheckKey='',renderSerial=0,streamResume=0,streamSeen=Date.now(),
  checkSettled=new Map(),BADGE_SOURCES={},paths={schedule:{live:['workspace']},home:{live:[]}};
const editingNow=()=>false,checkViewDraft=()=>'w1';
let ownChange=()=>false,savingNow=()=>false;
// The settle's failed redraw left "Checking the rota" in the footer (the check itself has finished).
let footerLeft=true,dropping=true,server={activity:6,input_revision:1,availability_revision:1,roles:['coordinator'],changes:null};
const document={visibilityState:'visible',querySelector:s=>s==='.app-footer [data-check-line]'&&footerLeft?{}:null,querySelectorAll:()=>[]};
const asked=[],refreshes=[];let refresh=async(_,scopes)=>{asked.push(scopes?[...scopes]:null);refreshes.push(seenActivity);redrawOwed=false;
  if(dropping){refreshFailed=true;drawFailure={what:'the rota',cause:new ApiError('READ_UNAVAILABLE','Connection lost.',0)};}
  else{refreshFailed=false;footerLeft=false;againAnew();}},booting=false;globalThis.resuming=()=>false;
let session=1,background=async()=>({...server}),freshBackground=path=>background(path);
const nothing=()=>{},sessionKey=()=>session,sessionChanged=()=>false;
const unreadCounts=[],inboxPulse=async count=>{unreadCounts.push(count);};
const noticeNewVersion=nothing,remoteEdit=nothing,applyRemoteEdit=nothing,forgetSchedule=nothing,
  forgetReads=nothing,loadNavBadges=nothing,boot=nothing,redraw=nothing,
  renderPage=nothing,applyDriftInputs=nothing,notifyChangedWhileEditing=nothing,noteDriftInputs=nothing,sayLiveChanges=nothing;
let showConnection=nothing,flushPulse=nothing;
const settle=async()=>{for(let i=0;i<20;i++)await new Promise(r=>setImmediate(r));};
const online=async()=>{reconnectQueued=true;await onPulse();await settle();};
const state=()=>({seenActivity,redrawOwed,refreshes:refreshes.length,footerLeft});
function liveNeeds(c){return paths[view].live.includes(c.scope);}
""" + merge + defer + busy + left + on_pulse + body)


@pytest.mark.parametrize('said,reads', [('{}', [1, 1]), ('{inputs_moved:false}', [1, 1]), ('{inputs_moved:true}', [0, 0])])
@pytest.mark.parametrize('kind', ['job.create', 'notification.ack', 'department_content.seen', 'table_view.update'])
def test_inputs_moved_beside_an_own_edit_are_read_whatever_the_page_sent_before(client_modules, kind, said, reads):
    """The automatic check, a confirmed notice, a notice seen, a saved view: none of them moves the rules or the people.
    Only the reply to the very edit the pulse names explains the moved inputs, and only when it says so."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    saved = cut(source, r"\n(window\.addEventListener\('rota-saved', e => \{\s*const \{ activity: a, kind, result, key \}.*?\n\}\);)\n")
    got = reconnect_pulse(client_modules, r"""
let saved,lastJobs=null;const heldAlready=()=>false,setUnreadBaseline=nothing,window={addEventListener:(_,listener)=>{saved=listener;}};
""" + saved + r"""
redrawOwed=refreshFailed=footerLeft=dropping=false;ownChange=c=>c.command==='mine';
saved({detail:{kind:""" + json.dumps(kind) + r""",result:{},key:'before'}});
saved({detail:{kind:'workspace.undo',result:""" + said + r""",key:'mine',activity:6}});
const pulse={...server,input_revision:2,changes:[{scope:'workspace',id:'w1',command:'mine'}]};
await onPulse(pulse);const moved=refreshes.length;
me.organisation.input_revision=2;await onPulse({...pulse});
console.log(JSON.stringify([moved,refreshes.length]));
""")
    assert got == reads  # unexplained: read once, and not again once the page has read those inputs


def test_an_owed_redraw_is_paid_in_full_by_an_update_that_names_one_kind(client_modules):
    """What the failed refresh or the lost connection left unread may be of another kind than the next update."""
    got = reconnect_pulse(client_modules, r"""
const heldAlready=()=>false,forgetDraftFixes=nothing;showConnection=(ok,error)=>{if(!ok)throw error;};
refreshFailed=footerLeft=dropping=false;
const named=activity=>({...server,activity,changes:[{scope:'workspace',id:'w1'}]});
await onPulse(named(6));await onPulse(named(7));
console.log(JSON.stringify(asked));
""")
    assert got == [None, ['workspace']]  # everything once, then only what is named


@pytest.mark.parametrize('explained,first', [(True, ['rules']), (False, None)])
def test_a_kept_update_nobody_explained_is_read_in_full_with_the_next_one(client_modules, explained, first):
    """A menu holds back the update of an own edit whose reply did not say why the inputs moved. A colleague's rule
    change then joins it: it says why its own inputs moved, not why those had."""
    got = reconnect_pulse(client_modules, r"""
const heldAlready=()=>false,forgetDraftFixes=nothing;showConnection=(ok,error)=>{if(!ok)throw error;};
redrawOwed=refreshFailed=footerLeft=dropping=false;paths.schedule.live.push('rules');ownActivities.add(6);
ownChange=c=>c.command==='mine';if(""" + json.dumps(explained) + r""")inputSaves.add('mine');
let menu=true;document.querySelector=s=>s.includes('.popover')&&menu?{}:null;
await onPulse({...server,input_revision:2,changes:[{scope:'workspace',id:'w1',command:'mine'}]});
if(asked.length)throw Error('Drawn under the open menu');
menu=false;await onPulse({...server,activity:7,input_revision:3,changes:[{scope:'rules',id:'r1'}]});
console.log(JSON.stringify(asked));
""")
    assert got == [first]


def test_an_own_update_applied_after_its_save_leaves_nothing_untold(client_modules):
    """Held while the save was on its way, it turns out to be that save's own: nobody is owed a word about it later."""
    got = reconnect_pulse(client_modules, r"""
const heldAlready=()=>false,forgetDraftFixes=nothing;showConnection=(ok,error)=>{if(!ok)throw error;};
redrawOwed=refreshFailed=footerLeft=dropping=false;ownChange=c=>c.command==='mine';savingNow=()=>true;
await onPulse({...server,changes:[{scope:'workspace',id:'w1',command:'mine'}]});
const during=[!!deferredPulse,heldUntold];
savingNow=()=>false;ownActivities.add(6);await onPulse(deferredPulse);  // the reply named the value it led to
console.log(JSON.stringify([during,[!!deferredPulse,heldUntold],asked]));
""")
    assert got == [[True, True], [False, False], []]


def connection_footer(client_modules, body):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    show = cut(source, r'\n(function showConnection\(ok, error\) \{.*?\n\})\n')
    paint = cut(source, r'\n(function paintConnection\(\) \{.*?\n\})\n')
    save = cut(source, r'\n(function paintSave\(\) \{.*?\n\})\n')
    health = cut(source, r"\n(window.addEventListener\('server-health', e => \{\n    const now = .*?\n\}\);)\n")
    offline = cut(source, r"\n(window.addEventListener\('offline', .*?\}\);)\n")
    flush = cut(source, r'\n(function flushPulse\(\) \{.*?void onPulse\(pulse\); \})')
    return reconnect_pulse(client_modules, DOM_GLOBALS + f"""
const {{el}}=await import({json.dumps((client_modules / 'dom.js').as_uri())});
showConnection={show};
flushPulse={flush};
""" + r"""
const events={},navigator={onLine:true},connection=new N('span'),save=new N('span');
const heldAlready=()=>false;
window.addEventListener=(name,fn)=>events[name]=fn;
let liveTick;
window.setInterval=(fn,ms)=>{liveTick=()=>{now+=ms;fn();};};
const resuming=()=>false,listen=()=>{stream={close(){}};};
document.querySelector=s=>s==='#connection'?connection:s==='#save-state'?save:null;
let serverDown=false,wasDown=false,probing=false,pageFailed=false,health='ok',stale=false;
const serverHealth=()=>health,showStale=(on,error)=>{if(error&&!(error instanceof ApiError))throw error;stale=on;};
const confirmingNow=()=>false,ownSavingNow=()=>false,savingWords=()=>'',icon=()=>new N('svg');
const saveError='Review the form values.',saveUnconfirmed=false;
const status=()=>[connection.getAttribute('aria-label'),connection.dataset.tip,connection.className,
  connection.children.at(-1).className,connection.textContent,save.textContent,connected,stale,refreshes.length];
""" + paint + save + health + offline + pulse_timer(source) + r"""
paintSave();
refreshFailed=false;redrawOwed=false;footerLeft=false;dropping=false;
""" + body)


def test_queued_pulses_and_late_health_do_not_reconnect_an_offline_footer(client_modules):
    got = connection_footer(client_modules, r"""
// A view save signals settings. Both replays have data already and need no new read on this page.
burst={...server,changes:[{scope:'settings'}]};
deferPulse({...burst});
navigator.onLine=false;events.offline();
const dropped=status();
flushPulse();await settle();const flushed=status();
if(!deferredPulse)throw Error('The held change was lost');
await onPulse(deferredPulse);const replayed=status();
// A confirmed outage followed by a late successful answer while the device is still offline.
wasDown=true;refreshFailed=true;health='down';paintConnection();const down=status();
health='ok';events['server-health']({detail:health});const late=status();
// The network flag can change before the online event starts its fresh probe.
navigator.onLine=true;await onPulse({...server,changes:[{scope:'settings'}]});
const buffered=connected;
await online();const recovered=status();
wasDown=true;refreshFailed=true;showConnection(false);
events['server-health']({detail:'ok'});const serverBack=status();
console.log(JSON.stringify({dropped,flushed,replayed,down,late,buffered,recovered,serverBack}));
""")
    offline_status = ['Offline · retrying', 'Offline · retrying', 'connection status-icon offline',
                      'status-word', 'Offline', 'Not saved', False, True, 0]
    for phase in ('dropped', 'flushed', 'replayed', 'down', 'late'):
        assert got[phase] == offline_status, (phase, got)
    assert got['buffered'] is False
    assert got['recovered'] == ['Connected', 'Connected', 'connection status-icon', 'sr-only',
                                'Connected', 'Not saved', True, False, 1]
    assert got['serverBack'][:7] == got['recovered'][:7]
    assert got['serverBack'][-1] == 2


@pytest.mark.parametrize('billing,path', [(True, '/api/me'), (False, '/api/pulse')])
def test_a_read_without_an_answer_asks_an_address_the_account_may_read(client_modules, billing, path):
    """One page read got no answer: the app asks the server itself, and an answer there means no outage. An account for
    plans and billing alone may not read the pulse: a refusal there would sign it out, so it asks for its account."""
    got = connection_footer(client_modules, f"billingOnly=()=>{json.dumps(billing)};" + r"""
const probes=[];background=async asked=>{probes.push(asked);health='ok';return {roles:me.roles};};
connected=true;health='down';events['server-health']({detail:'down'});await settle();
const answered=[...probes,wasDown,refreshFailed];
background=async asked=>{probes.push(asked);throw new ApiError('READ_UNAVAILABLE','No answer',0);};
health='down';events['server-health']({detail:'down'});await settle();
console.log(JSON.stringify({answered,probes,wasDown,refreshFailed,said:status()[4]}));
""")
    assert got == {'answered': [path, False, False], 'probes': [path, path], 'wasDown': True, 'refreshFailed': True,
                   'said': 'Reconnecting…'}


def test_an_account_without_live_updates_is_read_once_a_minute_and_after_an_outage(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    check = cut(source, r'\n(let accountCheckedAt = [^\n]*;)\n') + cut(source, r'\n(async function checkAccount\(\) \{.*?\n\})\n')
    got = connection_footer(client_modules, check + r"""
me={identity_id:'i',roles:['billing']};billingOnly=()=>true;
const probes=[];let roles=['billing'];freshBackground=async asked=>{probes.push(asked);return {roles};};
connected=true;connectionInterrupted=false;dropping=false;
await onPulse();const early=probes.length;                          // read as the page started
now+=60_000;await onPulse();const minute=[...probes],quiet=refreshes.length;
await onPulse();const soon=probes.length;
navigator.onLine=false;events.offline();const offline=status()[4];
navigator.onLine=true;await online();const back=[status()[4],probes.length];
roles=['staff'];now+=60_000;await onPulse();await settle();
console.log(JSON.stringify({early,minute,quiet,soon,offline,back,changed:refreshes.length}));
""")
    assert got == {'early': 0, 'minute': ['/api/me'], 'quiet': 0, 'soon': 1, 'offline': 'Offline', 'back': ['Connected', 2],
                   'changed': 1}


@pytest.mark.parametrize('queue', ['burst', 'deferred'])
@pytest.mark.parametrize('failure', ['server error', 'no response'])
def test_failed_reconnect_keeps_the_footer_stale_until_a_fresh_probe_succeeds(client_modules, queue, failure):
    got = connection_footer(client_modules, f"""
const deferred={json.dumps(queue == 'deferred')},unreachable={json.dumps(failure == 'no response')};
""" + r"""
const settings={...server,changes:[{scope:'settings'}]};
navigator.onLine=false;events.offline();
navigator.onLine=true;
const probes=[];
background=async path=>{
  probes.push(path);
  if(probes.length===1){
    if(deferred)deferPulse(settings);else await onPulse(settings);
    if(unreachable)health='down';
    throw new ApiError(unreachable?'READ_UNAVAILABLE':'SERVER_ERROR','Probe failed',unreachable?0:500);
  }
  health='ok';return {...server};
};
await online(); // finally drains the burst
if(deferred)await onPulse(deferredPulse); // isolate replay from the timer's recovery probe
const failed=status(),applied=seenActivity;
wasDown=true;health='ok';events['server-health']({detail:'ok'});
const late=status();
await onPulse();await settle(); // the next successful periodic probe pays the reconnect redraw
console.log(JSON.stringify({failed,late,applied,probes,recovered:status()}));
""")
    server_error = failure == 'server error'
    label = 'Server error · retrying' if server_error else 'Reconnecting… · the server is not answering'
    expected = [label, label, 'connection status-icon offline' + ('' if server_error else ' busy'),
                'status-word', 'Server error' if server_error else 'Reconnecting…', 'Not saved', False, True, 0]
    assert got['failed'] == expected, got
    assert got['late'] == expected, got
    assert got['applied'] == 6
    assert got['probes'] == ['/api/pulse', '/api/pulse']
    assert got['recovered'] == ['Connected', 'Connected', 'connection status-icon', 'sr-only',
                                'Connected', 'Not saved', True, False, 1]


@pytest.mark.parametrize('gate', ['deferred', 'recent-stream'])
def test_timer_recovers_after_failed_online_probe_despite_queued_or_recent_updates(client_modules, gate):
    got = connection_footer(client_modules, f"const deferred={json.dumps(gate == 'deferred')};" + r"""
const probes=[];
background=async path=>{probes.push('shared '+path);return {...server};};
freshBackground=async path=>{
  probes.push(path);
  if(probes.length===1)throw new ApiError('SERVER_ERROR','Probe failed',500);
  return {...server};
};
navigator.onLine=false;events.offline();navigator.onLine=true;
await online();
const failed=status();
if(deferred){
  lastPoll=0; // isolate the replay gate from the minute's throttle
  deferPulse({...server,changes:[{scope:'settings'}],unread:1});
}
liveTick();await settle();
const recovered=status(),firstTick=probes.length;
liveTick();await settle(); // the healthy stream throttles the next check again
console.log(JSON.stringify({failed,firstTick,probes,unreadCounts,reopened:!!stream,recovered,after:status()}));
""")
    assert got['failed'][4:] == ['Server error', 'Not saved', False, True, 0]
    assert got['firstTick'] == 2, got
    assert got['probes'] == ['/api/pulse', '/api/pulse'], got
    assert got['unreadCounts'] == ([1] if gate == 'deferred' else [])
    assert got['reopened']
    assert got['recovered'] == got['after'] == ['Connected', 'Connected', 'connection status-icon', 'sr-only',
                                                'Connected', 'Not saved', True, False, 1]


def test_timer_reopens_stream_and_queues_recovery_during_a_refresh_without_online_event(client_modules):
    got = connection_footer(client_modules, r"""
const probes=[];
freshBackground=async path=>{probes.push(path);return {...server};};
const initial=onPulse({...server}); // the refresh has started and hasn't returned yet
events.offline(); // synthetic drop while the network is available, no online event
liveTick();
if(stream)void onPulse({...server,unread:1}); // opening stream pulse waits behind the same refresh
const held=[polling,!!stream,!!burst,connected,probes.length];
await initial;await settle();
console.log(JSON.stringify({held,probes,unreadCounts,recovered:status()}));
""")
    assert got['held'] == [True, True, True, False, 0]
    assert got['probes'] == ['/api/pulse'], got
    assert got['unreadCounts'] == [1]
    assert got['recovered'][4:] == ['Connected', 'Not saved', True, False, 2]


def test_reconnect_reply_cannot_recover_a_new_drop_or_another_session(client_modules):
    got = connection_footer(client_modules, r"""
const account=me;me=null;events.offline();const signedOut=connectionInterrupted;
me=account;navigator.onLine=false;events.offline();navigator.onLine=true;
let release;
const reads=[];
freshBackground=path=>new Promise(resolve=>{reads.push(path);release=()=>resolve({...server});});
background=path=>freshBackground('shared '+path);
const first=online();events.offline();release();await first;
const dropped=[connectionInterrupted,connected,stale,refreshes.length];
const second=online();session++;me={...account,identity_id:'another'};release();await second;
const switched=[connectionInterrupted,connected,stale,refreshes.length];
const last=online();release();await last;
console.log(JSON.stringify({signedOut,dropped,switched,reads,recovered:status()}));
""")
    assert not got['signedOut']
    assert got['dropped'] == got['switched'] == [True, False, True, 0]
    assert got['reads'] == ['/api/pulse'] * 3
    assert got['recovered'] == ['Connected', 'Connected', 'connection status-icon', 'sr-only',
                                'Connected', 'Not saved', True, False, 1]


def test_a_refresh_a_dropped_read_failed_leaves_its_pulse_owed_until_the_connection_returns(client_modules):
    """Issue 3287: the live stream reopened after the check's wait and its opening pulse (changes null, a newer
    activity) refreshed the page while /api/workspaces still dropped. The failed refresh had counted that activity as
    seen and paid the owed redraw, so when the browser came back online nothing looked moved or owed and the footer
    stayed on "Checking the rota" with Submit disabled. The failed refresh pays nothing. A pulse meanwhile reads nothing
    either (#4473): the page is read again when its pause runs out, and at once when the connection returns."""
    got = reconnect_pulse(client_modules, r"""
await onPulse({activity:6,input_revision:1,availability_revision:1,roles:['coordinator'],changes:null});await settle();
const opened=state();
await onPulse();await onPulse({activity:7,input_revision:1,availability_revision:1,roles:['coordinator'],changes:null});await settle();
const paused=[state(),again.paused(),againAll];            // still dropping, and somebody changed something: owed, not read yet
AGAIN_RUNS();await settle();await settle();const ranOut=[state(),again.paused()];  // one more read, and it is still owed
dropping=false;await online();const back=state();         // the connection returns
await onPulse();await settle();const after=state();       // the periodic check after it reads nothing
console.log(JSON.stringify({opened,paused,ranOut,back,after}));""")
    assert got['opened'] == {'seenActivity': 5, 'redrawOwed': False, 'refreshes': 1, 'footerLeft': True}, got
    assert got['paused'] == [got['opened'], True, True], got
    assert got['ranOut'] == [{**got['opened'], 'refreshes': 2}, True], got
    assert got['back'] == {'seenActivity': 6, 'redrawOwed': False, 'refreshes': 3, 'footerLeft': False}, got
    assert got['after'] == got['back'], got


@pytest.mark.parametrize('ends', ['read', 'the reader is busy', 'a fault', 'refused', 'no answer in time'])
def test_a_change_during_a_healthy_read_is_heard_as_soon_as_it_ends(client_modules, ends):
    """The pause for a page that failed (#4473) is not there for one that did not: a colleague's change that arrives while
    a pulse's read is on its way is kept, and read at once when that read ends, however it ends."""
    got = reconnect_pulse(client_modules, f"const ends={ends!r};" + r"""
globalThis.heldAlready=()=>false;globalThis.forgetDraftFixes=()=>{};let finish,caught=null;const gates=[];showConnection=(ok,e)=>{caught||=e;};
refreshFailed=false;redrawOwed=false;footerLeft=false;dropping=false;drawFailure=null;
const asks=[];const slow=(_,scopes)=>{asks.push(scopes?[...scopes]:null);if(asks.length>1)return Promise.resolve();
  return new Promise(done=>{finish=()=>{const fault=(code,status)=>{refreshFailed=true;drawFailure={what:'the rota',cause:new ApiError(code,'Synthetic failure.',status)};};
    if(ends==='the reader is busy')redrawOwed=true;else if(ends==='a fault')fault('INTERNAL_ERROR',500);else if(ends==='refused')fault('FORBIDDEN',403);
    else if(ends==='no answer in time')fault('READ_TIMEOUT',0);done();};});};
refresh=slow;flushPulse=()=>{if(polling||!burst)return;const pulse=burst;burst=null;void onPulse(pulse);};
const changed=(activity,id)=>({activity,input_revision:1,availability_revision:1,roles:['coordinator'],changes:[{scope:'workspace',id}]});
void onPulse(changed(6,'w1'));await settle();gates.push(again.paused());if(!finish)throw caught;
await onPulse(changed(7,'w2'));await settle();const during=[asks.length,again.paused()];
finish();await settle();await settle();console.log(JSON.stringify([gates,during,asks.length,seenActivity]));""")
    # Only a page that now has failed waits for its pause; the change is then read by that try, in full (againAll).
    waits = ends == 'no answer in time'
    assert got[:2] == [[False], [1, False]] and got[2] == (1 if waits else 2), got


def test_coming_online_redraws_a_failed_refresh_or_a_check_footer_left_behind_and_nothing_else(client_modules):
    """Issue 3287: the `online` event with no `offline` before it (connectionInterrupted false) was not a reconnect,
    so a page whose activity was already seen kept its failed refresh and its "Checking the rota" footer. Coming online
    now redraws the page when the last refresh failed or a check footer is left with no check running; the periodic
    check still does not (no redraw every 10 s), and coming online with nothing stale reads nothing."""
    got = reconnect_pulse(client_modules, r"""
seenActivity=6;redrawOwed=false;dropping=false;           // the activity was already counted; nothing owed
await onPulse();await settle();const periodic=state();
await online();const online1=state();
await onPulse();await settle();const after=state();
await online();const online2=state();                     // nothing stale any more: no read
// A failed refresh alone (no check footer) is redrawn too; a check that is still running is not "left behind".
refreshFailed=true;await online();const failedOnly=state();
footerLeft=true;autoChecking=true;await online();const checking=state();
console.log(JSON.stringify({periodic,online1,after,online2,failedOnly,checking}));""")
    assert got['periodic'] == {'seenActivity': 6, 'redrawOwed': False, 'refreshes': 0, 'footerLeft': True}, got
    assert got['online1'] == {'seenActivity': 6, 'redrawOwed': False, 'refreshes': 1, 'footerLeft': False}, got
    assert got['after'] == got['online1'] and got['online2'] == got['online1'], got
    assert got['failedOnly']['refreshes'] == 2, got
    assert got['checking']['refreshes'] == 2, got


NOTHING_NEW, COLLEAGUE = '{}', '{activity:7}'


@pytest.mark.parametrize('during,said,reads', [
    ('', NOTHING_NEW, 1),  # the read on its way has shown the page
    ('dropping=true;', NOTHING_NEW, 2),  # it failed as well
    # The server had answered that read before a colleague's change, and the message comes after it.
    ('', COLLEAGUE, 2), ('', '{input_revision:2}', 2), ('', '{availability_revision:2}', 2),
    ('', "{activity:7,changes:[{scope:'workspace',id:'w1'}]}", 2),
    # The read on its way was for a page the person has left since: it draws nothing.
    ('left=true;refreshFailed=false;', NOTHING_NEW, 1),  # the page opened meanwhile was read by itself
    ('left=true;refreshFailed=false;', COLLEAGUE, 2),
    ('left=true;', NOTHING_NEW, 2),  # nor could that one be read
], ids=['same', 'failed again', 'activity', 'inputs', 'availability', 'named', 'left', 'left, changed', 'left, unread'])
def test_a_stream_that_is_back_during_a_refresh_owes_another_only_for_what_that_did_not_show(client_modules, during, said, reads):
    """The connection returns after a failed refresh: the page is read again, and the reopened stream says its first message
    while that read is still on its way. What has been shown by then is not read and drawn a second time; a change the read
    cannot have seen always is."""
    got = reconnect_pulse(client_modules, r"""
const heldAlready=()=>false,forgetDraftFixes=nothing,paid=refresh;let answer,left=false,calls=0;
refresh=async(...a)=>{redrawOwed=false;if(++calls===1){await new Promise(done=>{answer=done;});if(left)return;}await paid(...a);};
flushPulse=()=>{if(polling||!burst)return;const pulse=burst;burst=null;void onPulse(pulse);};
footerLeft=dropping=false;const first=onPulse();await settle();  // its read is on its way
""" + during + r"""streamBack=true;void onPulse({...server,...""" + said + r"""});await settle();const before=calls;
answer();await first;await settle();
console.log(JSON.stringify([before,calls,streamBack]));""")
    assert got == [1, reads, False]


def test_fresh_background_starts_a_new_read_while_an_earlier_read_is_in_flight(client_modules):
    """Issue 2427: freshBackground(path) must not join an earlier in-flight read for the same path, while
    ordinary background(path) continues to share identical in-flight reads."""
    got = node(
        f"const api=await import({json.dumps((client_modules / 'api.js').as_uri())});"
        "globalThis.document={cookie:''};globalThis.window=globalThis;"
        "Object.defineProperty(globalThis,'navigator',{value:{},configurable:true});"
        r"""
const replies = [];
globalThis.fetch = path => new Promise(resolve => {
  replies.push({path, resolve});
});
const a = api.background('/api/notifications');
const shared = api.background('/api/notifications');
const afterShared = replies.length;
const fresh = api.freshBackground('/api/notifications');
const afterFresh = replies.length;
replies[0].resolve(new Response(JSON.stringify({notifications: [{id: 'n1'}], unread_total: 1}), {status: 200}));
replies[1].resolve(new Response(JSON.stringify({notifications: [{id: 'n2'}, {id: 'n1'}], unread_total: 2}), {status: 200}));
const [r1, rShared, r2] = await Promise.all([a, shared, fresh]);
console.log(JSON.stringify({
  sameShared: a === shared,
  differentFresh: a !== fresh,
  afterShared,
  afterFresh,
  r1: r1.notifications.map(n => n.id),
  rShared: rShared.notifications.map(n => n.id),
  r2: r2.notifications.map(n => n.id),
}));""")
    assert got == {
        'sameShared': True,
        'differentFresh': True,
        'afterShared': 1,
        'afterFresh': 2,
        'r1': ['n1'],
        'rShared': ['n1'],
        'r2': ['n2', 'n1'],
    }, got


def test_coalesced_fresh_background_shares_only_its_pending_read(client_modules):
    got = node(
        f"const api=await import({json.dumps((client_modules / 'api.js').as_uri())});"
        "globalThis.document={cookie:''};globalThis.window=globalThis;"
        "Object.defineProperty(globalThis,'navigator',{value:{},configurable:true});"
        r"""
const replies = [];
globalThis.fetch = path => new Promise(resolve => replies.push({path, resolve}));
const a = api.freshBackground('/api/notifications', {coalesce: true});
const b = api.freshBackground('/api/notifications', {coalesce: true});
const separate = api.freshBackground('/api/people', {coalesce: true});
const pending = replies.length;
replies[0].resolve(new Response(JSON.stringify({notifications: [{id: 'newest'}], unread_total: 1}), {status: 200}));
replies[1].resolve(new Response(JSON.stringify({people: [{id: 'person'}]}), {status: 200}));
const [first, shared, other] = await Promise.all([a, b, separate]);
console.log(JSON.stringify({pending, same: a === b, first: first.notifications[0].id,
  shared: shared.notifications[0].id, other: other.people[0].id}));""")
    assert got == {
        'pending': 2,
        'same': True,
        'first': 'newest',
        'shared': 'newest',
        'other': 'person',
    }, got


def test_inbox_pulse_starts_fresh_reads_and_boot_records_the_unread_baseline(client_modules):
    """Issue 2427: boot records the initial unread count from /api/pulse, and inboxPulse uses freshBackground
    so back-to-back rises never lose a toast or duplicate one."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    boot_src = cut(source, r'\n(async function boot\(card, shown\) \{.*?\n\})\n')
    assert 'setUnreadBaseline(p.unread)' in boot_src and 'showUnread(p.unread)' in boot_src
    assert "'notification.ack', 'notification.acknowledge', 'notification.ack_all', 'notification.unack'" in source
    assert "'notification.read'" not in source
    inbox_pulse = cut(source, r'\n(async function inboxPulse\(unread, pushEnabled\) \{.*?\n\})\n')
    got = node(
        "globalThis.document={cookie:'',hidden:false};"
        "globalThis.matchMedia=()=>({matches:false,addEventListener(){}});"
        f"const n=await import({json.dumps((client_modules / 'notifications.js').as_uri())});"
        f"const {{DUTY_REMINDER_EVENT_ID}}=await import({json.dumps((client_modules / 'generated.js').as_uri())});"
        r"""
const {freshInboxAlerts, setInboxBaseline, beginInboxRise, takeInboxArrivals, failInboxRise} = n;
let inboxAlerts = freshInboxAlerts(), seenUnread = null, tabPushEnabled = false;
const sessionKey = () => 0;
const view = 'home', shownCounts = [], toasts = [], calls = [];
const showUnread = count => shownCounts.push(count);
const tabAlertsOn = () => false, runShown = () => false, navigate = () => {};
const notify = title => toasts.push(title);
const freshBackground = path => new Promise(resolve => calls.push({path, resolve}));
""" + inbox_pulse + r"""
// Start-up baseline recorded at 0, then two rises arrive before the first /api/notifications read resolves.
setInboxBaseline(inboxAlerts, 0);
seenUnread = inboxAlerts.seen;
const p1 = inboxPulse(1, true);
const p2 = inboxPulse(2, true);
const sentWhilePending = calls.map(({path}) => path);
calls[0].resolve({notifications: [{id: '1', title: 'First'}], unread_total: 1});
calls[1].resolve({notifications: [{id: '2', title: 'Second'}, {id: '1', title: 'First'}], unread_total: 2});
await Promise.all([p1, p2]);
console.log(JSON.stringify({sentWhilePending, toasts, shownCounts, seenUnread}));""")
    assert got == {
        'sentWhilePending': ['/api/notifications', '/api/notifications'],
        'toasts': ['First', 'Second'],
        'shownCounts': [1, 2],
        'seenUnread': 2,
    }, got


def test_ten_delayed_inbox_pulses_coalesce_and_apply_the_newest_reply(client_modules):
    """Ten rises during one delayed notifications read send one request and apply only the newest sequence."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    inbox_pulse = cut(source, r'\n(async function inboxPulse\(unread, pushEnabled\) \{.*?\n\})\n')
    got = node(
        "globalThis.document={cookie:'',hidden:false};"
        "globalThis.matchMedia=()=>({matches:false,addEventListener(){}});"
        f"const n=await import({json.dumps((client_modules/'notifications.js').as_uri())});"
        f"const {{DUTY_REMINDER_EVENT_ID}}=await import({json.dumps((client_modules/'generated.js').as_uri())});"
        r"""
const {freshInboxAlerts, setInboxBaseline, beginInboxRise, takeInboxArrivals, failInboxRise} = n;
let inboxAlerts = freshInboxAlerts(), seenUnread = null, tabPushEnabled = false;
const sessionKey = () => 0;
const view = 'home', shownCounts = [], toasts = [], calls = [];
const showUnread = count => shownCounts.push(count);
const tabAlertsOn = () => false, runShown = () => false, navigate = () => {};
const notify = title => toasts.push(title);
let pending = null;
const freshBackground = (path, options = {}) => {
  if (options.coalesce && pending) return pending;
  let resolve;
  const request = new Promise(done => { resolve = done; });
  calls.push({path, resolve});
  if (options.coalesce) pending = request.finally(() => { pending = null; });
  return options.coalesce ? pending : request;
};
""" + inbox_pulse + r"""
setInboxBaseline(inboxAlerts, 0);
seenUnread = inboxAlerts.seen;
const pulses = Array.from({length: 10}, (_, index) => inboxPulse(index + 1, true));
const newest = {notifications: Array.from({length: 10}, (_, index) => ({id: String(10 - index), title: 'Notice ' + (10 - index)})), unread_total: 10};
const bytes = new TextEncoder().encode(JSON.stringify(newest)).length;
const beforeRequests = 10, beforeBytes = beforeRequests * bytes;
const inFlight = calls.length;
calls[0].resolve(newest);
await Promise.all(pulses);
const afterRequests = calls.length, afterBytes = afterRequests * bytes;
console.log(JSON.stringify({inFlight, afterRequests, beforeRequests, beforeBytes, afterBytes,
  shownCounts, toasts, seenUnread}));""")
    assert got == {
        'inFlight': 1,
        'afterRequests': 1,
        'beforeRequests': 10,
        'beforeBytes': 3390,
        'afterBytes': 339,
        'shownCounts': list(range(1, 11)),
        'toasts': [f'Notice {i}' for i in range(1, 11)],
        'seenUnread': 10,
    }, got


def test_the_start_up_pulse_read_is_the_live_check_while_the_stream_is_up(client_modules):
    """Issue 3230: the pulse the app reads as it starts is the minute's fallback check. With the stream live, the 10 s
    timer's first tick reads nothing (it used to read the pulse again and, racing a change the stream had not named yet,
    reload the account and every list); a minute after the start-up read it checks once, and once the stream has gone
    quiet it checks every 10 s again. boot's pulse handler and the tick are the compiled app's own."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    started = cut(source, r"background\('/api/pulse'\)\.then\((p => \{ if \(stale\(\)\).*?\} \}), \(\) => \{ \}\);")
    tick = pulse_timer(source)
    got = node(r"""
let now=1_000_000;const Date={now:()=>now};
let me={identity_id:'i'},seenActivity=null,seenAt='',deferredPulse=null,stream={},streamResume=0,streamSeen=0,lastPoll=0,connectionInterrupted=false;
const view='schedule',routeParts=[],opsBusy=false,document={visibilityState:'visible'};
const nothing=()=>{},stale=()=>false,resuming=()=>false,noticeNewVersion=nothing,setUnreadBaseline=nothing,showUnread=nothing,listen=nothing;
const reads=[],onPulse=()=>{reads.push(now);};
let liveTick;const window={setInterval:fn=>{liveTick=fn;}};
""" + tick + r"""
const handled=""" + started + r""";
handled({activity:7,build:'b',unread:0});  // the start-up read
const at=(s)=>{now=1_000_000+s*1000;};
at(1);streamSeen=now;                      // the stream's first pulse: live
at(10);liveTick();const first=reads.length;
at(30);streamSeen=now;liveTick();          // a ping keeps it live
at(50);streamSeen=now;liveTick();const beforeMinute=reads.length;
at(60);liveTick();const atMinute=reads.length;
at(110);liveTick();const quiet=reads.length; // nothing heard for 60 s: no longer live
at(120);liveTick();
console.log(JSON.stringify({seenActivity,first,beforeMinute,atMinute,quiet,after:reads.length}));""")
    assert got['seenActivity'] == 7, got
    assert (got['first'], got['beforeMinute']) == (0, 0), got  # no fallback read while the stream is live
    assert got['atMinute'] == 1, got                           # the minute's check, counted from the start-up read
    assert (got['quiet'], got['after']) == (2, 3), got          # stream quiet: every 10 s


def test_a_pending_check_on_the_fix_list_or_all_checks_is_joined_until_it_lands(client_modules):
    """Issue 3334: the Fix list and All checks hand the rota they show to one rule. A coordinator's own draft whose
    complete check is still pending on the server joins that check as the footer's does (autoCheck: it waits on the job,
    which the stream's job notice wakes, then draws the page again from the checked rota); a current check settles any
    held; a published, archived or read-only rota joins nothing. The rule is the compiled app's own."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    follow = cut(source, r'\n(function followCheck\(id, data\) \{.*?\n\})\n')
    got = node(r"""
const CAPABILITY={COORDINATOR:'coordinator'};let roles=['coordinator'],workspaceId='',calls=[];
const me={identity_id:'i'},permits=k=>roles.includes(k),editableDraft=w=>w.owner!=='other';
const serverChecking=v=>v?.scope==='command_changes';
const autoCheck=data=>calls.push(['join',data.workspace.id,workspaceId]);
const clearSettledCheck=(id,revision)=>calls.push(['settle',id,revision]);
const ownSavingNow=()=>false,saveCheckClock={clear:id=>calls.push(['clear_clock',id])};
""" + follow + r"""
const pending={scope:'command_changes'},rota=(o)=>({workspace:{id:'r1',status:'draft',revision:4,validation:pending,...o}});
followCheck('r1',rota({}));
followCheck('r1',rota({validation:{fingerprint:'f'},validation_current:true}));
followCheck('r1',rota({status:'published'}));
followCheck('r1',rota({archived_at:'2026-10-01'}));
followCheck('r1',rota({owner:'other'}));
roles=['auditor'];followCheck('r1',rota({}));
console.log(JSON.stringify(calls));""")
    assert got == [['join', 'r1', 'r1'], ['settle', 'r1', 4], ['clear_clock', 'r1']], got


def test_only_the_newest_draw_or_the_page_shown_sets_the_unsaved_changes_guard(client_modules):
    """setLeaveCheck: a page draw sets the leave guard only while it is the draw shown; the newest draw not yet shown
    holds its guard until drawPage shows it (drawnGuard). After a newer quiet redraw gave way (drawPage), the page still
    shown sets and clears its own guard (a rule's "← Rules" clears it); a draw overtaken before it was shown, or replaced
    on screen, never takes the guard from the page shown."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    helper = cut(source, r'\n(function setLeaveCheck\(mySerial, check\) \{.*?\})\n')
    got = node(r"""
let leaveCheck=null,pendingLeave=null,renderSerial=0,renderedSerial=0;const seen=[],now=()=>seen.push(leaveCheck);
""" + helper + r"""
renderSerial=renderedSerial=1;setLeaveCheck(1,'one');now();          // draw 1 shown, its guard set
renderSerial=2;leaveCheck=null;                                     // draw 2 starts (a live redraw)
setLeaveCheck(1,null);now();                                        // the page shown clears its guard meanwhile
setLeaveCheck(2,'two');now();                                       // the newest draw holds its own until shown
leaveCheck='one';setLeaveCheck(1,'one again');now();                // draw 2 gave way: page 1 is still the one shown
renderSerial=3;renderSerial=4;setLeaveCheck(3,'three');now();       // draw 3 overtaken by draw 4 before it was shown
renderedSerial=4;setLeaveCheck(4,'four');now();                     // draw 4 shown
setLeaveCheck(1,'stale');setLeaveCheck(3,'stale');now();            // page 1 replaced on screen; draw 3 never shown
console.log(JSON.stringify(seen));""")
    assert got == ['one', None, None, 'one again', 'one again', 'four', 'four']


def test_a_redraw_that_gives_way_leaves_the_page_shown_its_latest_guard(client_modules):
    """setLeaveCheck and drawnGuard: while a quiet redraw reads, the page shown keeps and changes its own guard; the
    redraw's guard waits until that draw is shown. A redraw that gives way drops its guard, and the page shown keeps
    the guard it set last, not the one it had when the redraw began."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    setter = cut(source, r'\n(function setLeaveCheck\(mySerial, check\) \{.*?\})\n')
    drawn = cut(source, r'\n(function drawnGuard\(serial, shown\) \{.*?\})\n')
    got = node(r"""
let leaveCheck=null,pendingLeave=null,renderSerial=0,renderedSerial=0;const seen=[],now=()=>seen.push(leaveCheck);
""" + setter + "\n" + drawn + r"""
renderSerial=1;setLeaveCheck(1,'one');now();                         // draw 1 builds: nothing shown takes its guard yet
renderedSerial=1;drawnGuard(1,true);now();                           // draw 1 shown: its guard takes over
renderSerial=2;setLeaveCheck(2,'two');now();                         // a quiet redraw builds: page 1 keeps its guard
setLeaveCheck(1,'one edited');now();                                 // page 1 changes its guard meanwhile
drawnGuard(2,false);now();                                           // draw 2 gives way: page 1's latest guard stays
renderSerial=3;setLeaveCheck(3,'three');renderedSerial=3;drawnGuard(3,true);now();  // draw 3 shown: its guard
renderSerial=5;setLeaveCheck(4,'four');now();                        // draw 4, overtaken by draw 5, sets nothing
console.log(JSON.stringify(seen));""")
    assert got == [None, 'one', 'one', 'one edited', 'one edited', 'three', 'three'], got


def test_a_badge_load_keeps_an_unread_count_a_pulse_showed_while_it_ran(client_modules):
    """Issue 3372: the start-up badge load takes the unread count it knows (1), then waits on its other reads. A
    notification arrives and the live pulse shows 2 on the bell meanwhile. The load's end keeps the newer 2, never puts
    the 1 it read before back. loadNavBadges and showUnread are the compiled app's own."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    permits_fn = cut(source, r'\n(const permits = .*?;)\n')
    badge_sources = cut(source, r'\n(const ROTA_KINDS = .*?;\s*const BADGE_SOURCES = \{.*?\};)\n')
    load_badges = 'const allowed=()=>true;\n' + cut(source, r'\n(async function loadNavBadges\(force.*?\n\})\n')
    show_unread = cut(source, r'\n(function showUnread\(unread\) \{.*?\n\})\n')
    got = node(
        f"const {{CAPABILITY,hasAccess}}=await import({json.dumps((client_modules / 'dom.js').as_uri())});\n"
        + r"""
let me={roles:['coordinator'],person_id:null},navBadges={},badgesLoaded=0,badgesRun=0,badgesLoading=false,badgesOwed=null,
  rotaTotal=0,unreadShown=0,seenUnread=1,tabPushEnabled=false,listed;
const view='people',shown=[];
const scheduleBadge=()=>undefined,setScheduleReviews=()=>{},reviewAttention=()=>null,setBadge=()=>{},
  unreadCount=n=>({text:String(n),label:`${n} unread`}),
  setupCounts=async()=>null,ctx=()=>({}),requiredSteps=()=>[],stepDone=()=>true,
  applyNavBadges=()=>{shown.push(navBadges.inbox?.text??null);};
const background=path=>path.startsWith('/api/workspaces')?new Promise(r=>{listed=r;}):Promise.resolve({counts:{to_decide:0}});
""" + permits_fn + "\n" + badge_sources + "\n" + load_badges + "\n" + show_unread + r"""
showUnread(1);                                  // the start-up pulse: 1 unread
const loading=loadNavBadges(true);              // takes that 1, then waits on the rota list
await new Promise(r=>setTimeout(r,0));
showUnread(2);                                  // the live pulse: a notification arrived
listed({total:0,workspaces:[]});await loading;  // the badge load ends
const overtaken=navBadges.inbox?.text??null;
const again=loadNavBadges(true);                // a later load with no pulse meanwhile applies the count it read
listed({total:0,workspaces:[]});await again;
console.log(JSON.stringify({overtaken,shown,later:navBadges.inbox?.text??null}));""")
    assert got['overtaken'] == '2', got
    assert got['shown'] == ['1', '2', '2', '1'], got
    assert got['later'] == '1', got


def test_focus_in_restores_replaced_control_in_dock_panel_without_stealing_outside_focus(client_modules):
    """Issue 3433: refreshing a docked Fix list moves focus back to the matching replacement control even when
    dockPanel refresh focused the panel heading, while never stealing focus that moved outside the dock panel."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    focus_in = cut(source, r'\n(function focusIn\(root\) \{.*?\n\})\n')
    got = node(r"""
globalThis.CSS = {escape: s => s};
function makeNode(label, {cause = '', connected = true, dock = null, root = null} = {}) {
  const n = {
    label, textContent: label, isConnected: connected, dataset: cause ? {cause} : {},
    focused: 0,
    getAttribute: k => k === 'aria-label' ? label : null,
    closest: sel => sel === '[data-cause]' ? (cause ? n : null) : sel === '.dock-panel' ? dock : null,
    focus() { this.focused++; document.activeElement = this; },
  };
  return n;
}
const document = {body: {id: 'body'}, activeElement: null};
globalThis.document = document;
""" + focus_in + r"""
// 1. Replacement inside a refreshed dock panel (dockPanel refresh puts focus on the panel heading inside .dock-panel).
const oldChip = makeNode('Assign Staff A', {cause: 'c1', connected: true});
const heading = makeNode('Fix list');
const dock = {contains: x => x === heading || x === newBody || x === newChip};
const oldBody = {contains: x => x === oldChip};
const newChip = makeNode('Assign Staff A', {cause: 'c1', connected: true, dock});
const newRow = {querySelectorAll: () => [newChip], querySelector: () => newChip};
const newBody = {
  closest: sel => sel === '.dock-panel' ? dock : null,
  contains: x => x === newChip,
  querySelector: sel => sel === '[data-cause="c1"]' ? newRow : null,
  querySelectorAll: () => [newChip],
};
document.activeElement = oldChip;
const restore1 = focusIn(oldBody);
oldChip.isConnected = false;
document.activeElement = heading;
restore1(newBody);
const restoredFromHeading = document.activeElement === newChip && newChip.focused === 1;

// 2. Same control stayed connected and focused: no redundant focus call.
const sameRestore = focusIn(newBody);
sameRestore(newBody);
const keptSameWithoutRefocus = document.activeElement === newChip && newChip.focused === 1;

// 3. Focus moved outside .dock-panel while redrawing: never steal focus back.
const outside = makeNode('Main button');
const restore3 = focusIn(newBody);
newChip.isConnected = false;
document.activeElement = outside;
restore3(newBody);
const refusedOutsideSteal = document.activeElement === outside && newChip.focused === 1;

console.log(JSON.stringify({restoredFromHeading, keptSameWithoutRefocus, refusedOutsideSteal}));""")
    assert got == {
        'restoredFromHeading': True,
        'keptSameWithoutRefocus': True,
        'refusedOutsideSteal': True,
    }, got


def test_draw_fix_panel_loads_draft_when_cache_cleared_and_drops_stale_draw(client_modules):
    """Issue 3433: after settle() clears scheduleCache.drafts, drawFixPanel awaits wholeRota() before calling
    fixListFor() so quick-fill chips stay populated, and abandons the draw if overtaken or if loading fails."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    draw_fix = cut(source, r'\n(async function drawFixPanel\(force = false\) \{.*?\n\})\n')
    got = node(f"const {{gateBusy}} = await import({json.dumps((client_modules / 'rule_check_api.js').as_uri())});" + r"""
let fixPanelRota = 'r1', workspaceId = 'r1', fixDraws = 0, fixRefreshing = false, fixFocus = null, autoChecking = false;
const manualPress = null, manualRequests = new Map(), renderSerial = 1, sessionKey = () => 1, checkAccessEpoch = 0;
const checkGeneration = () => '1:0:0:0';  // the draft's check generation (app.ts) never moves here
let fixClosedMidDraw = null;
const scheduleCache = {drafts: new Map()}, fixCache = new Map(), footerFrom = new Map(), footerRedrawn = new WeakSet();
const calls = [];
let resolveRota = null;
const planOnDesk = () => true;
const closeDock = () => calls.push('closeDock');
const wholeRota = (id, a, b) => {
  calls.push(['wholeRota', id, a, b]);
  return new Promise((res, rej) => { resolveRota = {res, rej}; });
};
const fixListFor = async (id, data, force) => {
  calls.push(['fixListFor', id, !!data, force]);
  return {summary: {must: 1, could: 0}, causes: []};
};
const reportError = () => calls.push('reportError');
const sessionChanged = () => false;
const couldntLoad = s => s;
const redraw = () => calls.push('redraw');
const focusIn = () => () => {};
const stopAsking = () => {};
const ringCause = () => {};
const rotaFixGateCheck = () => null;
const watchGateCheck = () => {};
const fixHooks = () => ({});
const fixFocusHooks = (id, d) => { calls.push(['fixFocusHooks', id, !!d]); return {}; };
const fixPanelNodes = () => [];
const readyStep = () => null;
const focusedCause = () => null;
const alive = () => true;
const checkStalled = () => false;
const checkSaid = () => '';
const checkStarted = 0;
const startTick = () => {};
const el = () => ({});
const button = () => ({});
const dockPanel = ({build}) => {
  const body = {replaceChildren() {}, setAttribute() {}, removeAttribute() {}};
  build({body});
  calls.push('dockPanel');
};
globalThis.document = {querySelector: () => null};
""" + draw_fix + r"""
// 1. Cache empty: drawFixPanel awaits wholeRota() and passes loaded draft data to fixListFor & fixFocusHooks.
const p1 = drawFixPanel(true);
resolveRota.res({workspace: {id: 'r1'}});
await p1;

// 2. Overtaken while wholeRota() is in flight: stale draw exits without calling fixListFor or dockPanel.
const beforeStale = calls.length;
const p2 = drawFixPanel(false);
const r2 = resolveRota;
const p3 = drawFixPanel(false);
const r3 = resolveRota;
r2.res({workspace: {id: 'r1'}});
await p2;
const afterStale = calls.slice(beforeStale);
r3.rej(new Error('network'));
await p3;
const afterFail = calls.slice(beforeStale);
console.log(JSON.stringify({first: calls.slice(0, beforeStale), afterStale, afterFail}));""")
    assert got['first'] == [
        ['wholeRota', 'r1', True, True],
        ['fixListFor', 'r1', True, True],
        ['fixFocusHooks', 'r1', True],
        'dockPanel',
    ], got
    assert got['afterStale'] == [['wholeRota', 'r1', True, True], ['wholeRota', 'r1', True, True]], got
    # The draw still current says that its rota could not be read (#4676); the overtaken one said nothing.
    assert got['afterFail'] == [['wholeRota', 'r1', True, True], ['wholeRota', 'r1', True, True], 'reportError'], got


def test_refused_and_outdated_background_redraws_keep_an_unsaved_page(client_modules):
    """Issue 3363: drawPage's catch branch must never wipe a guarded page with unsaved edits on a 4xx refusal, an
    outdated-tab failure ('ask'), or a resumable 401 session expiry; clean pages, user navigation and sessionChanged
    still follow their own paths."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    drawn = cut(source, r'\n(function drawnGuard\(serial, shown\) \{.*?\})\n')
    draw_page = cut(source, r'\n(async function drawPage\(live = false, readsBefore, denied\) \{.*?\n\})\n')
    # What the draw ends with, letting the page it replaced go (#4993), belongs to none of the failures below.
    catch_block = cut(draw_page, r'\n(\s*catch \(e\) \{[\s\S]*\})\s*finally \{\s*shownBefore = previous = \[\];\s*frameShown = null;\s*\}\s*\}$')
    action = cut(source, r'\n(function drawFailureAction\([^\n]*\) \{.*?\n\})\n')
    restore_frame = cut(draw_page, r'\n(\s*const restoreFrame = \(\) => \{.*?\n\s*\};)\n')
    restore_shown = cut(draw_page, r'\n(\s*const restoreShown = \(\) => \{.*?\n\s*\};)\n')
    beside = cut(source, r'\n(const listsBeside = [^\n]*)\n')
    again = AGAIN + read_again(source)
    got = node(f"const {{ApiError,sessionChanged,notReadable,notAnswered,transientRead}}=await import({json.dumps((client_modules / 'api.js').as_uri())});" + r"""
class FakeEl {
  constructor(tag='div'){this.tag=tag.toUpperCase();this.children=[];this.parentNode=null;this.className='';this.inert=false;this._attrs={};this._connected=false;}
  focus(){document.activeElement=this;}
  get isConnected(){let c=this;while(c){if(c._connected)return true;c=c.parentNode;}return false;}
  get textContent(){return this.children.map(c=>typeof c==='string'?c:c.textContent||'').join('');}
  get classList(){const s=this;return {add(...cs){s.className=[...new Set([...s.className.split(/\s+/).filter(Boolean),...cs])].join(' ');},contains(c){return s.className.split(/\s+/).includes(c);}};}
  matches(sel){return sel.startsWith('.')&&this.className.split(/\s+/).includes(sel.slice(1));}
  setAttribute(k,v){this._attrs[k]=String(v);}
  getAttribute(k){return this._attrs[k]??null;}
  querySelector(sel){
    if(sel===':scope>.redraw-failed')return this.children.find(c=>c instanceof FakeEl&&c.matches('.redraw-failed'))||null;
    if(sel==='.planner-main:not([inert])')return this.children.find(c=>c instanceof FakeEl&&c.matches('.planner-main')&&!c.inert)||null;
    return null;
  }
  append(...nodes){for(const n of nodes){if(!n)continue;if(n instanceof FakeEl){n.remove();n.parentNode=this;}this.children.push(n);}}
  prepend(...nodes){for(const n of [...nodes].reverse()){if(!n)continue;if(n instanceof FakeEl){n.remove();n.parentNode=this;}this.children.unshift(n);}}
  replaceChildren(...nodes){for(const c of this.children)if(c instanceof FakeEl)c.parentNode=null;this.children=[];this.append(...nodes);}
  replaceWith(next){if(!this.parentNode)return;const i=this.parentNode.children.indexOf(this);if(i>=0){if(next instanceof FakeEl){next.remove();next.parentNode=this.parentNode;}this.parentNode.children[i]=next;this.parentNode=null;}}
  remove(){if(this.parentNode){this.parentNode.children=this.parentNode.children.filter(c=>c!==this);this.parentNode=null;}}
  get firstChild(){return this.children[0]||null;}
  after(...nodes){
    if(!this.parentNode)return;
    const i=this.parentNode.children.indexOf(this);
    for(const [k,n] of nodes.entries()){
      if(n instanceof FakeEl){n.remove();n.parentNode=this.parentNode;}
      this.parentNode.children.splice(i+1+k,0,n);
    }
  }
}
globalThis.Element=FakeEl;
globalThis.HTMLElement=FakeEl;
globalThis.HTMLInputElement=class HTMLInputElement extends FakeEl{};
globalThis.HTMLTextAreaElement=class HTMLTextAreaElement extends FakeEl{};
const bodyRoot=new FakeEl('body');bodyRoot._connected=true;
const topTitle=new FakeEl('div'),topActions=new FakeEl('div'),footStatus=new FakeEl('div');
globalThis.document={body:bodyRoot,activeElement:bodyRoot,
  querySelector:sel=>sel==='.topbar .page-title'?topTitle:sel==='.topbar .page-actions'?topActions:sel==='.app-footer .page-status'?footStatus:null};
const refused=e=>e instanceof ApiError&&e.status===403;
const el=(tag,attrs,...kids)=>{const n=new FakeEl(tag);if(attrs?.class)n.className=attrs.class;n.append(...kids.filter(Boolean));return n;};
const button=(label,onClick,cls)=>{const b=el('button',{class:cls||''},label);b.onClick=onClick;return b;};
const readFailed=(name,e,retry)=>{
  if(refused(e)){const n=el('div',{class:'notice info'},'Not available for your role.');n.setAttribute('role','note');return n;}
  const n=el('div',{class:'notice error read-failed'},el('span',{},`Couldn’t load ${name}. ${e.message||''}`));
  n.setAttribute('role','alert');
  if(retry)n.firstChild.after(' ',button('Retry',retry,'secondary small'));
  return n;
};
let leaveCheck=null,pendingLeave=null,renderSerial=1,quietRenderSerial=1,deferredPlannerBar=null;
let drawFailure=null,refreshFailed=false,pageFailed=false,redrawOwed=false,workspaceId='',draftNone=false;
let updateCalls=0,updateResult='none',staleCalls=[],orientCalls=0,leavingAllowed=true,leavingCalls=[],retryCalls=0,reloaded=0;
const serverBuild='b2';
const reloadFor=()=>{reloaded++;return true;};
const reloadToUpdate=()=>{reloaded++;};
const waitToolbar=()=>{},waitDrafts=()=>{},buildingPage=()=>{},failedPageName=()=>'Configuration';
let opening=false,listening=0;const updating=()=>{},openingPage=on=>{opening=on;},
  window={removeEventListener:(name,fn)=>{if(name==='projection-updating'&&fn===updating)listening--;}};
const requestsWaiting=()=>undefined,restoreTableScroll=()=>{},restoreRulesScroll=()=>{},revealConfigNav=()=>{},syncContainedLayout=()=>{},syncSelectionBars=()=>{},syncScheduleEmptyAction=()=>{},setScheduleBusy=()=>{};
const staleShown=n=>n;
const showStale=(on,e)=>staleCalls.push([on,e?.status??null]);
const orient=()=>{orientCalls++;};
const retryRefresh=()=>{retryCalls++;};
const renderPage=()=>{};
const leaving=(then,where)=>{leavingCalls.push(where);return leavingAllowed;};
const updateAfter=failed=>{updateCalls++;return failed?updateResult:'none';};
const dockDirty=()=>false,sheetStagedCount=()=>0;
const unsavedNow=()=>!!leaveCheck?.()||dockDirty()||sheetStagedCount()>0;
let view='configuration',lostRota=null,staffAllDuties=false,team=false,gone=[],frame={},rotaOpen='',words=[],earlier=0,saving=false,directoryRows=['Staff 01'];
const notify=said=>gone.push(said),went=what=>()=>{gone.push(what);},dropHoverCard=went('card'),closePopover=went('popover'),closeDialogs=went('dialogs'),closeDock=went('panel'),
  forgetRota=id=>gone.push('kept '+id),dropEarlierReads=()=>{earlier++;},ownSavingNow=()=>saving,tellSaves=(plain,given)=>gone.push('save told'+(given?' in the window':'')),clearOfflineDuties=went('offline copy'),bareFrame=went('frame'),showTyped=(said,words)=>{gone.push(...words);return {};},typedWords=()=>words,may=()=>team,checkViewDraft=()=>rotaOpen;
const listsRefused=new WeakSet(),isSettings=k=>['department','names','scheduling-groups'].includes(k),sectionOf=k=>k.replace('-','_');let routeParts=['department'];
""" + beside + "\n" + again + "\n" + drawn + "\n" + action + r"""
function runCase({error, waited=false, hasShown=true, dirty=true, update='none', secondFail=false, on='configuration', lost=false, reads=false, colleagues=false, rota='', words:own=['My own words'], lists=false, parts=['department'], underWay=false, pausing=false}){
  words=own;saving=underWay;earlier=0;directoryRows=['Staff 01'];routeParts=parts;if(lists)listsRefused.add(error);  view=on;lostRota=lost?error:null;team=reads;staffAllDuties=colleagues;gone=[];rotaOpen=rota;
  const form=el('div',{class:'config-layout'},'form-content');
  const main=new FakeEl('main');
  const body=new FakeEl('div');
  const shownBefore=hasShown?[form]:[];
  const keptBanner=null,keptFailed=null,keep=false,homeNow=null,serial=1,sameRota=false;
  const savedTitle=el('div',{class:'page-title'},'Configuration');
  const savedAction=el('button',{},'Save');
  const savedStatus=el('span',{},'Department');
  const frameShown=!waited&&hasShown?{title:savedTitle,actions:[savedAction],status:[savedStatus]}:null;
  topActions.replaceChildren();footStatus.replaceChildren();
  const line=el('p',{class:'sk-slow'},'Still loading');body.inert=waited;
  if(hasShown){if(waited)body.append(line);body.append(form);main.append(body);}else main.append(body);
  renderSerial=1;quietRenderSerial=1;deferredPlannerBar=null;
  leaveCheck=dirty?()=>true:null;pendingLeave=null;
  refreshFailed=false;pageFailed=false;redrawOwed=false;again.anew();againMore=pausing;if(pausing)again.failed();
  updateCalls=0;updateResult=update;staleCalls=[];orientCalls=0;leavingAllowed=false;leavingCalls=[];retryCalls=0;reloaded=0;
  """ + restore_frame + "\n" + restore_shown + r"""
  listening=0;
  const runOnce=(err)=>{
    opening=true;listening++;
    try{throw err;}
    """ + catch_block + r"""
  };
  runOnce(error);
  if(secondFail){
    const shownBefore2=[...main.children];
    shownBefore.splice(0,shownBefore.length,...shownBefore2);
    runOnce(error);
  }
  const notices=main.children.filter(c=>c instanceof FakeEl&&c.matches('.redraw-failed'));
  const noticeText=notices.map(n=>n.textContent);
  const noticeRoles=notices.map(n=>n.getAttribute('role'));
  const noticeButtonNodes=notices.flatMap(n=>n.children.filter(c=>c instanceof FakeEl&&c.tag==='BUTTON'));
  const noticeButtons=noticeButtonNodes.map(b=>b.textContent);
  // Clicking Retry on a kept unsaved form asks the leave guard first instead of discarding edits.
  const retryBtn=noticeButtonNodes.find(b=>b.textContent==='Retry');
  if(retryBtn)retryBtn.onClick();
  return {
    formKept: main.children.includes(form),
    bodyWiped: !main.children.includes(form) && body.children.length>0,
    guardKept: leaveCheck!==null,
    pageFailed,
    refreshFailed,
    redrawOwed,
    readAgain: again.paused()||againMore,
    loadedView: main.getAttribute('data-loaded-view'),
    loadedTab: main.getAttribute('data-loaded-tab'),
    noticeCount: notices.length,
    noticeText,
    noticeRoles,
    noticeButtons,
    leavingCalls,
    retryCalls,
    updateCalls,
    staleCalls,
    gone,
    dropped: earlier === 1 && directoryRows === null,
    usable: !main.inert && !body.inert || !main.children.includes(body),
    loadingLine: line.parentNode === main || line.parentNode === body && main.children.includes(body),
    waiting: [opening, listening],
    oriented: orientCalls,
    frameRestored: topActions.children.includes(savedAction) && footStatus.children.includes(savedStatus),
  };
}
const out={
  refusedUnsaved: runCase({error:new ApiError('FORBIDDEN','Not available for your role.',403), waited:false, hasShown:true, dirty:true, on:'schedule'}),
  ...Object.fromEntries([['configuration',['department'],true],['requests',[],true],['inbox',[],true],['feedback',[],true],['insights',['fairness'],true],
    ['people',[],false],['programmes',[],false],['rules',[],false],['configuration',['categories'],false],['configuration',['names'],false],['configuration',['scheduling-groups'],false],['configuration',[],false],['access',[],false],['people',['related','leave'],false]]
    .flatMap(([on,parts,stays])=>[true,false].map(dirty=>[`lists ${on} ${parts} ${dirty} ${stays}`,runCase({error:new ApiError('FORBIDDEN','No.',403), dirty, on, parts, lists:true})]))),
  ...Object.fromEntries([403,404].flatMap(status=>[true,false].flatMap(dirty=>[['page',{on:'people',parts:[]}],['rota',{on:'schedule',lost:true}],['lists',{on:'requests',parts:[],lists:true}]]
    .map(([what,o])=>[`paused ${what} ${status} ${dirty}`,runCase({error:new ApiError(status===403?'FORBIDDEN':'NOT_FOUND','No.',status),dirty,pausing:true,...o})])))),
  pausedNoAnswer: runCase({error:new ApiError('DATABASE_UNAVAILABLE','Busy.',503), dirty:false, pausing:true, on:'people', parts:[]}),
  listsWaited: runCase({error:new ApiError('FORBIDDEN','No.',403), dirty:false, waited:true, on:'requests', parts:[], lists:true}),
  refusedSaving: runCase({error:new ApiError('FORBIDDEN','No.',403), dirty:true, underWay:true}),
  refusedSavingChosen: runCase({error:new ApiError('FORBIDDEN','No.',403), dirty:true, words:[], underWay:true}),
  refusedChosen: runCase({error:new ApiError('FORBIDDEN','No.',403), dirty:true, words:[]}),
  refusedUnsavedElsewhere: runCase({error:new ApiError('FORBIDDEN','Not available for your role.',403), waited:false, hasShown:true, dirty:true}),
  refusedUnsavedTwice: runCase({error:new ApiError('FORBIDDEN','Not available for your role.',403), waited:false, hasShown:true, dirty:true, secondFail:true, on:'schedule'}),
  notFoundUnsaved: runCase({error:new ApiError('NOT_FOUND','Record gone.',404), waited:false, hasShown:true, dirty:true, on:'schedule'}),
  notFoundUnsavedElsewhere: runCase({error:new ApiError('NOT_FOUND','Record gone.',404), waited:false, hasShown:true, dirty:true}),
  outdatedUnsaved: runCase({error:new TypeError('Unexpected shape'), waited:false, hasShown:true, dirty:true, update:'ask'}),
  refusedClean: runCase({error:new ApiError('FORBIDDEN','Not available for your role.',403), waited:false, hasShown:true, dirty:false}),
  stayedThenFailed: runCase({error:new ApiError('DATABASE_UNAVAILABLE','Busy.',503), waited:true, hasShown:true, dirty:false}),
  stayedThenRefused: runCase({error:new ApiError('FORBIDDEN','No.',403), waited:true, hasShown:true, dirty:false}),
  // A page that fails before it was ever shown: what it shows instead (the note, Retry) opens it.
  ...Object.fromEntries([[403,'FORBIDDEN'],[404,'NOT_FOUND'],[500,'INTERNAL_ERROR'],[503,'DATABASE_UNAVAILABLE'],[0,'READ_UNAVAILABLE'],[401,'SESSION_EXPIRED']].flatMap(([status,code])=>
    [true,false].map(waited=>[`failed at first ${status} ${waited}`,runCase({error:new ApiError(code,'No.',status),waited,hasShown:false,dirty:false,on:'people',parts:[]})]))),
  refusedNav: runCase({error:new ApiError('FORBIDDEN','Not available for your role.',403), waited:true, hasShown:false, dirty:false}),
  expiredUnsaved: runCase({error:new ApiError('SESSION_EXPIRED','Session expired.',401), waited:false, hasShown:true, dirty:true}),
  sessionChangedCase: runCase({error:new ApiError('SESSION_CHANGED','Account changed.',0), waited:false, hasShown:true, dirty:true}),
  rotaRefused: runCase({error:new ApiError('FORBIDDEN','Not available for your role.',403), waited:false, hasShown:true, dirty:true, lost:true, rota:'r1'}),
  serverError: runCase({error:new ApiError('SERVER_ERROR','Service had a problem.',500), waited:false, hasShown:true, dirty:true}),
  scheduleUnavailable: runCase({error:new ApiError('DATABASE_UNAVAILABLE','Busy.',503), dirty:false, on:'schedule'}),
  scheduleNoAnswer: runCase({error:new ApiError('READ_UNAVAILABLE','Connection lost.',0), dirty:false, on:'schedule'}),
  scheduleUnreadable: runCase({error:new ApiError('UNEXPECTED_RESPONSE','Unreadable.',200), dirty:false, on:'schedule'}),
  scheduleFault: runCase({error:new ApiError('INTERNAL_ERROR','Fault.',500), dirty:false, on:'schedule'}),
  unreadableElsewhere: runCase({error:new ApiError('UNEXPECTED_RESPONSE','Unreadable.',200), dirty:false}),
  ownRefused: runCase({error:new ApiError('FORBIDDEN','No.',403), dirty:false, on:'schedule', lost:true}),
  ownGone: runCase({error:new ApiError('NOT_FOUND','Gone.',404), dirty:true, on:'schedule', lost:true}),
  colleaguesRefused: runCase({error:new ApiError('FORBIDDEN','No.',403), dirty:false, on:'schedule', lost:true, colleagues:true}),
  teamRefused: runCase({error:new ApiError('FORBIDDEN','No.',403), dirty:false, on:'schedule', lost:true, reads:true}),
  listRefused: runCase({error:new ApiError('FORBIDDEN','No.',403), dirty:true, on:'requests', lost:true}),
  besideRefused: runCase({error:new ApiError('FORBIDDEN','No.',403), dirty:true, on:'schedule'}),
};
console.log(JSON.stringify(out));""")
    # However a draw fails, the page stops counting as opening and stops listening for rules being rebuilt.
    assert {case: r['waiting'] for case, r in got.items()} == {case: [False, 0] for case in got}

    # 1. A list beside the Schedule's rota refused (403) with something unsaved: keeps form, guard, frame, shows refusal notice (no duplicate on repeat).
    r = got['refusedUnsaved']
    assert r['formKept'] and r['guardKept'] and not r['pageFailed'] and r['redrawOwed']
    assert r['loadedView'] == 'schedule' and r['loadedTab'] == 'department'
    assert r['frameRestored']
    assert r['noticeCount'] == 1 and r['noticeText'] == ['Not available for your role.']
    assert r['noticeRoles'] == ['status'] and r['noticeButtons'] == []

    r2 = got['refusedUnsavedTwice']
    assert r2['formKept'] and r2['guardKept'] and r2['noticeCount'] == 1

    # 2. Other 4xx refusal (404) with unsaved form: keeps form & guard, shows notice with guarded Retry.
    nf = got['notFoundUnsaved']
    assert nf['formKept'] and nf['guardKept'] and not nf['pageFailed']
    assert nf['noticeCount'] == 1 and 'Couldn’t load Configuration.' in nf['noticeText'][0]
    assert nf['noticeButtons'] == ['Retry']
    assert nf['leavingCalls'] == ['Configuration'] and nf['retryCalls'] == 0

    # Every other page is drawn as refused, whatever is typed, and gives the words back (#4446).
    for case in ('refusedUnsavedElsewhere', 'notFoundUnsavedElsewhere'):
        assert got[case]['bodyWiped'] and got[case]['pageFailed'] and not got[case]['guardKept'] and got[case]['noticeCount'] == 0, case
        assert got[case]['gone'] == ['card', 'popover', 'dialogs', 'panel', 'kept ', 'frame', 'My own words'], case

    # The shared lists refused beside a page's own read leave the page and what is typed on it; where they are the page, or it
    # is not certain, the page goes.
    shared = {case.split(' ')[1]: r for case, r in got.items() if case.startswith('lists ')}
    assert len(shared) >= 9
    for case, r in got.items():
        if case.startswith('lists '):
            dirty, stays = (word == 'true' for word in case.rsplit(' ', 2)[1:])
            assert (r['formKept'], r['bodyWiped']) == (stays, not stays), case
            if stays:
                assert r['guardKept'] is dirty and r['noticeText'] == ['Not available for your role.'] and r['gone'] == ['popover'], case
    # Refused is an answer: whatever was refused, no try planned before is left over, and refused lists are not asked for at
    # every pulse either. (With something unsaved, giving it up draws the page again, as ever.)
    paused = {case: r for case, r in got.items() if case.startswith('paused ')}
    assert len(paused) == 12 and not any(r['readAgain'] for r in paused.values()), paused
    assert {case for case, r in paused.items() if r['redrawOwed']} == {'paused lists 403 true', 'paused lists 404 true'}
    assert got['pausedNoAnswer']['readAgain']
    assert got['listsWaited']['formKept'] and got['listsWaited']['usable'] and not got['listsWaited']['loadingLine']  # after a save of their own

    # Refused with a save on its way: how it ended is told when it is known (tellSaves), never that it was not saved.
    assert got['refusedSaving']['gone'][-2:] == ['My own words', 'save told in the window']
    assert got['refusedSavingChosen']['gone'][-1] == 'save told'
    # What was asked for before the refusal is not drawn after it; a page that stays keeps its reads.
    assert got['refusedSaving']['dropped'] and got['refusedChosen']['dropped'] and not got['serverError']['dropped']

    # Something chosen, nothing typed: it cannot be given back, so it is said.
    assert got['refusedChosen']['gone'][-1] == 'That page is no longer available to you. Your unsaved changes were not saved.'

    # 3. Outdated tab ('ask') with unsaved form: keeps form & guard, shows notice with Reload to update.
    od = got['outdatedUnsaved']
    assert od['formKept'] and od['guardKept'] and not od['pageFailed']
    assert od['noticeCount'] == 1 and od['noticeButtons'] == ['Reload to update']

    # 4. Clean page or user navigation: still shows normal refusal page and clears guard.
    assert not got['refusedClean']['formKept'] and got['refusedClean']['pageFailed'] and not got['refusedClean']['guardKept']
    # Later live redraws find it opened: they neither scroll it to its top nor take the focus (#4768).
    first = {name: case for name, case in got.items() if name.startswith('failed at first')}
    assert len(first) == 12 and all(case['oriented'] == 1 and not case['redrawOwed'] for case in first.values()), first
    assert not got['refusedNav']['formKept'] and got['refusedNav']['pageFailed'] and not got['refusedNav']['guardKept']

    # 5. Session expiry (401) during background redraw with unsaved edits: keeps form/guard underneath resume shade, no extra notice or update check.
    ex = got['expiredUnsaved']
    assert ex['formKept'] and ex['guardKept'] and not ex['pageFailed']
    assert ex['noticeCount'] == 0 and ex['updateCalls'] == 0 and ex['redrawOwed']

    # 6. sessionChanged: ignored cleanly (never marks pageFailed or shows notices or calls updateAfter).
    sc = got['sessionChangedCase']
    assert not sc['pageFailed'] and sc['noticeCount'] == 0 and sc['updateCalls'] == 0

    # The rota itself was refused on its Fix list page: nothing of it stays; the typed words are given back alone (#4349).
    assert not got['rotaRefused']['formKept'] and got['rotaRefused']['noticeCount'] == 0

    # 7. Server error (500): keeps form under stale banner as before.
    se = got['serverError']
    assert se['formKept'] and se['guardKept'] and se['refreshFailed'] and se['staleCalls'] == [[True, 500]]

    # 8. A schedule keeps its days whenever the server gave no usable answer (#4397), and asks again when it was only unavailable.
    for case in ('scheduleUnavailable', 'scheduleNoAnswer', 'scheduleUnreadable', 'scheduleFault'):
        assert got[case]['formKept'] and got[case]['refreshFailed'] and not got[case]['gone'], case
        assert got[case]['readAgain'] is (case != 'scheduleFault'), case
    assert not got['serverError']['readAgain']
    # So does every other page, also under an answer that is not data.
    assert got['unreadableElsewhere']['formKept'] and got['unreadableElsewhere']['staleCalls'] == [[True, 200]]
    assert got['unreadableElsewhere']['readAgain']

    # A page that stayed while the person waited for it to be read again: failed, it can be used, as possibly old, without the
    # line that said it was loading; refused, nothing of it is left.
    assert got['stayedThenFailed']['formKept'] and got['stayedThenFailed']['usable'] and not got['stayedThenFailed']['loadingLine']
    assert got['stayedThenFailed']['staleCalls'] == [[True, 503]] and got['stayedThenFailed']['readAgain']
    assert got['stayedThenRefused']['bodyWiped'] and got['stayedThenRefused']['usable'] and not got['stayedThenRefused']['loadingLine']
    assert got['stayedThenRefused']['staleCalls'] == []

    # 9. Refused or gone: everything of the days on screen, whatever is unsaved; a person's own also in the phone's saved copy.
    every = ['card', 'popover', 'dialogs', 'panel', 'kept ']
    for case, copy in (('ownRefused', True), ('ownGone', True), ('colleaguesRefused', False), ('teamRefused', False)):
        assert got[case]['bodyWiped'] and not got[case]['staleCalls'], case
        assert got[case]['gone'] == every + ['offline copy'] * copy + ['frame', 'My own words'], case
    assert got['rotaRefused']['gone'] == [*every[:4], 'kept r1', 'frame', 'My own words']
    assert got['listRefused']['bodyWiped'] and got['listRefused']['gone'] == [*every, 'frame', 'My own words']
    assert got['besideRefused']['formKept'] and got['besideRefused']['gone'] == []


def test_the_stale_notice_says_the_day_of_data_from_another_day(client_modules):
    """A page left open overnight never reads as this morning's."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    show = cut(source, r'\n(function showStale\(on, error\) \{.*?\nfunction paintStale\(main\) \{.*?\n\})\n')
    got = node(DOM_GLOBALS + f"""
const {{errorWords,formatTime,formatDay,toLocal}}=await import({json.dumps((client_modules / 'dom.js').as_uri())});
const {{ApiError}}=await import({json.dumps((client_modules / 'api.js').as_uri())});
""" + r"""
let stale=false,staleError=null,freshAt=0,staleBanner=null,refreshFailed=true,view='schedule',held=0;
const pageReadsFrom=-1,readsDone=()=>1,zone=()=>'UTC',departmentToday=()=>'2026-12-24',retryRefresh=()=>{},rotaMayBeOld=()=>{held++;};
const icon=()=>null,button=()=>null,note=text=>({text,classList:{add(){}},setAttribute(){},prepend(){},append(){}});
const whenPressEnds=(_,run)=>run();  // no button is held down
const main={isConnected:true,dataset:{},hasAttribute:()=>true,querySelector:()=>null,prepend(n){this.banner=n;}};document.querySelector=s=>s==='#main'?main:null;
""" + show + r"""
const said=at=>{stale=false;freshAt=Date.parse(at);showStale(true);return main.banner.text;};
console.log(JSON.stringify([said('2026-12-24T07:05:00Z'),said('2026-12-23T22:10:00Z'),held]));""")
    assert got == ['Couldn’t refresh · showing data from 07:05', 'Couldn’t refresh · showing data from Wed 23 Dec 22:10', 2]


def test_a_page_read_again_at_its_own_address_stays_until_it_is_drawn(client_modules):
    """What drawPage leaves on screen (not to be used) while the new page is read. After a save made on any page, that page
    stays. Another address, rota or role starts empty, and so does a page that never loaded."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    rule = cut(source, r'\n(    const draftIn = .*?\n    let previous = [^\n]*\n)')
    got = node(r"""
const kept=({view='people',shown=view,tab='',shownTab=tab,hash='#'+view,drawn=hash,waited=true,changedPage=shown!==view,earlier=false,keep=false,homeNow=null,sub=false,nodes=['list']}={})=>{
  const routeParts=tab?[tab]:[],renderedHash=drawn,location={hash},schedSubPage=()=>sub;
  const main={childNodes:nodes,getAttribute:k=>k==='data-loaded-view'?shown:shownTab},document={querySelector:sel=>sel==='dialog[data-typed]'?null:main};
  """ + rule + r"""
  return previous.length>0;
};
console.log(JSON.stringify({
  peopleAfterSave:kept(),accessAfterSave:kept({view:'access',tab:'routes'}),rulePageAfterSave:kept({view:'rules',tab:'x',hash:'#rules/x'}),homeAfterSave:kept({view:'home'}),
  liveUpdate:kept({waited:false}),configurationSection:kept({view:'configuration',tab:'tags',shownTab:'rooms',hash:'#configuration/tags',drawn:'#configuration/rooms'}),
  anotherPage:kept({shown:'home',drawn:'#home'}),anotherTab:kept({view:'access',tab:'routes',shownTab:'people',hash:'#access/routes',drawn:'#access/people'}),
  anotherRecord:kept({view:'rules',tab:'x',shownTab:'y',hash:'#rules/x',drawn:'#rules/y'}),anotherQuery:kept({view:'requests',hash:'#requests?type=swap',drawn:'#requests'}),
  neverLoaded:kept({shown:null,changedPage:false}),otherRole:kept({earlier:true}),
  rotaGrid:kept({view:'schedule',keep:true}),homeInBackground:kept({view:'home',waited:false,homeNow:{}}),
}));""")
    stays = {'peopleAfterSave', 'accessAfterSave', 'rulePageAfterSave', 'homeAfterSave', 'liveUpdate', 'configurationSection'}
    assert {name for name, stayed in got.items() if stayed} == stays, got


def test_draw_failure_action_decision_matrix(client_modules):
    """drawFailureAction classifies every drawPage catch outcome without conflating refusals, outdated tabs, session
    expiry and session changes."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    helper = cut(source, r'\n(function drawFailureAction\([^\n]*\) \{.*?\n\})\n')
    got = node(helper + r"""
const base={waited:false,hasShown:true,unsaved:false,update:'none',sessionEnded:false,unreachable:false,expired:false};
console.log(JSON.stringify({
  sessionEnded: drawFailureAction({...base, sessionEnded:true, unsaved:true}),
  unreachableShown: drawFailureAction({...base, unreachable:true, hasShown:true}),
  unreachableNoShown: drawFailureAction({...base, unreachable:true, hasShown:false}),
  expiredUnsavedBg: drawFailureAction({...base, expired:true, unsaved:true}),
  expiredCleanBg: drawFailureAction({...base, expired:true, unsaved:false}),
  expiredNav: drawFailureAction({...base, expired:true, waited:true, unsaved:true}),
  reloadClean: drawFailureAction({...base, update:'reload', unsaved:false}),
  askUnsavedBg: drawFailureAction({...base, update:'ask', unsaved:true}),
  askDialogBg: drawFailureAction({...base, update:'ask', unsaved:false}),
  askNav: drawFailureAction({...base, update:'ask', waited:true, unsaved:true}),
  refusedUnsavedBg: drawFailureAction({...base, unsaved:true}),
  refusedCleanBg: drawFailureAction({...base, unsaved:false}),
  refusedNav: drawFailureAction({...base, waited:true, unsaved:true}),
  refusedNoShown: drawFailureAction({...base, hasShown:false, unsaved:true}),
}));""")
    assert got == {
        'sessionEnded': 'ignore',
        'unreachableShown': 'stale',
        'unreachableNoShown': 'replace',
        'expiredUnsavedBg': 'keep-expired',
        'expiredCleanBg': 'replace',
        'expiredNav': 'replace',
        'reloadClean': 'ignore',
        'askUnsavedBg': 'keep-notice',
        'askDialogBg': 'keep-notice',
        'askNav': 'replace',
        'refusedUnsavedBg': 'keep-notice',
        'refusedCleanBg': 'replace',
        'refusedNav': 'replace',
        'refusedNoShown': 'replace',
    }, got


def test_reveal_config_nav_handles_direct_nav_client_scrollport_and_shrink(client_modules):
    """revealConfigNav accepts .config-nav directly (for observeSize), measures against the visible client scrollport,
    re-reveals when the menu shrinks (e.g. footer measurement or resize), ignores detached navs, and never scrolls the
    outer window."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    block = cut(source, r'\n(let configNavScroll = null;\nconst captureConfigNavScroll = .*?\nfunction revealConfigNav\(.*?\n\})\n')
    got = node(r"""
class FakeHTMLElement {
  constructor(cls) {
    this.className = cls;
    this.isConnected = true;
    this.scrollTop = 0;
    this.scrollLeft = 0;
    this.clientTop = 0;
    this.clientLeft = 0;
    this.clientWidth = 212;
    this.clientHeight = 748;
    this.scrollWidth = 212;
    this.scrollHeight = 972;
    this._top = 76;
    this._left = 92;
    this._extraBottom = 0;
    this._active = null;
  }
  matches(sel) { return sel === '.config-nav' && this.className.split(/\s+/).includes('config-nav'); }
  querySelector(sel) {
    if (sel === '.config-nav') return this.matches('.config-nav') ? null : this._nav || null;
    if (sel.includes('aria-current')) return this._active;
    return null;
  }
  getBoundingClientRect() {
    return {
      left: this._left,
      top: this._top,
      right: this._left + this.clientWidth,
      bottom: this._top + this.clientTop + this.clientHeight + this._extraBottom,
      width: this.clientWidth,
      height: this.clientTop + this.clientHeight + this._extraBottom,
    };
  }
}
globalThis.HTMLElement = FakeHTMLElement;
const window = new EventTarget();
const main = new FakeHTMLElement('main');
const document = { getElementById: id => id === 'main' ? main : null };
let windowScrollCalls = 0;
globalThis.scrollTo = () => { windowScrollCalls++; };
function makeItem(nav, contentTop, height = 32, contentLeft = 2, width = 208) {
  return {
    getBoundingClientRect() {
      const top = nav._top + nav.clientTop + contentTop - nav.scrollTop;
      const left = nav._left + nav.clientLeft + contentLeft - nav.scrollLeft;
      return { left, top, right: left + width, bottom: top + height, width, height };
    },
  };
}
""" + block + r"""
// 1. Direct .config-nav element (as observeSize passes it) reveals Notifications at 1440x900 (y=769.5..801.5 in 748px).
const nav1 = new FakeHTMLElement('tabs config-nav');
nav1._active = makeItem(nav1, 769.5, 32);
revealConfigNav(nav1);
const r1 = nav1._active.getBoundingClientRect();
const case1 = {
  scrollTop: nav1.scrollTop,
  inView: r1.top >= nav1._top && r1.bottom <= nav1._top + nav1.clientHeight,
};

// 2. Active item sitting in the bottom band (Department settings y=736.5..768.5) becomes clipped when nav shrinks
//    from 784px to 748px (e.g. footer grows); a follow-up revealConfigNav(nav) brings it fully back inside.
const nav2 = new FakeHTMLElement('tabs config-nav');
nav2.clientHeight = 784;
nav2._active = makeItem(nav2, 736.5, 32);
revealConfigNav(nav2);
const beforeShrink = nav2.scrollTop;
nav2.clientHeight = 748;
revealConfigNav(nav2);
const r2 = nav2._active.getBoundingClientRect();
const case2 = {
  beforeShrink,
  afterShrink: nav2.scrollTop,
  inView: r2.top >= nav2._top && r2.bottom <= nav2._top + nav2.clientHeight,
};

// 3. Outer rect taller than clientHeight (e.g. bottom scrollbar/border): must measure against clientHeight, not rect.bottom.
const nav3 = new FakeHTMLElement('tabs config-nav');
nav3.clientHeight = 740;
nav3._extraBottom = 16;
nav3._active = makeItem(nav3, 710, 32);  // bottom=742 > clientHeight 740, but <= outer rect bottom 756 - 8 = 748!
revealConfigNav(nav3);
const r3 = nav3._active.getBoundingClientRect();
const case3 = {
  scrollTop: nav3.scrollTop,
  inView: r3.top >= nav3._top && r3.bottom <= nav3._top + nav3.clientHeight,
};

// 4. Detached nav is a safe no-op.
const nav4 = new FakeHTMLElement('tabs config-nav');
nav4.isConnected = false;
nav4._active = makeItem(nav4, 769.5, 32);
revealConfigNav(nav4);
const case4 = { scrollTop: nav4.scrollTop };

// 5. Tiny container (clientHeight=40 < itemHeight+16=48) centers cleanly without oscillating.
const nav5 = new FakeHTMLElement('tabs config-nav');
nav5.clientHeight = 40;
nav5.scrollHeight = 400;
nav5._active = makeItem(nav5, 200, 32);
revealConfigNav(nav5);
const firstTiny = nav5.scrollTop;
revealConfigNav(nav5);
const r5 = nav5._active.getBoundingClientRect();
const case5 = {
  stable: firstTiny === nav5.scrollTop,
  inView: r5.top >= nav5._top && r5.bottom <= nav5._top + nav5.clientHeight,
};

// 6. A tall layout clamps the scroll before the rail observer sees an intermediate size.
// Only the viewport reports the return to 900px. Use the mounted rail after a page swap.
main._nav = nav1;
nav1.clientHeight = nav1.scrollHeight;
nav1.scrollTop = 0;
nav1.clientHeight = 748;
const last = makeItem(nav1, 934);
const inside = item => {
  const rect = item.getBoundingClientRect();
  return rect.top >= nav1._top && rect.bottom <= nav1._top + nav1.clientHeight;
};
const clipped = !inside(nav1._active);
window.dispatchEvent(new Event('resize'));
const case6 = { clipped, active: inside(nav1._active), last: inside(last) };
main._nav = null;
nav1.scrollTop = 0;
window.dispatchEvent(new Event('resize'));
case6.leftAlone = nav1.scrollTop === 0;

console.log(JSON.stringify({ case1, case2, case3, case4, case5, case6, windowScrollCalls }));
""")
    assert got['case1']['inView'] and got['case1']['scrollTop'] > 0, got
    assert got['case2']['beforeShrink'] == 0 and got['case2']['afterShrink'] > 0 and got['case2']['inView'], got
    assert got['case3']['scrollTop'] > 0 and got['case3']['inView'], got
    assert got['case4']['scrollTop'] == 0, got
    assert got['case5']['stable'] and got['case5']['inView'], got
    assert all(got['case6'].values()), got
    assert got['windowScrollCalls'] == 0, got


def test_academic_calendar_missing_members_renders_and_gates_add_members_action(client_modules):
    """Issue 586: uncovered academic calendar periods offer an inline Add members action beside the warning badge
    on both Programmes > Academic calendar and the Schedule academic band, gated by programme membership permission."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    helpers = cut(source, r'\n(let pendingMembershipPreset = null;\n.*?async function academicBand\(days\) \{.*?\n\})\n')
    cat_block = cut(source, r"\n\s*(if \(kind === 'programme_calendar_entries'\) \{.*?\n\s*\})\n\s*if \(kind === 'rotations'\)")
    cat_editable = cut(source, r'\n(const catalogueEditable = \(kind\) => \{.*?\n\};\n)')
    script = DOM_GLOBALS + f"""
const ui=await import({json.dumps((client_modules / 'dom.js').as_uri())});
const dates=await import({json.dumps((client_modules / 'date_picker.js').as_uri())});
const logic=await import({json.dumps((client_modules / 'planner_logic.js').as_uri())});
const bulkMod=await import({json.dumps((client_modules / 'bulk.js').as_uri())});
const {{CAPABILITY,el,badge,button,plural,labelOf,hasAccess}}=ui;
const {{lastIncludedDate}}=dates;
const {{membershipCovers}}=logic;
const {{editRoles}}=bulkMod;
const formatDate=d=>d,zone=()=>'UTC',addDays=(d,n)=>{{const x=new Date(d+'T00:00:00Z');x.setUTCDate(x.getUTCDate()+n);return x.toISOString().slice(0,10);}};
const departmentToday=()=>'2026-10-01';
const paths={{programmes:{{roles:[CAPABILITY.ADMIN,CAPABILITY.COORDINATOR,CAPABILITY.PROGRAMME_LEAD]}}}};
let me={{identity_id:'id-coord',person_id:'p-coord',roles:['coordinator'],organisation:{{input_revision:1}}}};
const permits=(...keys)=>Boolean(me&&keys.some(k=>hasAccess(me.roles,k)));
const may=()=>false;
const programmes=[
  {{id:'prog-a',name:'Residency programme A',owner_identity_id:'id-lead-a'}},
  {{id:'prog-b',name:'Residency programme B',owner_identity_id:'id-lead-b'}},
];
let memberships=[
  {{id:'pm-lead',person_id:'p-lead-member',programme_id:'prog-a',starts_on:'2026-01-01',ends_on:'2027-01-01'}},
];
const rows=kind=>kind==='programmes'?programmes:kind==='programme_memberships'?memberships:[];
const find=(kind,id)=>rows(kind).find(r=>r.id===id);
const name=(kind,id)=>find(kind,id)?.name||id;
const ctx=()=>({{}});
const protectedTimeRule=()=>null;
const academicCache=new Map();
let academicRevision='';
let bandEntries=[];
const get=async()=>({{programme_calendar:bandEntries}});
const opened=[],navigated=[];
const openFiltered=(id,filters,q,conditions)=>opened.push({{id,filters,q,conditions}});
const navigate=target=>navigated.push(target);
// Minimal click dispatch on our lightweight N nodes.
N.prototype.addEventListener=function(ev,fn){{(this._listeners||={{}})[ev]=[...(this._listeners?.[ev]||[]),fn];}};
N.prototype.click=function(){{for(const fn of this._listeners?.click||[])fn({{target:this,preventDefault(){{}},stopPropagation(){{}}}});}};
const buttonsIn=node=>{{
  const out=[];
  const walk=n=>{{for(const c of n.children){{if(c.tagName==='BUTTON')out.push(c);walk(c);}}}};
  walk(node);return out;
}};
""" + cat_editable + helpers + f"""
function renderCalendarRow(row){{
  const kind='programme_calendar_entries',box=el('span',{{class:'ct-name'}});
  {cat_block}
  return box;
}}
const uncovered={{id:'e1',programme_id:'prog-a',programme_name:'Residency programme A',name:'Autumn teaching block',kind:'academic_block',starts_on:'2026-10-05',ends_on:'2026-10-10',confirmed_members:0}};
const covered={{id:'e2',programme_id:'prog-a',programme_name:'Residency programme A',name:'Winter exam week',kind:'academic_block',starts_on:'2026-11-02',ends_on:'2026-11-06',confirmed_members:1}};
const otherProg={{id:'e3',programme_id:'prog-b',programme_name:'Residency programme B',name:'Spring seminar',kind:'academic_block',starts_on:'2026-10-05',ends_on:'2026-10-10',confirmed_members:0}};

async function inspectRole(account,entry,withCoveringMember=false){{
  me={{...account,organisation:{{input_revision:1}}}};
  memberships=withCoveringMember
    ?[{{id:'pm-cov',person_id:'p-trainee',programme_id:'prog-a',starts_on:'2026-10-01',ends_on:'2026-12-01'}}]
    :[{{id:'pm-lead',person_id:'p-lead-member',programme_id:'prog-a',starts_on:'2026-01-01',ends_on:'2027-01-01'}}];
  academicCache.clear();
  bandEntries=[entry];
  const catNode=renderCalendarRow(entry);
  const catBtns=buttonsIn(catNode);
  const [bandNode]=await academicBand(['2026-10-05','2026-10-09']);
  const bandBtns=buttonsIn(bandNode);
  return {{
    catText:catNode.textContent,
    catButtons:catBtns.map(b=>b.textContent),
    catButtonClasses:catBtns.map(b=>b.className),
    bandText:bandNode.textContent,
    bandButtons:bandBtns.map(b=>b.textContent),
    clickCat:()=>catBtns[0]?.click(),
    clickBand:()=>bandBtns[0]?.click(),
  }};
}}

// No members cover Oct 5..10 when memberships only has a membership for another period:
memberships=[];
const coord=await inspectRole({{identity_id:'id-coord',person_id:'p-c',roles:['coordinator']}},{{...uncovered}},false);
// Override memberships empty for uncovered check on catalogue too:
const runEmpty=async(account,entry)=>{{
  me={{...account,organisation:{{input_revision:1}}}};
  memberships=account.extraMemberships||[];
  academicCache.clear();
  bandEntries=[entry];
  const catNode=renderCalendarRow(entry);
  const catBtns=buttonsIn(catNode);
  const [bandNode]=await academicBand(['2026-10-05','2026-10-09']);
  const bandBtns=buttonsIn(bandNode);
  return {{catText:catNode.textContent,catButtons:catBtns.map(b=>b.textContent),catClass:catBtns[0]?.className||'',
    bandText:bandNode.textContent,bandButtons:bandBtns.map(b=>b.textContent),catBtns,bandBtns}};
}};

const asAdmin=await runEmpty({{identity_id:'id-adm',person_id:'p-a',roles:['admin']}},uncovered);
const asCoord=await runEmpty({{identity_id:'id-coord',person_id:'p-c',roles:['coordinator']}},uncovered);
const asOwnerLead=await runEmpty({{identity_id:'id-lead-a',person_id:'p-la',roles:['programme_lead']}},uncovered);
const asMemberLead=await runEmpty({{identity_id:'id-lead-m',person_id:'p-lm',roles:['programme_lead'],
  extraMemberships:[{{id:'pm-lm',person_id:'p-lm',programme_id:'prog-a',starts_on:'2026-09-01',ends_on:'2026-10-03'}}]}},uncovered);
const asLeadOtherProg=await runEmpty({{identity_id:'id-lead-a',person_id:'p-la',roles:['programme_lead','approver']}},otherProg);
const asApprover=await runEmpty({{identity_id:'id-app',person_id:'p-ap',roles:['approver']}},uncovered);
const asAuditor=await runEmpty({{identity_id:'id-aud',person_id:'p-au',roles:['auditor']}},uncovered);
const asStaff=await runEmpty({{identity_id:'id-stf',person_id:'p-st',roles:['staff'],trainee:true}},{{...uncovered,confirmed_members:undefined}});
const withMembers=await runEmpty({{identity_id:'id-coord',person_id:'p-c',roles:['coordinator'],
  extraMemberships:[{{id:'pm-full',person_id:'p-t1',programme_id:'prog-a',starts_on:'2026-10-01',ends_on:'2026-12-01'}}]}},covered);

// Activating Add members queues programme + period filters, preset, and navigates to Programmes > Programme memberships.
me={{identity_id:'id-coord',person_id:'p-c',roles:['coordinator'],organisation:{{input_revision:1}}}};
asCoord.catBtns[0].click();
const afterCatClick={{opened:opened.slice(),navigated:navigated.slice(),preset:pendingMembershipPreset}};
opened.length=0;navigated.length=0;pendingMembershipPreset=null;
asCoord.bandBtns[0].click();
const afterBandClick={{opened:opened.slice(),navigated:navigated.slice(),preset:pendingMembershipPreset}};

const summary=x=>({{catWarn:x.catText.includes('No confirmed members cover this period'),catButtons:x.catButtons,catClass:x.catClass,
  bandWarn:x.bandText.includes('No confirmed members cover this period'),bandButtons:x.bandButtons}});
console.log(JSON.stringify({{
  asAdmin:summary(asAdmin),
  asCoord:summary(asCoord),
  asOwnerLead:summary(asOwnerLead),
  asMemberLead:summary(asMemberLead),
  asLeadOtherProg:summary(asLeadOtherProg),
  asApprover:summary(asApprover),
  asAuditor:summary(asAuditor),
  asStaff:summary(asStaff),
  withMembers:summary(withMembers),
  afterCatClick,
  afterBandClick,
}}));
"""
    got = node(script)
    for permitted_key in ('asAdmin', 'asCoord'):
        assert got[permitted_key] == {
            'catWarn': True, 'catButtons': ['Add members'], 'catClass': 'link-button',
            'bandWarn': True, 'bandButtons': ['Add members'],
        }, (permitted_key, got[permitted_key])
    # Unauthorized viewers, a programme's own lead among them, never receive Add members, even when the warning badge is shown.
    for denied_key in ('asOwnerLead', 'asMemberLead', 'asLeadOtherProg', 'asApprover', 'asAuditor'):
        assert got[denied_key] == {
            'catWarn': True, 'catButtons': [], 'catClass': '',
            'bandWarn': True, 'bandButtons': [],
        }, (denied_key, got[denied_key])
    assert got['asStaff']['catButtons'] == [] and got['asStaff']['bandButtons'] == [] and not got['asStaff']['bandWarn'], got['asStaff']
    # A period covered by confirmed members shows neither the missing-members warning nor Add members.
    assert got['withMembers'] == {
        'catWarn': False, 'catButtons': [], 'catClass': '',
        'bandWarn': False, 'bandButtons': [],
    }, got['withMembers']
    expected_nav = {
        'opened': [{
            'id': 'catalogue-programme_memberships',
            'filters': {'programme_id': ['Residency programme A']},
            'q': '',
            'conditions': {
                'match': 'all',
                'conditions': [
                    {'field': 'starts_on', 'op': 'on_or_before', 'values': [], 'value': '2026-10-09'},
                    {'field': 'ends_on', 'op': 'on_or_after', 'values': [], 'value': '2026-10-05'},
                ],
            },
        }],
        'navigated': ['programmes/programme_memberships'],
        'preset': {'programme_id': 'prog-a', 'starts_on': '2026-10-05', 'ends_on': '2026-10-10'},
    }
    assert got['afterCatClick'] == expected_nav, got['afterCatClick']
    assert got['afterBandClick'] == expected_nav, got['afterBandClick']


def test_academic_calendar_add_members_filters_programme_memberships_table_to_programme_and_period(client_modules):
    """Activating Add members opens dataTable('catalogue-programme_memberships') with queued programme + period
    filters that keep only memberships for that programme overlapping the entry's [starts_on, ends_on) dates."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    filter_fns = cut(source, r'\n(let pendingMembershipPreset = null;.*?function openProgrammeMemberships\(entry\) \{.*?\n\})\n')
    script = DOM_GLOBALS + f"""
globalThis.CSS={{escape:s=>String(s)}};
globalThis.localStorage={{getItem:()=>null,setItem(){{}},removeItem(){{}}}};
globalThis.ResizeObserver=class{{observe(){{}} disconnect(){{}}}};
globalThis.fetch=async()=>({{ok:true,status:200,headers:{{get:()=>'application/json'}},json:async()=>({{views:[],defaults:{{}}}}),text:async()=>'{{}}'}});
Object.defineProperty(N.prototype,'placeholder',{{get(){{return this.attributes.placeholder||'';}},set(v){{this.attributes.placeholder=String(v);}}}});
Object.defineProperty(N.prototype,'value',{{get(){{return this._val??this.attributes.value??'';}},set(v){{this._val=String(v);}}}});
N.prototype.classList={{add(){{}},remove(){{}},toggle(){{}},contains(){{return false;}}}};
N.prototype.querySelectorAll=function(sel){{
  const out=[],cls=sel.startsWith('.')?sel.slice(1):'';
  const walk=n=>{{for(const c of n.children){{if(cls?(c.className||'').split(/\\s+/).includes(cls):c.tagName===sel.toUpperCase())out.push(c);walk(c);}}}};
  walk(this);return out;
}};
N.prototype.querySelector=function(sel){{return this.querySelectorAll(sel)[0]||null;}};
N.prototype.removeAttribute=function(k){{delete this.attributes[k];}};
N.prototype.getBoundingClientRect=()=>({{left:0,top:0,right:100,bottom:20,width:100,height:20}});
N.prototype.focus=()=>{{}};
N.prototype.before=()=>{{}};
N.prototype.remove=()=>{{}};
N.prototype.contains=function(t){{if(t===this)return true;return this.childNodes.some(c=>c.contains?.(t));}};
N.prototype.getRootNode=function(){{return this;}};
globalThis.document.createDocumentFragment=()=>new N('fragment');
const ui=await import({json.dumps((client_modules / 'dom.js').as_uri())});
const dates=await import({json.dumps((client_modules / 'date_picker.js').as_uri())});
const tableMod=await import({json.dumps((client_modules / 'table_view.js').as_uri())});
const {{el,badge,labelOf,dateUnits,formatDate}}=ui;
const {{lastIncludedDate}}=dates;
const {{dataTable,openFiltered,clearTableViews}}=tableMod;
const programmes=[
  {{id:'prog-a',name:'Residency programme A'}},
  {{id:'prog-b',name:'Residency programme B'}},
];
const people=[
  {{id:'p1',display_name:'Trainee One'}},
  {{id:'p2',display_name:'Trainee Two'}},
  {{id:'p3',display_name:'Trainee Three'}},
  {{id:'p4',display_name:'Trainee Four'}},
  {{id:'p5',display_name:'Trainee Five'}},
];
const rows=kind=>kind==='programmes'?programmes:kind==='people'?people:[];
const find=(kind,id)=>rows(kind).find(r=>r.id===id);
const name=(kind,id)=>find(kind,id)?.name||find(kind,id)?.display_name||id;
const navigated=[];
const navigate=target=>navigated.push(target);
""" + filter_fns + r"""
const entry={id:'e1',programme_id:'prog-a',programme_name:'Residency programme A',starts_on:'2026-10-05',ends_on:'2026-10-10'};
const allMemberships=[
  {id:'m-overlap-start',person_id:'p1',programme_id:'prog-a',starts_on:'2026-10-01',ends_on:'2026-10-07',external:false},
  {id:'m-overlap-end',person_id:'p2',programme_id:'prog-a',starts_on:'2026-10-09',ends_on:'2026-10-15',external:false},
  {id:'m-ends-before',person_id:'p3',programme_id:'prog-a',starts_on:'2026-09-01',ends_on:'2026-10-05',external:false},
  {id:'m-starts-after',person_id:'p4',programme_id:'prog-a',starts_on:'2026-10-10',ends_on:'2026-11-01',external:false},
  {id:'m-other-prog',person_id:'p5',programme_id:'prog-b',starts_on:'2026-10-01',ends_on:'2026-11-01',external:false},
];
const buildTable=items=>dataTable({
  id:'catalogue-programme_memberships',
  noun:['programme membership','programme memberships'],
  rows:items,
  rowId:r=>r.id,
  columns:[
    {key:'name',label:'Programme membership',text:r=>name('people',r.person_id)+' · '+name('programmes',r.programme_id),cell:r=>name('people',r.person_id)},
    {key:'c0',label:'Effective',text:r=>`${formatDate(r.starts_on)} – ${formatDate(lastIncludedDate(r.ends_on))}`,cell:r=>dateUnits([formatDate(r.starts_on),'– '+formatDate(lastIncludedDate(r.ends_on))]),
      filter:{kind:'date',parts:[
        {key:'starts_on',label:'From',value:r=>String(r.starts_on||'')},
        {key:'ends_on',label:'Last day',value:r=>String(r.ends_on||'')},
      ]}},
    {key:'c1',label:'Trainee',text:r=>r.external?'External rotator':'Local',facet:r=>r.external?'External rotator':'Local',cell:r=>r.external?badge('External rotator','warn'):'Local'},
    {key:'programme_id',label:'Programme',hidden:true,text:r=>name('programmes',r.programme_id),facet:r=>name('programmes',r.programme_id),options:programmes.map(p=>labelOf(p)),ids:r=>String(r.programme_id),cell:r=>name('programmes',r.programme_id)},
  ],
});

// 1. With mixed memberships across programmes and dates, only prog-a memberships overlapping Oct 5..9 remain.
clearTableViews();
openProgrammeMemberships(entry);
const table1=buildTable(allMemberships);
const matched1=table1.ids();

// 2. When no memberships overlap the entry's programme + period, the filtered table matches 0 rows and offers Clear filters.
clearTableViews();
openProgrammeMemberships(entry);
const table2=buildTable(allMemberships.filter(m=>!m.id.startsWith('m-overlap')));
const matched2=table2.ids();
const emptyText=table2.root.textContent;
console.log(JSON.stringify({navigated,matched1,matched2,hasNoMatching:emptyText.includes('No matching programme memberships'),hasClear:emptyText.includes('Clear filters')}));
"""
    got = node(script)
    assert got['navigated'] == ['programmes/programme_memberships', 'programmes/programme_memberships'], got
    assert got['matched1'] == ['m-overlap-start', 'm-overlap-end'], got
    assert got['matched2'] == [], got
    assert got['hasNoMatching'] and got['hasClear'], got


def test_audit_log_kind_chips_use_shared_badge_palette_only(client_modules):
    """D-100: every audit category in AUDIT_NOUN and AUDIT_ACTION_CATALOGUE maps strictly to the shared badge Tone
    palette (ok, warn, err, info, draft, neutral), renders via badge() with clear text labels and zero off-palette
    hues or duty-* classes in both Audit log and Home Recent changes."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    home_js = (client_modules / 'home.js').read_text(encoding='utf-8')
    words = cut(source, r'\n(const AUDIT_NOUN = .*?\nfunction auditWords\(.*?\n\})\n')
    feed = cut(source, r'\n(function auditFeed\(.*?\n\})\n')
    recent = cut(home_js, r'\n(function recentChanges\(.*?\n\})\n')
    setup = f"""
const {{AUDIT_ACTION_CATALOGUE}}=await import({json.dumps((client_modules/'generated.js').as_uri())});
const {{aOrAn,el,isolate,badge,formatDate,formatTime}}=await import({json.dumps((client_modules/'dom.js').as_uri())});
const {{personRef}}=await import({json.dumps((client_modules/'person_label.js').as_uri())});
document.createDocumentFragment=()=>new N('fragment');
const zone=()=> 'UTC', toLocal=value=>value;
const rovingList=()=>{{}}, iconButton=()=>el('button',{{}});
const auditReference = () => '';
const singularOf=()=>'record', kindLabel=()=>'', find=()=>undefined, plural=(n,one,many)=>`${{n}} ${{n===1?one:many}}`;
const link=(label)=>el('button',{{type:'button'}},label);
"""
    got = node(DOM_GLOBALS + setup + words + feed + recent + r"""
const SHARED_TONES = new Set(['ok', 'warn', 'err', 'info', 'draft', 'neutral']);

const nounOffenders = Object.entries(AUDIT_NOUN)
  .filter(([, entry]) => !SHARED_TONES.has(entry[2]))
  .map(([k, entry]) => [k, entry[2]]);
const catalogueOffenders = Object.entries(AUDIT_ACTION_CATALOGUE)
  .filter(([, meta]) => !SHARED_TONES.has(meta.colour))
  .map(([k, meta]) => [k, meta.colour]);
const fallback = auditWords('unlisted_category.custom_event', 1);

const sampleEvents = [
  {kind:'workspace', action:'workspace.publish', actor_id:'a1', actor_display_name:'Coordinator', created_at:'2028-01-03T09:00:00Z', detail:{}},
  {kind:'shift', action:'shift.create', actor_id:'a1', actor_display_name:'Coordinator', created_at:'2028-01-03T09:05:00Z', detail:{}},
  {kind:'policy', action:'policy.activate', actor_id:'a2', actor_display_name:'Approver', created_at:'2028-01-03T09:10:00Z', detail:{}},
  {kind:'request', action:'request.create', actor_id:'a3', actor_display_name:'Staff 01', created_at:'2028-01-03T09:15:00Z', detail:{}},
  {kind:'swap', action:'swap.offer', actor_id:'a3', actor_display_name:'Staff 01', created_at:'2028-01-03T09:20:00Z', detail:{}},
  {kind:'catalogue', action:'catalogue.update', actor_id:'a4', actor_display_name:'Administrator', created_at:'2028-01-03T09:25:00Z', detail:{}},
  {kind:'role', action:'role.grant', actor_id:'a4', actor_display_name:'Administrator', created_at:'2028-01-03T09:30:00Z', detail:{}},
  {kind:'auth', action:'auth.sign_in', actor_id:'a3', actor_display_name:'Staff 01', created_at:'2028-01-03T09:35:00Z', detail:{}},
  {kind:'command', action:'command.refused', actor_id:'a3', actor_display_name:'Staff 01', created_at:'2028-01-03T09:40:00Z', detail:{}},
  {kind:'unlisted', action:'unlisted.mystery', actor_id:'a4', actor_display_name:'Administrator', created_at:'2028-01-03T09:45:00Z', detail:{}},
];

const history = auditFeed(sampleEvents);
const feedChips = history.children
  .filter(child => child.className === 'audit-row')
  .map(row => {
    const chip = row.children[1];
    return {
      className: chip.className,
      text: chip.textContent,
      ctip: chip.getAttribute('data-ctip'),
    };
  });

const recentCard = recentChanges(
  sampleEvents.slice(0, 6).map(e => ({...e, count: 1})),
  {auditWords},
  'UTC',
  {navigate: () => {}},
);
const recentList = recentCard.children.find(child => child.className === 'ov-changes');
const recentChips = recentList.children.map(li => {
  const chip = li.children[0];
  return {
    className: chip.className,
    text: chip.textContent,
    ctip: chip.getAttribute('data-ctip'),
  };
});

console.log(JSON.stringify({
  nounCount: Object.keys(AUDIT_NOUN).length,
  catalogueCount: Object.keys(AUDIT_ACTION_CATALOGUE).length,
  nounOffenders,
  catalogueOffenders,
  fallback: {chip: fallback.chip, colour: fallback.colour},
  feedChips,
  recentChips,
}));
""")
    shared_tones = {'ok', 'warn', 'err', 'info', 'draft', 'neutral'}
    assert got['nounCount'] >= 20
    assert got['catalogueCount'] >= 100
    assert got['nounOffenders'] == [], got['nounOffenders']
    assert got['catalogueOffenders'] == [], got['catalogueOffenders']
    assert got['fallback'] == {'chip': 'Other', 'colour': 'neutral'}, got['fallback']

    expected_labels = [
        'Rotas', 'Sessions', 'Rules', 'Requests', 'Swaps',
        'Settings', 'Roles', 'Devices', 'Refused changes', 'Other',
    ]
    assert [c['text'] for c in got['feedChips']] == expected_labels
    assert [c['text'] for c in got['recentChips']] == expected_labels[:6]
    for chip in got['feedChips'] + got['recentChips']:
        classes = set(chip['className'].split())
        assert 'badge' in classes and 'audit-kind' in classes, chip
        assert len(classes & shared_tones) == 1, chip
        assert classes <= ({'badge', 'audit-kind', 'truncate'} | shared_tones), chip
        assert 'role-chip' not in classes, chip
        assert not any(c.startswith('duty-') for c in classes), chip
        assert chip['text'] and chip['ctip'] == chip['text'], chip


def test_this_device_row_says_off_switches_plainly_and_never_guesses_the_server_switch(client_modules):
    """Account › Notifications › This device (SKvgw): alerts off for the department or the server are said with no
    button, browser steps or Add to Home Screen on any device and in any browser state; readiness alone decides, so a
    reply without `system_enabled` is never read as off; only while the server cannot send push yet does a computer
    keep its tab-alert choice."""
    got = node(
        "globalThis.document={cookie:'',hidden:false};"
        "globalThis.matchMedia=()=>({matches:false,addEventListener(){}});"
        f"const n=await import({json.dumps((client_modules / 'notifications.js').as_uri())});"
        r"""
const states=['off','on','repair','blocked','unsupported','needs-install'];
const every=(s)=>[...new Set(states.flatMap(state=>[true,false].map(mobile=>n.deviceRowKind(s,state,mobile))))];
const k=(s,state,mobile=false)=>n.deviceRowKind(s,state,mobile);
console.log(JSON.stringify({
  departmentOff:every({readiness:'disabled_by_department',enabled:false,system_enabled:false}),
  departmentOffServerOn:every({readiness:'disabled_by_department',enabled:false,system_enabled:true}),
  serverOff:every({readiness:'disabled_by_system',enabled:true,system_enabled:false}),
  serverOffOlderReply:every({readiness:'disabled_by_system',enabled:true}),
  notConfigured:{desktop:k({readiness:'not_configured'},'off'),phone:k({readiness:'not_configured'},'off',true),
    install:k({readiness:'not_configured'},'needs-install',true),blocked:k({readiness:'not_configured'},'blocked'),
    phoneBlocked:k({readiness:'not_configured'},'blocked',true)},
  noStatus:{desktop:k(null,'off'),phone:k(null,'off',true),install:k(null,'needs-install',true)},
  readyOlderReply:{desktop:k({readiness:'ready',enabled:true},'off'),install:k({readiness:'ready'},'needs-install',true),
    on:k({readiness:'ready'},'on'),repair:k({readiness:'ready'},'repair')}}));""")
    assert got['departmentOff'] == got['departmentOffServerOn'] == ['department-off']
    assert got['serverOff'] == got['serverOffOlderReply'] == ['server-off']
    assert got['notConfigured'] == {'desktop': 'tab', 'phone': 'unavailable', 'install': 'unavailable', 'blocked': 'blocked',
                                    'phoneBlocked': 'unavailable'}
    assert got['noStatus'] == {'desktop': 'unavailable', 'phone': 'unavailable', 'install': 'unavailable'}
    assert got['readyOlderReply'] == {'desktop': 'off', 'install': 'install', 'on': 'on', 'repair': 'repair'}


def test_autoschedule_setup_redraw_keeps_priorities_and_search_time_connected_without_blurring(client_modules):
    """Redrawing the Auto-schedule setup step (e.g. when opening the panel reloads /api/jobs) keeps persistent
    setup controls (Search time in priorities, fill fields, footer buttons) connected in place rather than calling
    body.replaceChildren(...), which detaches the focused input and drops focus to document.body."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    draw_block = cut(
        source,
        r"\n\s*((?:const syncChildren = .*?\n\s*)?function drawStep\(\) \{.*?\n\s*\})\n\s*if \(sk\.parentNode === target\)",
    )
    got = node(r"""
class FakeNode {
  constructor(tag) { this.tag = tag; this.parentNode = null; this.childNodes = []; this.dataset = {}; this.attrs = {}; this.textContent = ''; this.hidden = false; this.detaches = 0; }
  get childElementCount() { return this.childNodes.length; }
  get firstChild() { return this.childNodes[0] || null; }
  contains(node) { if (node === this) return true; return this.childNodes.some(c => c instanceof FakeNode && c.contains(node)); }
  remove() {
    if (!this.parentNode) return;
    const p = this.parentNode, i = p.childNodes.indexOf(this);
    if (i >= 0) p.childNodes.splice(i, 1);
    this.parentNode = null;
    this.detaches++;
    if (this.contains(document.activeElement)) document.activeElement = document.body;
  }
  insertBefore(node, ref) {
    if (typeof node === 'string') return;
    if (node.parentNode) node.remove();
    const i = ref ? this.childNodes.indexOf(ref) : -1;
    if (i >= 0) this.childNodes.splice(i, 0, node); else this.childNodes.push(node);
    node.parentNode = this;
  }
  append(...nodes) { for (const n of nodes) this.insertBefore(n, null); }
  replaceChildren(...nodes) {
    const incoming = nodes.filter(n => n instanceof FakeNode);
    for (const n of incoming) if (n.parentNode) n.remove();
    for (const old of [...this.childNodes]) old.remove();
    for (const n of incoming) this.insertBefore(n, null);
  }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  addEventListener() {}
  querySelector() { return null; }
}
const document = { body: new FakeNode('body'), activeElement: null };
document.activeElement = document.body;
const el = (tag, _attrs, ...children) => { const n = new FakeNode(tag); n.append(...children); return n; };
const button = (label) => el('button', {}, label);
const icon = () => el('svg');
const skeleton = () => el('div');
const body = new FakeNode('div'), foot = new FakeNode('div'), feedback = new FakeNode('div'), history = new FakeNode('div');
const fill = new FakeNode('div'), priorities = new FakeNode('div'), minutesInput = new FakeNode('input');
priorities.append(minutesInput);
const validate = new FakeNode('button'), runWhy = new FakeNode('span'), run = new FakeNode('button');
const setupNotes = [new FakeNode('p')];
const target = { hidden: false };
const state = { step: 1, editing: false, pickGroup: false, scopeError: '', starting: '' };
const st = () => state;
let known = true, active = false, review = null, continuation = null, shortfall = null, editable = true, cpSat = true;
let staleNote = '', staleChanges = null;
const recorded = null, paintPresets = () => {}, fillSummary = () => ['4 - 10 Oct 2026'], presetName = () => 'Default';
const showRun = () => {}, syncRun = () => {}, syncValidate = () => {}, changeCount = () => 0;
""" + draw_block + r"""
drawStep();
document.activeElement = minutesInput;
const beforeDetaches = priorities.detaches, beforeRunDetaches = run.detaches;
drawStep();
const afterIdle = { focused: document.activeElement === minutesInput, prioritiesDetaches: priorities.detaches - beforeDetaches, runDetaches: run.detaches - beforeRunDetaches };
state.editing = true;
drawStep();
const afterOpenFill = { focused: document.activeElement === minutesInput, prioritiesDetaches: priorities.detaches - beforeDetaches, fillMounted: fill.parentNode === body };
staleNote = 'Rota changed';
drawStep();
staleNote = '';
drawStep();
const afterStale = { focused: document.activeElement === minutesInput, prioritiesDetaches: priorities.detaches - beforeDetaches, fillDetaches: fill.detaches };
console.log(JSON.stringify({ afterIdle, afterOpenFill, afterStale }));
""")
    assert got['afterIdle'] == {'focused': True, 'prioritiesDetaches': 0, 'runDetaches': 0}, got
    assert got['afterOpenFill'] == {'focused': True, 'prioritiesDetaches': 0, 'fillMounted': True}, got
    assert got['afterStale'] == {'focused': True, 'prioritiesDetaches': 0, 'fillDetaches': 0}, got


def test_autocheck_settle_reschedules_only_when_its_own_redraw_was_held_and_never_loops_on_failure(client_modules):
    """autoCheck settle() checks transientRead(drawFailure?.cause) first and only reschedules the 1.5s retry when
    its own redraw serial was held; a failed draw after an earlier held draw (with stale refreshSkipped=true) must
    set redrawOwed=true and never enter a 1.5s retry loop against a failing server."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    show_block = cut(
        source,
        r"\n\s*(const settled = renderSerial;\n\s*const show = \(\) => \{.*?\n\s*\};)\n\s*show\(\);",
    )
    got = node(r"""
async function run(mode) {
  const me = true, w = { id: 'w1' }, jobId = 'j1';
  const checkViewDraft = () => 'w1';
  const document = { querySelector: () => null };
  const checkBusy = () => false;
  const timers = [];
  let checkSettleTimer = 0;
  const window = {
    clearTimeout() {},
    setTimeout(_fn, ms) { timers.push(ms); return timers.length; },
  };
  let renderSerial = 10, renderedSerial = 10, heldRenderSerial = 7;
  let redrawOwed = false, refreshFailed = false, refreshSkipped = true, drawFailure = null;
  const adopted = [];
  const adoptCheckActivity = id => adopted.push(id);
  const transientRead = c => c === 'transient';
  const redraw = async () => {
    const s = ++renderSerial;
    if (mode === 'heldOwn') {
      heldRenderSerial = s;
    } else if (mode === 'failedAfterEarlierHold') {
      refreshFailed = true;
      drawFailure = { cause: 'transient' };
    } else if (mode === 'fatalAfterEarlierHold') {
      refreshFailed = true;
      drawFailure = { cause: 'fatal' };
    } else if (mode === 'settled') {
      renderedSerial = s;
      refreshFailed = false;
    }
  };
""" + show_block + r"""
  show();
  await Promise.resolve();
  await Promise.resolve();
  return { timers, redrawOwed, adopted };
}
console.log(JSON.stringify({
  heldOwn: await run('heldOwn'),
  failedAfterEarlierHold: await run('failedAfterEarlierHold'),
  fatalAfterEarlierHold: await run('fatalAfterEarlierHold'),
  settled: await run('settled'),
}));
""")
    assert got == {
        'heldOwn': {'timers': [1500], 'redrawOwed': False, 'adopted': []},
        'failedAfterEarlierHold': {'timers': [], 'redrawOwed': True, 'adopted': []},
        'fatalAfterEarlierHold': {'timers': [], 'redrawOwed': False, 'adopted': []},
        'settled': {'timers': [], 'redrawOwed': False, 'adopted': ['j1']},
    }, got


def test_linked_hold_explains_the_saved_round_in_both_views(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    linked = cut(source, r'\n(const LINKED_STEP_RESULT = .*?;\nconst sequenceStepResult = .*?;)\n')
    panel = cut(source, r'else (if \(latestRead && sequenceStepResult\(latestRead\)\) \{.*?\}\s*)else if \(latestRead\)')
    details = cut(source, r'else (if \(sequenceStepResult\(result\).*?)\s*else if \(reviewable\)')
    module = json.dumps((client_modules / 'autoschedule_result.js').as_uri())
    got = node(DOM_GLOBALS + f"const {{outcome,allocationQualityHeld,allocationQualityMessage}}=await import({module});"
               + linked + r"""
const name=()=> 'Room A', button=label=>label, formButton=button, solverReceipt=()=>null;
function views(quality){
  const r={validation:{valid:true},allocation_quality:[]},result={status:'succeeded',sequence_bound:true,result:r,
    reconciliation:{status:'allocation_quality_held',allocation_quality:[quality]}};
  const latestRead=result,feedback=new N('div'),body=new N('div'),sub={},w={},st=()=>({step:3});
  let latestRun,staleNote;
""" + panel + '\n' + details + r"""
  return [feedback.textContent,body.textContent];
}
const held={policy_name:'Allocation order',scope:'allocation_round',metric:'allocation_places',
  decision:'over_limit',apply_max_deficit:1,worst_deficit:2,
  worst_row:{rank:10,week_start:'2026-10-05',location_id:'room',available:3,filled:1}};
console.log(JSON.stringify([views(held),views({...held,decision:'missing_measurement',worst_row:null,worst_deficit:null})]));
""")
    held, missing = got
    for text in held:
        assert 'rank 10' in text and 'Room A' in text and 'week of 5 Oct 2026' in text
        assert '1 of 3' in text and 'deficit 2, limit 1' in text and 'exceeds' in text
    for text in missing:
        assert 'could not be checked' in text and 'limit of 1' in text and 'deficit 0' not in text
    assert 'View run details' in held[0]


def test_the_hand_is_on_a_button_drawn_anew_under_a_resting_mouse(client_modules):
    """The browser says :hover of the new button only later; where the mouse rests and what holds the focus is known."""
    seen = node(DOM_GLOBALS + f"""
const heard={{}};document.addEventListener=(name,run)=>{{(heard[name]||=[]).push(run);}};
const {{enhanceTooltips,underHand}}=await import({json.dumps((client_modules/'dom.js').as_uri())});""" + """
const old=new N('button'),drawn=new N('button'),other=new N('button');for(const n of [old,drawn,other])n.contains=x=>x===n;
let at=old;document.elementFromPoint=(x,y)=>x===5&&y===6?at:other;document.activeElement=null;enhanceTooltips();
const move=(x,y,pointerType='mouse')=>heard.pointermove.forEach(run=>run({pointerType,clientX:x,clientY:y}));
const hand=()=>[old,drawn,other].map(underHand);
const none=hand();move(5,6);const rests=hand();at=drawn;const redrawn=hand();move(9,9);const left=hand();
move(5,6,'touch');document.activeElement=drawn;const focused=hand();
console.log(JSON.stringify({none,rests,redrawn,left,focused}));""")
    assert seen == {'none': [False] * 3, 'rests': [True, False, False], 'redrawn': [False, True, False],
                    'left': [False, False, True], 'focused': [False, True, False]}


# The Auto-schedule button and its panel, with the clock in the test's hand. `opensItself`: the panel's own read finds a
# run going. `press`: mouse and keyboard alike, a click. `there`: the pointer or the focus is on the button. `early`: a
# press while the whole rota is still loading.
AUTO_PANEL = """
let now=10_000;Object.defineProperty(globalThis,'performance',{value:{now:()=>now},configurable:true});
const schedulingSettings={open:false,seen:null},st=()=>schedulingSettings,target={hidden:true},side=target,closePanel=()=>{};
let there=false,touch=false;const underHand=button=>button===auto&&there;globalThis.matchMedia=query=>({matches:query==='(hover:none)'&&touch});
const focused=[],auto={expanded:'false',setAttribute:(_,value)=>{auto.expanded=value;},click:()=>press()};
globalThis.document={querySelector:selector=>selector==='.auto-button'?auto
  :selector.startsWith('#auto-panel')&&!side.hidden?{focus:()=>focused.push('panel')}:null};
const press=()=>pressAuto(auto,side);
const opensItself=()=>{const liveRunning={id:'run'};%s};
const early=()=>{const open=!schedulingSettings.open;return ()=>repeatAutoPress(open);};
const state=()=>[side.hidden?'closed':'open',schedulingSettings.open,auto.expanded];
%s
const said=(()=>{%s})();
console.log(JSON.stringify(said));
"""


@pytest.mark.parametrize('steps,shown', [
    # Pointer or focus was on the button already when the panel opened by itself: the press was meant to open it.
    ('there=true;opensItself();now+=300;press();return [state()]', [['open', True, 'true']]),
    ('touch=true;opensItself();now+=300;press();return [state()]', [['open', True, 'true']]),
    ('there=true;opensItself();now+=300;press();now+=300;press();return [state()]', [['closed', False, 'false']]),
    # Someone who comes to the button afterwards sees the open panel, and closes it at once.
    ('opensItself();there=true;now+=50;press();return [state()]', [['closed', False, 'false']]),
    ('there=true;opensItself();now+=1000;press();return [state()]', [['closed', False, 'false']]),
    ('there=true;press();now+=300;const first=state();press();return [first,state()]', [['open', True, 'true'], ['closed', False, 'false']]),
    # The press waited for the whole rota and the panel opened by itself meanwhile, however long ago.
    ('const repeat=early();opensItself();now+=30_000;repeat();return [state(),focused]', [['open', True, 'true'], ['panel']]),
    ('const repeat=early();now+=30_000;repeat();return [state()]', [['open', True, 'true']]),
    ('press();now+=5_000;const repeat=early();repeat();return [state()]', [['closed', False, 'false']]),
], ids=['about to press', 'touch', 'pressed again', 'came afterwards', 'there for a while', 'opened by a press',
        'repeated, opened itself', 'repeated, still closed', 'repeated, meant to close'])
def test_a_press_of_auto_schedule_does_what_the_person_meant(client_modules, steps, shown):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    opens_itself = cut(source, r"\n +(if \(liveRunning && target\.hidden && closePanel.*?\n +\})\n")
    rules = '\n'.join((cut(source, r'\n(let autoOpenedUnder = [^\n]*;\nconst autoOpensItself = .*?\};)\n'),
                       cut(source, r'\n(function pressAuto\(.*?\n\})\n'), cut(source, r'\n(function repeatAutoPress\(.*?\n\})\n')))
    assert node(AUTO_PANEL % (opens_itself, rules, steps)) == shown
