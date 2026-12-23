"""Who may still see a page (app.ts paths `holds`, followAccess) and what ends with a visit (rota_visit.ts), in Node."""
import json
import re
import subprocess

import pytest

from .test_client_app_fragments import cut, live_state


def node(client_modules, body):
    script = f"const at=n=>import({json.dumps(client_modules.as_uri())}+'/'+n);{body}"
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def access_rule(client_modules):
    """The compiled access rule over the compiled page list. The caller gives `me`, `view`, `routeParts`, what is on
    screen (`sourcePublication`, `showsDraft`, `routeQuery`, `schedSubPage`), where the published rota is (`publishedHash`,
    `writeAddress`) and what a loss does (`startAgain`, `drawForRoles`, `startAsAnother`)."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    url = client_modules.as_uri()
    return (f"const {{CAPABILITY,hasAccess,PUBLICATION_READERS}}=await import('{url}/dom.js'),{{PAGE_TABS,withoutPrototype}}=await import('{url}/routes.js'),"
            f"{{TERMS}}=await import('{url}/terms.js'),{{holdsChanges}}=await import('{url}/published_changes.js');"
            + cut(source, r'\n(const SECTION_PERMISSION = .*?;)\n') + '\n' + cut(source, r'\n(const paths = .*?\n\}\);)\n') + '\n'
            + cut(source, r'\n(const PANEL_HOLDS = .*?;)\n') + '\n' + cut(source, r"\n(const NO_ROTA_ACCESS = .*?;)\n") + '\n'
            + cut(source, r'\n(function followAccess\(now\) \{.*?\n\})\n') + '\n')


def test_every_page_says_what_lets_a_reader_see_other_people(client_modules):
    """A new page without `holds` does not compile; one that says "nothing" is named here, after a look at what it shows."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    pages = cut(source, r'\n(const paths = .*?\n\}\);)\n')
    keys = re.findall(r"^    (\w+): \{", pages, re.M)
    assert len(keys) == 12 and re.findall(r"^    (\w+): \{ title: [^,]*, holds: \(\) => ", pages, re.M) == keys
    assert re.findall(r"^    (\w+): \{ title: [^,]*, holds: \(\) => \[\],", pages, re.M) == ['inbox', 'feedback']


AGAIN, CLOSE, DRAW, STAY = 'again', 'close', 'draw', 'stay'  # DRAW: drawn for the roles left, what is open stays
C, A, L, U, D, K, S = 'coordinator', 'approver', 'programme_lead', 'auditor', 'admin', 'credentialer', 'staff'
CASES = [
    # The published rota stays for every role that reads the team's; a draft needs its own.
    ('schedule/week', [S, C], [S], AGAIN), ('schedule/week', [C], [U], CLOSE), ('schedule/week', [C], [D], CLOSE),
    ('schedule/week', [C, A], [C], DRAW), ('schedule/week', [C, A], [A], CLOSE), ('schedule/draft', [C], [U], AGAIN),
    ('schedule/draft', [C, A], [A], AGAIN), ('schedule/draft', [S, C], [S], AGAIN), ('schedule/issues', [S, C], [S], AGAIN), ('schedule/draft', [C, A], [C], DRAW), ('schedule/old', [C], [D], AGAIN),
    # An auditor never reads other people's requests; a programme lead alone reads fewer.
    ('requests', [C], [U], AGAIN), ('requests', [C, L], [L], AGAIN), ('requests', [C, A], [A], CLOSE), ('requests', [S, C], [S], AGAIN),
    ('home', [S, C], [S], AGAIN), ('home', [C, U], [U], AGAIN), ('home', [S, C], [C], DRAW),
    ('people', [S, C], [S], AGAIN), ('people', [C], [U], CLOSE), ('people', [C], [K], AGAIN),
    ('programmes', [C, L], [L], AGAIN), ('programmes', [D, L], [D], AGAIN), ('programmes', [D, C], [D], CLOSE),
    ('insights/fairness', [S, C], [S], AGAIN), ('insights/fairness', [C], [U], CLOSE), ('insights/exports', [S, C], [S], AGAIN),
    ('rules', [C], [S], AGAIN), ('configuration', [D], [S], AGAIN), ('configuration', [D, C], [C], DRAW),
    ('access/people', [D, U], [U], AGAIN), ('access/routes', [C], [U], CLOSE), ('access/routes', [S, C], [S], AGAIN),
    ('system/audit', [S, U], [S], AGAIN), ('system/imports', [C, U], [U], AGAIN), ('system/audit', [C, U], [U], CLOSE),
    ('inbox', [S, C], [S], CLOSE), ('feedback', [S, C], [S], CLOSE), ('people', [S], [S, C], STAY), ('people', [C], [C], STAY),
]


