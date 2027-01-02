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


def away_preset(client_modules):
    parts = [app(client_modules, pattern) for pattern in (
        r'\n( +const activeDay = .*?)\n    const supFor = ',
        r'\n( +const syncDay = .*?)\n    const of = ',
        r'\n    const canSeeAccountInvite = [^\n]+\n(.*?)\n    let linkedPeople = ')]
    preset = app(client_modules, r"canSeeAway \? \[(\{ label: 'Currently away'.*?\})\] : \[\]\)")
    return r"""
const {alive,buildingPage,el}=await at('dom.js'),{addDays}=await at('planner_logic.js'),{awayOf}=await at('rota_availability.js');
const {get:read,background,pageReadSignal,leavePage}=await at('api.js');
const calls=[],get=url=>{calls.push(url);return read(url);};
let asOf='',peopleDay=asOf,info,isSup,account=1,shown=[],refreshes=0;
const listState='people',departmentToday=()=>'2099-01-01',infoFor=()=>null,supFor=()=>null;
const sessionKey=()=>account,canSeeAway=true,accessLoading=false,readFailed=(name,error,again)=>({name,again});
const people=[{id:'p1'},{id:'p2'},{id:'p3'},{id:'p4'},{id:'off',active:false}],away=id=>({id,segments:[{kind:'leave'}]});
const reads=[],frames=[],paint=async()=>{frames.splice(0).forEach(f=>f());await settle();};
globalThis.requestAnimationFrame=f=>frames.push(f);
globalThis.fetch=url=>url.startsWith('/api/timeline?')
  ?new Promise((ok,no)=>reads.push({url,no,send:(people,has_more=false,offset=0)=>ok(json({people,has_more,offset}))}))
  :Promise.resolve(json({views:[]}));
""" + '\n'.join(parts) + '\nconst preset = ' + preset + ';\n'


def currently_away(client_modules, scenario, before=''):
    loading = app(client_modules, r'loading: (\(\) => [^,\n]*awayLoading[^,\n]*),')
    return run(client_modules, away_preset(client_modules) + 'const loading = ' + loading + r""";
const tableAsOf=()=>asOf,{where,failed}=preset;
const draw=()=>{shown=people.filter(where).map(p=>p.id);},choose=day=>{asOf=day;syncDay();draw();};
const state=()=>[shown,loading(),failed()?.name??null,refreshes,reads.length];
const page=el('div',{});buildingPage(page);
""" + before + r"""
loadAway();
const table={root:el('section',{}),presetOn:()=>preset,refresh(){refreshes++;draw();}};
page.append(table.root);draw();await settle();
""" + scenario)


def test_currently_away_follows_another_as_of_day(client_modules):
    got = currently_away(client_modules, r"""
reads[0].send([away('p1')]);await settle();const first=shown;
choose('2099-02-05');await paint();reads[1].send([away('p2')]);await settle();const second=shown;
choose('2099-03-05');await paint();reads[2].send([away('p1')],true);await settle();
const waiting=state();reads[3].no(Error('No answer'));await settle();const failure=state();
failed().again();await settle();reads[4].send([away('p2')]);await settle();
console.log(JSON.stringify([first,second,waiting,failure,state()]));""")
    # Never show a partial result, or retry a failure on the draw that reports it.
    assert got == [['p1'], ['p2'], [[], True, None, 2, 4], [[], False, 'who is away', 3, 4],
                   [['p2'], False, None, 5, 5]]


def test_currently_away_coalesces_dates_and_follows_only_the_latest_pages(client_modules):
    got = currently_away(client_modules, r"""
for(let i=2;i<=10;i++)choose('2099-01-'+String(i).padStart(2,'0'));
await paint();const pending=state();
reads[0].send([away('p1')],true);await settle();const stale=state();
reads[1].send([away('p2'),{id:'p1'},{id:'p4',segments:[]}],true,7);await settle();
reads[2].send([away('p3'),away('off'),away('absent')]);await settle();
console.log(JSON.stringify([pending,stale,state(),reads.map(r=>r.url)]));""")
    path = '/api/timeline?start=2099-01-10&end=2099-01-11&layers=&bucket=day&limit=200'
    assert got == [[[], True, None, 0, 2], [[], True, None, 0, 2], [['p2', 'p3'], False, None, 1, 3],
                   ['/api/timeline?start=2099-01-01&end=2099-01-02&layers=&bucket=day&limit=200', path, path+'&offset=10']]


