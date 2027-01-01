"""The day numbers of Year and of the week beside a day (GET /api/schedule/days) name no draft, so nothing else drops
them: they are read again after every change to a draft and after its check, never drawn from before it."""
import json
import re

import pytest

from tests.test_client_app_fragments import cut, node
from tests.test_client_draft_edit_lifecycle import NO_PAGE, SAVE_FUNCTIONS, SAVE_HARNESS, app_fn, modules

DAYS = r"""
const YEAR='/api/schedule/days?start=2026-01-01&end=2027-01-01',WEEK='/api/schedule/days?start=2026-10-04&end=2026-10-11',
  PUBLISHED='start=2026-10-04&end=2026-10-11';
const numbers=()=>[YEAR,WEEK].filter(path=>scheduleCache.windows.has(path)).length;
const holdNumbers=()=>{for(const path of [YEAR,WEEK,PUBLISHED])scheduleCache.windows.set(path,Promise.resolve({}));};
"""


def forget(source):
    """The one place that drops them; '' in a client that has none, which then fails for the numbers it keeps."""
    found = re.search(r'\n(const forgetDayNumbers = .*?\};)\n', source, re.S)
    return found[1] + '\n' if found else ''


@pytest.fixture
def source(client_modules):
    return (client_modules / 'app.js').read_text(encoding='utf-8')


def test_every_change_to_a_draft_drops_the_day_numbers(client_modules, source):
    got = node(NO_PAGE + modules(client_modules, ('edit_delta.js', 'applyEditDelta,applyCommittedShiftRows,exactEditDelta,applyDecision'),
                                 ('planner_logic.js', 'touchesDay'), ('api.js', 'ApiError,serverChecking,transientRead,forgetInflight'),
                                 ('rule_check_api.js', 'footerCheck,CHECK_RESULTS_FOCUS,CHECK_RESULTS_LOADING,CHECK_RESULTS_FAILED'))
               + SAVE_HARNESS + forget(source) + ''.join(app_fn(source, name) for name in SAVE_FUNCTIONS)
               + cut(source, r'\n(const forgetSchedule = .*?\n\};)\n') + DAYS + r"""
let publishedCache=null,scheduleEpoch=0;
READ_ONLY_COMMANDS.add('workspace.preview');
const delta={...EXACT,current_fingerprint:'fp5'},out={};
// The listener's own rule: what cannot be patched into the held copy forgets the whole schedule.
const saved=(name,reply,kind,held={rowRev:4,heldRev:4,windowRev:4,knownRev:5})=>{
  view=name==='publication'?'home':'schedule';  // on the Schedule a publication also changes the address: not this test's
  setup(held);holdNumbers();const patched=patchDraft(reply,kind);if(!patched)forgetSchedule();
  out[name]=[patched,numbers(),scheduleCache.windows.has(PUBLISHED)];};
saved('edit',receipt(PENDING,delta),'shift.update');
saved('checkedEdit',receipt(CHECKED,delta),'shift.update');
saved('withoutDelta',receipt(PENDING),'shift.update');
saved('undo',receipt(PENDING,delta),'workspace.undo');
saved('redo',receipt(PENDING,delta),'workspace.redo');
saved('apply',receipt(PENDING,delta),'generation.apply');
saved('colleague',receipt(PENDING,delta),'');
saved('behind',receipt(PENDING,delta),'shift.update',{rowRev:6,heldRev:4,windowRev:4,knownRev:6});
saved('absence',{record:{id:'a1'}},'availability.create');
saved('publication',{workspace:{id:'w1',revision:5,...range},publication_id:'p1'},'workspace.publish');
// Neither a read nor a job command changes a number.
saved('read',receipt(PENDING),'workspace.preview');
saved('job',receipt(PENDING),'job.cancel');
console.log(JSON.stringify(out));
""")
    patched, whole, kept = [True, 0, True], [False, 0, False], [True, 2, True]
    assert got == {**dict.fromkeys(('edit', 'checkedEdit', 'withoutDelta', 'undo', 'redo', 'apply', 'colleague', 'behind'), patched),
                   'absence': whole, 'publication': whole, 'read': kept, 'job': kept}