def test_a_page_goes_only_with_the_last_role_that_showed_it(client_modules):
    got = node(client_modules, access_rule(client_modules) + r"""
let me,view,routeParts,routeQuery,sourcePublication,showsDraft,did;const planDay='2026-10-06',moved=[];
const schedSubPage=()=>routeParts[0]==='issues',publishedHash=day=>'published '+day,writeAddress=to=>moved.push([view,...routeParts,...me.roles,to].join(' '));
const startAgain=()=>{did='again';},drawForRoles=(roles,keeps)=>{if(roles.join()!==me.now)throw new Error('not the roles left');did=keeps?'close':'draw';},startAsAnother=()=>{did='another';};
const out=[];
for(const [address,had,has] of """ + json.dumps([c[:3] for c in CASES]) + r"""){
  [view,...routeParts]=address.split('/');showsDraft=['draft','issues'].includes(routeParts[0]);routeQuery=new URLSearchParams(routeParts[0]==='draft'?{edit:'w1'}:{edit:'none'});sourcePublication=routeParts[0]==='old'?'v1':'';
  me={roles:had,now:has.join(),department:{id:'a'}};did='stay';const started=followAccess({roles:has,department_id:'a'});
  out.push(started===(did!=='stay')?did:'wrong answer: '+did);}
me={roles:['coordinator'],department:{id:'a'}};view='inbox';did='stay';
out.push([followAccess({roles:['coordinator'],department_id:'b'}),did],[followAccess({roles:['coordinator'],department:{id:'b'}}),did]);
me=null;out.push(followAccess({roles:[],department_id:'b'}),moved);
console.log(JSON.stringify(out));process.exit(0);""")
    assert [(*c[:3], r) for c, r in zip(CASES, got)] == CASES
    assert got[len(CASES):] == [[True, 'another'], [True, 'another'], False, [
        # Who cannot plan leaves the address of a draft or its Fix list for the published schedule; an auditor stays on it.
        'schedule draft staff coordinator published 2026-10-06', 'schedule issues staff coordinator published 2026-10-06']]


@pytest.mark.parametrize('end', ['clearSessionState()', 'endRotaVisit()'])
def test_the_visit_ends_with_the_session_or_the_version(client_modules, end):
    assert node(client_modules, r"""
const {rotaVisit,endRotaVisit}=await at('rota_visit.js'),{clearSessionState}=await at('api.js');
globalThis.window={clearTimeout(){},dispatchEvent(){},addEventListener(){}};globalThis.sessionStorage={getItem(){},setItem(){},removeItem(){}};
const was=rotaVisit();let heard=0;was.addEventListener('abort',()=>heard++);""" + end + """;
console.log(JSON.stringify([was.aborted,heard,rotaVisit().aborted]));process.exit(0);""") == [True, 1, False]


def test_a_change_list_read_for_the_last_session_is_never_kept(client_modules):
    """The list is asked for, the session ends, the reply lands: nothing is drawn, and the next one reads its own."""
    got = node(client_modules, r"""
const waiting=[];let reads=0;
globalThis.fetch=path=>{reads++;return new Promise(ok=>waiting.push(()=>ok(new Response(JSON.stringify({workspace:null,
  changes:[{id:'c1',status:'draft',kind:'cancel',shift_id:'s1'}],urgent_route:{active:false,approver_count:0}}),{status:200,headers:{'Content-Type':'application/json'}}))));};
const m=await at('published_changes.js'),{clearSessionState}=await at('api.js');
globalThis.window={clearTimeout(){},setTimeout,dispatchEvent(){},addEventListener(){},removeEventListener(){}};
globalThis.sessionStorage={getItem(){},setItem(){},removeItem(){}};globalThis.document={cookie:'',addEventListener(){}};
const settle=async()=>{for(let i=0;i<30;i++)await new Promise(r=>setImmediate(r));};
let drawn=0;m.loadChanges(['pub'],()=>drawn++);await settle();
clearSessionState();waiting.splice(0).forEach(f=>f());await settle();
const row=[{shift_id:'s1',status:'gap'}],stale=m.stagedCoverage({coverage:row}).coverage[0].status,late=drawn,held=m.holdsChanges();
m.loadChanges(['pub'],()=>drawn++);await settle();waiting.splice(0).forEach(f=>f());await settle();
console.log(JSON.stringify({late,stale,held,drawn,reads,holds:m.holdsChanges(),now:m.stagedCoverage({coverage:row}).coverage[0].status}));process.exit(0);""")
    assert (got['late'], got['stale'], got['held']) == (0, 'gap', False)
    assert (got['drawn'], got['reads'], got['holds'], got['now']) == (1, 2, True, 'cancelled')