def test_currently_away_bounds_overlapping_reads_and_ignores_late_failure(client_modules):
    got = currently_away(client_modules, r"""
for(const d of ['02','03','04']){choose('2099-01-'+d);await paint();}
const busy=state();reads[1].send([away('p1')],true);await paint();const next=state();
reads[2].send([away('p2')]);await settle();const fresh=state();
reads[0].no(Error('Old failure'));await settle();
console.log(JSON.stringify([busy,next,reads[2].url,fresh,state()]));""")
    assert got == [[[], True, None, 0, 2], [[], True, None, 0, 3],
                   '/api/timeline?start=2099-01-04&end=2099-01-05&layers=&bucket=day&limit=200',
                   [['p2'], False, None, 1, 3], [['p2'], False, None, 1, 3]]


def test_currently_away_back_to_today_shares_the_read_but_only_one_load_continues(client_modules):
    got = currently_away(client_modules, r"""
choose('2099-02-05');choose('');await paint();
reads[0].send([away('p1')],true);await settle();const busy=state();
reads[1].send([away('p2')]);await settle();
console.log(JSON.stringify([busy,state(),calls.filter(url=>url.includes('offset=')).length]));""")
    assert got == [[[], True, None, 0, 2], [['p1', 'p2'], False, None, 1, 2], 1]


def test_currently_away_rechecks_the_day_before_following_a_page(client_modules):
    got = currently_away(client_modules, r"""
reads[0].send([away('p1')],true);await settle();
asOf='2099-02-05';reads[1].send([away('p2')],true,1);await paint();
reads[2].send([]);await settle();draw();
console.log(JSON.stringify([reads[2].url,state()]));""")
    assert got == ['/api/timeline?start=2099-02-05&end=2099-02-06&layers=&bucket=day&limit=200',
                   [[], False, None, 2, 3]]


def test_currently_away_stops_when_the_table_page_or_session_goes_away(client_modules):
    for leave in ('buildingPage(null)', 'leavePage()', 'account++'):
        got = currently_away(client_modules, leave + r""";
reads[0].send([away('p1')],true);await settle();
console.log(JSON.stringify([shown,refreshes,reads.length,failed()?.name,(await shared).people[0].id]));""",
            before="const shared=background('/api/timeline?start=2099-01-01&end=2099-01-02&layers=&bucket=day&limit=200');")
        assert got == [[], 0, 1, None, 'p1'], leave


def test_currently_away_never_starts_a_queued_read_on_a_detached_table(client_modules):
    got = currently_away(client_modules, r"""
choose('2099-02-05');buildingPage(null);await paint();
reads[0].send([away('p1')],true);await settle();
console.log(JSON.stringify([shown,refreshes,reads.length]));""")
    assert got == [[], 0, 1]


def test_currently_away_stops_on_another_preset_and_reopens_on_the_same_day(client_modules):
    got = run(client_modules, away_preset(client_modules) + r"""
Object.defineProperty(N.prototype,'placeholder',{get(){return this.getAttribute('placeholder')??'';},set(v){this.setAttribute('placeholder',v);},configurable:true});
const {dataTable,tableAsOf}=await at('table_view.js');
const other={label:'Other',definition:{},where:()=>false};
const table=dataTable({id:listState,noun:['person','people'],rows:people,rowId:p=>p.id,presets:[preset,other],
  columns:[{key:'name',label:'Person',text:p=>p.id,cell:p=>p.id}]});
document.body.append(table.root);await settle();
const choose=async p=>{
  const menu=el('div',{},...table.parts.saved.items(()=>{}));
  menu.all().find(n=>n.getAttribute('data-view-key')==='builtin:'+p.label).click();await paint();
};
const empty=()=>table.root.textContent.includes('No matching people');
await choose(preset);const waiting=empty();
await choose(other);const left=empty();
reads[0].send([away('p1')],true);await settle();const stopped=reads.length;
await choose(preset);reads[1].send([away('p2')]);await settle();
console.log(JSON.stringify([waiting,left,stopped,reads.length,table.ids()]));""")
    assert got == [False, True, 1, 2, ['p2']]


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


