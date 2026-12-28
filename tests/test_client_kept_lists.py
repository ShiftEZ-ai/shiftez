"""What this tab keeps between pages (counts, lists, the cause in focus) follows the page and later changes."""
import json
import subprocess

from tests.test_client_app_fragments import cut
from tests.test_client_set_password import SET_PASSWORD_DOM


def run(client_modules, body):
    script = SET_PASSWORD_DOM + "const billingOnly=()=>false,billingAccount=()=>false,allowed=()=>true;\n" + f"const at=name=>import({json.dumps(client_modules.as_uri())}+'/'+name);\n" + body + '\nprocess.exit(0);'
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def app(client_modules, pattern):
    return cut((client_modules / 'app.js').read_text(encoding='utf-8'), pattern)


def test_every_count_is_read_again_when_the_account_was_read_meanwhile(client_modules):
    """The first full count is dropped when `me` is replaced by a fresh copy: the one that follows is a full one too."""
    badges = app(client_modules, r'\n(async function loadNavBadges\(.*?\n\})\n')
    got = run(client_modules, r"""
const CAPABILITY={COORDINATOR:'c'},permits=(...k)=>k.includes('c'),ctx=()=>({}),setupCounts=async()=>null,applyNavBadges=()=>{};
let me={person_id:'p1'},badgesLoading=false,badgesOwed=null,badgesLoaded=0,badgesRun=0,unreadShown=null,rotaTotal=0,view='people',seenUnread=0,navBadges={};
const BADGE_SOURCES={schedule:{kinds:[],live:['workspace']},reviews:{kinds:[],live:[]},requests:{kinds:[],live:['requests']}};
const scheduleBadge=()=>({text:'2',label:'2 sessions'}),unreadCount=n=>n,waiting=[];
const background=url=>new Promise(ok=>waiting.push(()=>ok(url.includes('/requests/')?{counts:{to_decide:3}}:{total:1,workspaces:[]})));
""" + badges + r"""
const answer=async()=>{waiting.splice(0).forEach(f=>f());await settle();};
void loadNavBadges(true);await settle();
void loadNavBadges(true,[],new Set(['requests']));me={...me};
await answer();await answer();
console.log(JSON.stringify([navBadges.schedule?.text,navBadges.requests?.text]));""")
    assert got == ['2', '3']


def test_opening_a_notification_never_takes_somebody_off_the_page_they_moved_to(client_modules):
    opening = app(client_modules, r'\n(async function openNote\(n\) \{.*?\n\})\n')
    got = run(client_modules, r"""
const COVER_ALERT_EVENT_ID='cover',DUTY_REMINDER_EVENT_ID='duty';let view='people';location.hash='#people';location.origin='https://rota.example.test';
const log=[],noteRead=()=>false,loadNavBadges=()=>log.push('counts'),refresh=()=>log.push('drawn');let receipt,current;
const readNote=()=>new Promise(ok=>{receipt=ok;}),alertNotification=()=>new Promise(ok=>{current=ok;});
const openNoteTarget=n=>{log.push('opened '+n.id);location.hash='#'+n.id;},navigate=to=>{log.push('opened '+to);};
""" + opening + r"""
void openNote({id:'n1',kind:'review'});await settle();const before=[...log];
location.hash='#home';receipt(true);await settle();const after=[...log];log.length=0;
void openNote({id:'n2',kind:'cover'});await settle();location.hash='#requests';current({id:'n2'});await settle();const moved=[...log];
void openNote({id:'n3',kind:'cover'});await settle();current({id:'n3'});await settle();
console.log(JSON.stringify({before,after,moved,stayed:log}));""")
    assert got == {'before': ['opened n1'], 'after': ['opened n1', 'counts'], 'moved': [], 'stayed': ['opened n3']}


def test_the_rota_coordinators_are_read_again_after_a_change_and_a_new_sign_in(client_modules):
    got = run(client_modules, r"""
let reads=0;globalThis.fetch=async()=>json({definition:{coordinator_identity_ids:['person-'+(++reads)]}});globalThis.sessionStorage=localStorage;
const {rotaCoordinators}=await at('drafts.js'),{clearSessionState}=await at('api.js');
const live=changes=>window.dispatchEvent(Object.assign(new Event('live-changes'),{detail:changes}));
const seen=[await rotaCoordinators(),await rotaCoordinators()];
live([{scope:'people',id:null}]);seen.push(await rotaCoordinators());
live([{scope:'settings',id:null}]);seen.push(await rotaCoordinators());
clearSessionState();seen.push(await rotaCoordinators());
console.log(JSON.stringify(seen.flat()));""")
    assert got == ['person-1', 'person-1', 'person-1', 'person-2', 'person-3']