def test_an_opening_submit_or_publish_ends_when_what_is_open_closes(client_modules):
    """A role is lost and the page stays: a step still reading its rota never opens its dialog afterwards, and what is
    pressed next never joins its read. An export of the published rota stays open."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    got = node(client_modules, cut(source, r'\n(const dropSteps = \(\) => \{.*?\n?\};)') + '\n'
               + cut(source, r'\n(function drawForRoles\(roles, keeps\) \{.*?\n\})\n') + r"""
const log=[],reviewRuns=new Map([['schedule|w1','submit']]),stepReads=new Map([['w1',Promise.resolve()]]);
const dropRun=(runs,key)=>{runs.delete(key);log.push('dropped '+key);},forgetWholeRead=id=>log.push('forgot '+id);
const exported={querySelector:()=>({})},form={querySelector:()=>null},exportServerState={rota:{draft:false}};
const document={querySelector:()=>null,querySelectorAll:q=>q.startsWith('dialog')?[exported,form]:[]};
const dockDirty=()=>false,dockKey=()=>'',ownSavingNow=()=>false,typedWords=()=>[],dropHoverCard=()=>{},closePopover=()=>{},closeDock=()=>{};
const closeDialog=d=>log.push(d===form?'form closed':'export closed'),showTyped=()=>{},ACCESS_CHANGED='';
let me={roles:['coordinator','auditor']},renderSerial=0,drops=0;const applyDriftInputs=()=>{},forgetReads=()=>{},forgetSchedule=()=>{},forgetDraftFixes=()=>{},workspaceId='',tellSave=()=>{},toastsNow=()=>[],wordsOnly=()=>{},setEarlier=()=>{},startForRoles=()=>log.push('drawn for '+me.roles),clearOfflineDuties=()=>{};
drawForRoles(['auditor'],()=>true);console.log(JSON.stringify([log,reviewRuns.size,stepReads.size]));process.exit(0);""")
    assert got == [['dropped schedule|w1', 'forgot w1', 'form closed', 'drawn for auditor'], 0, 0]


SAVED, REFUSED, UNKNOWN = ('The change you were saving was saved.', 'The change you were saving was not saved.',
                           'It is not known whether the change you were saving was saved. Check the page.')


@pytest.mark.parametrize('before, after, said', [
    # The page stays: only an answer nobody else has said, and nothing to press that is no longer theirs.
    ('', "fail('No permission');", ['No permission']), ('', "fail('No permission');toast('No permission');", []),
    ('', "saved();fail('A later one');", [SAVED]), ('', "saved();toast('Session saved.');", []),
    ('', "saved({kind:'generation.apply'});", [REFUSED]), ('', "fail('Lost','SAVE_UNCONFIRMED');", [UNKNOWN]),
    # The app starts again: how the save ended, once the new page stands.
    ('again=true;', 'outlived(SAVE_OUTCOME.refused);', ['drawn', REFUSED]), ('again=true;', 'outlived(SAVE_OUTCOME.saved);', ['drawn', SAVED]),
    ('again=true;', 'outlived(SESSION_CHANGED_MESSAGE);', ['drawn', UNKNOWN]), ('again=true;merging={way:{}};', '', ['drawn', UNKNOWN]),
    ('again=true;', "me={identity_id:'other'};outlived(SAVE_OUTCOME.saved);", ['drawn']),
    # Answered just before: its own message goes with the page.
    ("again=true;saving=false;saved();toast('Staff 01 marked absent.');", '', ['drawn', SAVED]),
    ("again=true;saving=false;saved();toast('Staff 01 marked absent.');later=60000;", '', ['drawn', SAVED]),
    ("again=true;saving=false;saved();later=60000;", '', ['drawn'])])  # long ago, and nothing of it on screen
def test_a_save_on_its_way_is_answered_once(client_modules, before, after, said):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    rule = cut(source, r'\n(const toastsNow = .*?\nfunction tellSave\(started, plain = false\) \{.*?\n\})\n')
    assert node(client_modules, "const {SAVE_OUTCOME,SESSION_CHANGED_MESSAGE}=await at('api.js');" + r"""