def test_configuration_setup_rota_read(client_modules):
    """Hold the sidebar response until the real Configuration renderer and API reader finish."""
    parts = [
        r'\n(const permits = [^\n]+;)\n',
        r'\n(let rotaTotal = .*?\n\})\n',
        r'\n(async function loadNavBadges\(.*?\n\})\n',
        r'\n(async function configurationPage\(.*?\n\}\nasync function setupGuide\(.*?\n\})\n',
        r'\n(async function renderCatalogue\(.*?\n\})\n',
    ]
    got = run(client_modules, r"""
const {get,background,readOutcome,outcomeData,ApiError,sessionChanged,sessionKey,pageReadSignal,
       ownSavingNow,savingNow,currentReply,forgetReads,beginSaveHold,clearSessionState,command}=await at('api.js');
const {setupSteps,stepDone,readWorkLimits}=await at('setup_guide.js');
const {CAPABILITY,hasAccess}=await at('dom.js');
const node=()=>new N('div'),ctx=()=>({me,catalogues}),setupOpeners=()=>({}),setupCounts=async()=>null,
  scheduleBadge=()=>null,applyNavBadges=()=>{},configSections=()=>['setup','tags'],sectionOf=k=>k,addressOf=k=>k,
  routeHash=(page,parts,q)=>'#'+page+'/'+parts.join('/')+(q?.size?'?'+q:''),writeAddress=h=>{routeSeen=location.hash=h;},
  CONFIG_GROUPS=[['',configSections()]],areaList=()=>[],settingsSearch=()=>{},menuRow=node,kindLabel=k=>k,
  configSectionLayout=()=>({skip:node(),layout:node(),nav:node(),pane:node()}),observeSize=()=>{},syncSetupProgress=()=>{},
  tabsFor=()=>[],dataHealth=()=>[],tagsPage=()=>events.push('tags'),agentAccessOn=()=>false,knownAdminAgentGrants=()=>null,
  probeAdminAgentGrants=async()=>{events.push('grants');},readFailed=()=>{events.push('failed');return node();},
  retryRefresh=()=>{},sectionHead=node,setupGuidePage=(_,steps,health,imports,unavailable)=>{
    const rota=steps.find(s=>s.id==='rota');
    events.push(['guide',rota.optional?null:rota.count,steps.filter(s=>!s.optional&&stepDone(s)).length]);
    if(unavailable)events.push('rank unavailable');
    if(steps.find(s=>s.id==='rules').missing)events.push('limits unavailable');
  };
let me,events,catalogues,view='configuration',renderSerial=1,routeSeen,routeParts,routeQuery,catalogueKind,rankCodeClashes,
    badgesLoading=false,badgesOwed=null,badgesLoaded=0,badgesRun=0,unreadShown=null,seenUnread=0,navBadges={};
""" + '\n'.join(app(client_modules, pattern) for pattern in parts) + r"""
async function visit({total=0,first=false,older=null,section='',picked=false,full=false,role='coordinator',fail=0,down=false,during,late}={}){
  me={roles:[role],organisation:{timezone:'UTC'},department:{id:'d'},identity_id:'i'};
  routeParts=section?[section]:[];routeQuery=new URLSearchParams();routeSeen=location.hash='#configuration'+(section?'/'+section:'');
  catalogueKind='tags';configPicked=picked;rotaTotal=older;rankCodeClashes=null;events=[];
  catalogues=full?Object.fromEntries(['location_types','locations','services','operating_calendars','assignment_types',
      'categories','people','policies'].map(k=>[k,[{id:k,calendar_id:'cal'}]])):{};
  let release,reads=0;
  const held=new Promise(ok=>{release=ok;});
  const error=()=>new Response('{}',{status:500});
  globalThis.fetch=async path=>{
    if(path==='/api/workspaces?limit=50&offset=0'){events.push('sidebar');await held;events.push('released');return json({total:7,workspaces:[]});}
    if(path==='/api/workspaces?limit=1&offset=0'){
      events.push('count');
      if(++reads===1)await during?.();
      return reads<=fail?error():json({total:reads>1&&during?4:total});
    }
    if(path==='/api/commands')return json({});
    if(path.includes('/requests/'))return json({counts:{to_decide:0}});
    if(path.includes('limits=true')){events.push('limits');return down?error():json({});}
    if(path.endsWith('/duplicate-codes')){events.push('ranks');late?.();return down?error():json({duplicates:[]});}
    throw Error(path);
  };
  const sidebar=loadNavBadges(true);
  if(first){release();await sidebar;}
  try{await configurationPage(node(),renderSerial);}
  catch(e){if(!sessionChanged(e))throw e;events.push(['left',rotaTotal,rankCodeClashes]);}
  release();await sidebar;
  if(!me||!canReadRotas())events.push(rotaTotal);
  return [location.hash,...events];
}
const cold=[await visit(),await visit({total:3}),await visit({first:true}),await visit({older:9})];
const sections=[await visit({full:true,total:1}),await visit({section:'tags'}),await visit({picked:true}),
  await visit({full:true,section:'setup'}),await visit({role:'admin'})];
const failures=[await visit({fail:1}),await visit({fail:3}),await visit({down:true})];
let end;
const refresh=[await visit({during:()=>forgetReads(null)}),await visit({during:()=>command('workspace.create')}),
  await visit({during:()=>{end=beginSaveHold('workspace.create',[]);}})];
end();
const pending=beginSaveHold('workspace.create',[]);
refresh.push(await visit({during:pending}));
const left=[];
for(const during of [()=>renderSerial++,()=>me=null,()=>me.roles=['admin'],()=>location.hash='#home',clearSessionState])
  left.push(await visit({during}));
left.push(await visit({late:()=>renderSerial++}));
console.log(JSON.stringify({cold,sections,failures,refresh,left}));
""")
    guide = ['guide', 0, 0]
    cold = ['#configuration/setup', 'sidebar', 'count', 'limits', 'ranks', guide, 'released']
    assert got['cold'] == [
        cold, [*cold[:5], ['guide', 3, 1], 'released'],
        ['#configuration/setup', 'sidebar', 'released', 'limits', 'count', 'ranks', guide],
        ['#configuration/setup', 'sidebar', 'limits', 'count', 'ranks', guide, 'released'],
    ]

    tags = ['#configuration/tags', 'sidebar', 'count', 'tags', 'released']
    assert got['sections'] == [
        tags, tags, tags, [*cold[:5], ['guide', 0, 8], 'released'],
        ['#configuration/setup', 'grants', 'limits', 'ranks', ['guide', None, 0], None],
    ]
    assert got['failures'] == [
        [*cold[:3], 'count', 'limits', 'count', *cold[4:]],
        [*cold[:3], 'count', 'limits', 'count', 'failed', 'released'],
        [*cold[:-1], 'rank unavailable', 'limits unavailable', 'released'],
    ]
    assert got['refresh'] == [[*cold[:4], 'count', 'ranks', ['guide', 4, 1], 'released']] * 4
    stopped = ['#configuration', 'sidebar', 'count', ['left', None, None], 'released']
    assert got['left'] == [
        stopped, [*stopped, None], [*stopped, None], ['#home', *stopped[1:]], stopped, [*cold[:5], ['left', 0, None], 'released'],
    ]