def test_a_finished_check_drops_the_day_numbers_unless_a_newer_edit_is_held(client_modules, source):
    got = node(modules(client_modules, ('api.js', 'forgetInflight')) + r"""
const scheduleCache={drafts:new Map(),windows:new Map()},plannerMemo=null,me={id:'u1'};
let autoCheckKey='',autoChecking=false,checkExplicit=false,checkStarted=0,checkStop=null,checkCancelled='',checkUnstarted='',
  checkSync=false,checkJob=null,checkDueTimer=0,checkSettleTimer=0,renderSerial=1,renderedSerial=1,redrawOwed=false,
  refreshFailed=false,heldRenderSerial=0,drawFailure=null,checkLost='',viewed='w1',patches=true;
const checkEndWaits=()=>false,manualRequests=new Map(),checksEnded=new Set(),checkGone='',checkTaken=new Set(),checkOwed=new Map(),checkSettled=new Map(),
  fixCache=new Map(),saveCheckClock={since:()=>0,clear:()=>{}},drawnDrafts=new Map(),
  serverChecking=()=>true,workersKnown=()=>true,probeWorkers=()=>{},reprobeWorkers=()=>Promise.resolve(),
  ownSavingNow=()=>false,keepCheckRow=()=>{},forgetReads=()=>{},inputsMoved=()=>false,forgetWholeRead=()=>{},
  applyCheckDelta=held=>patches?held:null,checkViewDraft=()=>viewed,readAfresh=()=>{},adoptCheckActivity=()=>{},checkBusy=()=>false,
  sayChecked=()=>Promise.resolve(),sayCheckEnded=()=>true,checkOfShown=()=>'current',loadNavBadges=()=>Promise.resolve(),
  checkStoppable=()=>{},say=()=>{},reportError=e=>{throw e;},sessionChanged=()=>false,transientRead=()=>false,
  redraw=()=>Promise.resolve(),forgetSchedule=()=>scheduleCache.windows.clear();
globalThis.window={clearTimeout(){},setTimeout(){return 0;}};globalThis.document={querySelector:()=>null};
let finish;const runCheck=()=>new Promise(done=>{finish=done;});
""" + forget(source) + DAYS + app_fn(source, 'autoCheck') + r"""
const check=async(heldRevision,shown,delta)=>{
  viewed=shown;patches=delta;autoCheckKey='';autoChecking=false;checkJob=null;
  const workspace={id:'w1',revision:4,status:'draft',validation:{scope:'command_changes'}};
  scheduleCache.drafts.set('w1',{workspace:{...workspace,revision:heldRevision},shifts:[]});holdNumbers();
  autoCheck({workspace,current_fingerprint:'fp4'});finish({id:'j'+heldRevision,delta:{revision:4}});
  await new Promise(done=>setImmediate(done));return numbers();};
console.log(JSON.stringify([await check(4,'w1',true),await check(4,'w1',false),await check(4,'',false),await check(5,'w1',true)]));
""")
    # Taken into the held copy, read whole, another page open; and a check of a revision already left behind.
    assert got == [0, 0, 0, 2]


# The page's own reader of the day numbers over the real api layer; each answer waits until it is given.
READER = r"""
globalThis.document={cookie:'rota_csrf=one'};globalThis.window=Object.assign(new EventTarget(),{setTimeout,clearTimeout});
const ended=[],asked=[];window.addEventListener('session-expired',e=>ended.push(e.detail.code));
globalThis.fetch=path=>path==='/api/me'?Promise.resolve(new Response('{}',{headers:{'X-Session-Id':'one'}})):new Promise(done=>asked.push(done));
await api.request('/api/me');
const get=api.get,forgetInflight=api.forgetInflight,scheduleCache={windows:new Map()},memo=true;
const answer=(who,status=200)=>new Response(JSON.stringify(status===200?{who}:{error:{code:'SESSION_EXPIRED',message:'Sign in again'}}),{status});
"""


def reader(client_modules, source):
    return (f"const api=await import({json.dumps((client_modules / 'api.js').as_uri())});" + READER + DAYS + forget(source)
            + cut(source, r'\n\s*(const summaries = .*?return r; \};)\n') + '\n')


def test_numbers_dropped_while_their_read_is_on_its_way_are_asked_anew(client_modules, source):
    """A colleague's edit drawn from memory sends nothing itself: the next draw must not join the read begun before it."""
    got = node(reader(client_modules, source) + r"""
const before=summaries(YEAR);forgetDayNumbers();const after=summaries(YEAR),count=asked.length;
asked[1]?.(answer('new'));asked[0](answer('old'));
console.log(JSON.stringify([count,(await before).who,(await after).who,(await summaries(YEAR)).who]));
""")
    assert got == [2, 'old', 'new', 'new']


@pytest.mark.parametrize('case', ['ended', 'changed'])
def test_the_week_beside_a_day_hides_no_ended_session_and_never_answers_the_next_account(client_modules, source, case):
    week = cut(source, r"\n\s*const weekDays = [^\n]*? \? ([^\n]*) : null;\n")
    got = node(reader(client_modules, source) + f"const weekPath=WEEK,week=()=>{week};const changed={json.dumps(case == 'changed')};" + r"""
const first=week();
if(changed)api.clearSessionState();
asked[0](changed?answer('one'):answer('',401));
const before=await first,next=week();asked[1]?.(answer('two'));
console.log(JSON.stringify({before,ended,next:await next,asked:asked.length}));
""")
    # The api layer says a session ended whoever catches the read; the account before never resolves after the change.
    assert got == {'before': None, 'ended': ['SESSION_EXPIRED'] if case == 'ended' else [], 'next': {'who': 'two'}, 'asked': 2}