globalThis.window=new EventTarget();window.setTimeout=setTimeout;let later=0;const Date={now:()=>1e6+later};
let me={identity_id:'me'},again=false,merging=null,saving=true;const log=[],tray=[],ownSavingNow=()=>saving,ownSave=()=>true,notify=words=>log.push(words);
const stepSaveBlock=()=>merging,applyWrote=r=>!!r?.wrote,onSessionReset=()=>{};
const toast=textContent=>tray.push({textContent,actions:['Undo'],classList:{remove(){}},querySelectorAll(){return [{remove:()=>this.actions.pop()}];}});
const document={querySelectorAll:q=>q.startsWith('#')?tray:[]};toast('An older message');
const say=(type,detail)=>window.dispatchEvent(Object.assign(new Event(type),{detail}));
const fail=(message,code='FORBIDDEN')=>say('rota-save-failed',{message,code}),saved=more=>say('rota-saved',{...more}),outlived=message=>say('rota-save-outlived',{message});
""" + rule + '\n' + before + r"""
const started=new Promise(done=>setTimeout(()=>{log.push('drawn');done();},50));
tellSave(again?started:undefined,true);""" + after + r"""
setTimeout(()=>{if(!again&&tray.slice(1).some(t=>t.actions.length))log.push('an action is left');
  console.log(JSON.stringify(log.filter(l=>again||l!=='drawn')));process.exit(0);},150);""") == said


@pytest.mark.parametrize('read, answer', [('account', "done({roles:['auditor','coordinator']})"), ('account', 'fail(403)'), ('account', 'fail(0)'),
                                         ('lists', 'done()'), ('lists', 'fail(403)'), ('lists', 'fail(0)')])
def test_a_refresh_overtaken_by_a_start_draws_nothing(client_modules, read, answer):
    """The account or the lists were asked for before the role went. They are answered, refused or lost after the page
    started for the roles left: nothing of the old account is drawn, adopted or said, not even its refusal."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    got = node(client_modules, r"""
const auditor={roles:['auditor']};let me={roles:['auditor','coordinator']},bootAttempt=1,accessRead,refreshForeground=null,refreshScopes,refreshSteady='',refreshChanges=[],inPlace=false,drops=0,
  refreshSkipped,refreshFailed=false,redrawOwed,foregroundRender,pageFailed=false,drawFailure=null,done,fail;
const savedKinds=new Set(),routeParts=[],view='people',log=[],read=""" + json.dumps(read) + r""",ME_SCOPES=[],LIST_SCOPES=[],forgetReads=()=>{},readAfresh=()=>{},sessionKey=()=>1;
const wait=()=>new Promise((yes,no)=>{done=yes;fail=status=>no(Object.assign(new Error('late'),{status}));});
const background=()=>read==='account'?wait():Promise.resolve(me),loadCatalogues=()=>wait(),followAccess=()=>false,manualAccessRead=()=>{},applyDisplay=()=>{},sessionChanged=()=>false;
const refused=e=>e.status===403,pageStep=()=>'people/',failedPageName=()=>'People',readerBusy=()=>false,refreshRelated=()=>{},refreshRequests=()=>{},showStale=()=>{};
const renderPage=async()=>log.push('drawn'),showConnection=ok=>log.push('connection '+ok),loadNavBadges=()=>log.push('badges'),notify=words=>log.push(words),document={querySelector:()=>null};
""" + live_state(source) + cut(source, r'\n(async function refreshOnce\(.*?\n\})\n') + r"""
const run=refreshOnce();await new Promise(r=>setImmediate(r));
me=auditor;bootAttempt++;""" + answer + r""";await run;
console.log(JSON.stringify([me.roles,log,refreshFailed,drawFailure]));process.exit(0);""")
    assert got == [['auditor'], [], False, None]