def test_a_new_clinic_is_active_in_the_rule_pickers_at_once(client_modules):
    listener = app(client_modules, r"\n(window\.addEventListener\('reads-forgotten', .*?\}\);)\n")
    got = run(client_modules, r"""
let services=[{id:'clinic-a'}];globalThis.fetch=async()=>json({services});
const {activeChoices,forgetActiveChoices}=await at('rule_check_api.js'),{forgetReads}=await at('api.js');
""" + listener + r"""
const ids=async()=>(await activeChoices()).services.map(s=>s.id);
const seen=[await ids()];services=[...services,{id:'clinic-b'}];
forgetReads(new Set(['requests']));seen.push(await ids());
forgetReads(new Set(['catalogue']));seen.push(await ids());
console.log(JSON.stringify(seen));""")
    assert got == [['clinic-a'], ['clinic-a'], ['clinic-a', 'clinic-b']]


def test_the_cause_in_focus_ends_with_the_schedule(client_modules):
    """J and K belong to the Schedule: on another page they do nothing, and that page ends the focus."""
    keys = app(client_modules, r"\n(document\.addEventListener\('keydown', e => \{\n.{0,220}?\n    if \(causeFocus.*?\n\}\);)\n")
    drawn = app(client_modules, r"\n( +if \(view === 'schedule'\)\n +drawCauseFocus\(main\);.*?)\n +if \(view === 'schedule' && !schedSubPage")
    got = run(client_modules, r"""
let view='schedule',causeFocus={id:'r1',causes:['a','b'],at:0},routeShifts=[];const steps=[],main=null;
const focusCause=(id,causes,at)=>steps.push(at),drawCauseFocus=()=>{},clearShortFocus=()=>{};
""" + keys + r"""
const press=key=>dispatchWithDom(document.body,Object.assign(new Event('keydown',{bubbles:true,cancelable:true}),{key}));
const draw=()=>{""" + drawn + r"""
};
press('j');draw();const kept=!!causeFocus;view='people';press('j');draw();
console.log(JSON.stringify([steps,kept,causeFocus]));""")
    assert got == [[1], True, None]


def test_currently_away_follows_another_as_of_day(client_modules):
    parts = [app(client_modules, pattern) for pattern in (
        r'\n( +const activeDay = [^\n]*)\n', r'\n( +let awayPeople = [^\n]*)\n', r'\n( +const syncDay = .*?return true; \};)\n',
        r'\n( +const loadAway = \(\) => \{.*?\n    \};)\n')]
    failed, where = app(client_modules, r"label: 'Currently away'.*?failed: (\(\) => .*?), where: (\(p\) => .*?) \}\] : \[\]\)")
    got = run(client_modules, r"""
let asOf='2099-01-05',peopleDay=asOf,info,isSup,fail=false,reads=0;const listState={},tableAsOf=()=>asOf,departmentToday=()=>asOf,infoFor=()=>null,supFor=()=>null,canSeeAway=true;
const addDays=d=>d,awayOf=g=>g.away,alive=()=>true,people=[{id:'p1'},{id:'p2'}];let shown=[];
const get=async url=>{reads++;if(fail)throw new Error('No answer');return {people:[{id:url.includes('2099-01-05')?'p1':'p2',segments:[{away:true}]}],has_more:false,offset:0};};
""" + '\n'.join(parts) + '\nconst where = ' + where + ',failed = ' + failed + r""";
const readFailed=(name,error,again)=>({name,again});
const table={root:null,refresh(){shown=people.filter(where).map(p=>p.id);}};
loadAway();await settle();const first=shown;
asOf='2099-02-05';table.refresh();await settle();const second=shown;
fail=true;asOf='2099-03-05';table.refresh();await settle();
const asked=reads,said=failed();fail=false;said.again();await settle();
console.log(JSON.stringify([first,second,asked,said.name,shown,failed()]));""")
    # A failed read is said, and not asked again by the draw it causes, only by the person.
    assert got == [['p1'], ['p2'], 3, 'who is away', ['p2'], None]


def test_a_view_that_could_not_be_told_says_so_instead_of_no_matching(client_modules):
    got = run(client_modules, r"""
Object.defineProperty(N.prototype,'placeholder',{get(){return this.getAttribute('placeholder')??'';},set(v){this.setAttribute('placeholder',v);},configurable:true});
const {dataTable}=await at('table_view.js'),{el}=await at('dom.js');
let failure='Could not load who is away.';const label='Currently away';
const table=dataTable({id:'people',noun:['person','people'],rows:[{id:'p1'}],rowId:p=>p.id,columns:[{key:'name',label:'Person',text:p=>p.id,cell:p=>p.id}],
  pinned:label,presets:[{label,definition:{},where:()=>false,failed:()=>failure?el('p',{class:'lost'},failure):null}]});
document.body.append(table.root);const words=()=>table.root.textContent;
const failed=[words().includes(failure),words().includes('No matching people')];failure='';table.refresh();
console.log(JSON.stringify([failed,words().includes('No matching people')]));""")
    assert got == [[True, False], True]
