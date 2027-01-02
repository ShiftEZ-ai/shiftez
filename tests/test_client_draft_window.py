"""Window-first draft reads and action replay, executed from the real compiled client."""
import json

import pytest

from .test_client_app_fragments import cut, node


def app_function(client_modules, name):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    return cut(source, rf'\n((?:async )?function {name}\([^\n]*\{{.*?\n\}})\n')


def jobs_helpers(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    return cut(source, r'\n(const jobsOf = .*?;\nconst confirmedJobs = .*?;)\n')


@pytest.mark.parametrize('boot', [False, True])
def test_read_ahead_starts_compact_and_published_window_reads_but_never_whole(client_modules, boot):
    got = node(r"""
const sent=[],read=path=>{sent.push(path);return Promise.resolve({});},get=read,background=read;
const rotaMeta=(id,reader)=>reader('/api/workspaces/'+id+'?view=compact');
const wholeRota=(id)=>read('/api/workspaces/'+id+'?view=schedule');
const routeQuery=new URLSearchParams('edit=w'),view='schedule',wholeSeen=new Set(),scheduleEpoch=2,
  workspaceListOffset=0,planDayFromRoute=true,schedView='week',layerMode='edit',sourcePublication='',
  planDay='2026-10-04',me={organisation:{week_start:6}},CAPABILITY={};
let ahead=null;const schedSubPage=()=>false,permits=()=>true,phoneLite=()=>false,
  routeShift='',phoneQuery={matches:false},partPath=(id,part,range)=>`/api/workspaces/${id}/parts?part=${part}&${range}`,
  periodNow=()=>({days:['2026-10-04','2026-10-10']}),addDays=()=> '2026-10-11';
""" + app_function(client_modules, 'readAhead') + f"\nreadAhead({json.dumps(boot)});" + r"""
console.log(JSON.stringify({sent,id:ahead.id,epoch:ahead.epoch,range:ahead.range}));""")
    assert got == {'sent': (['/api/workspaces/w/parts?part=shifts&start=2026-10-04&end=2026-10-11',
                             '/api/workspaces/w/parts?part=validation&start=2026-10-04&end=2026-10-11',
                             '/api/workspaces?limit=50&offset=0'] if boot else []) + [
        '/api/workspaces/w?view=compact', '/api/schedule/sessions?start=2026-10-04&end=2026-10-11'],
        'id': 'w', 'epoch': 2, 'range': 'start=2026-10-04&end=2026-10-11'}


def test_people_calendar_overlaps_only_a_settled_dated_draft_and_still_gates_the_grid(client_modules):
    """Run the boot, tab/draft handoff, band and grid call from schedulePage with independently held replies."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    boot = app_function(client_modules, 'readAhead')
    period = app_function(client_modules, 'periodNow')
    axes = cut(source, r'\n(const MODE_VIEW = [^\n]+;)\n') + cut(source, r'\n(let gridRows = .*?function setLayoutRange\(.*?\n\})\n')
    calendar = cut(source, r'\n(const academicCache = .*?async function academicBand\(.*?\n\})\n')
    early = cut(source, r'\n    (const earlyId = workspaceId, earlyData = [^\n]+;)\n')
    select = cut(source, r'\n    (const tabs = wb && !weekView.forPrint .*?)\n    let pre = workspaceId')
    band = cut(source, r'\n    (const peopleBand = [^\n]+;)\n')
    # In its own block, as on the page: the grid's `rows` is not the catalogue reader the tab above calls.
    grid = '{' + cut(source, r'\n        (if \(peopleBand\) \{.*?const body = scheduleGrid\([^\n]+;)\n') + '}'
    got = node(f"""
const {{periodFor,clipDays,LIVE,VIEW_RANGE}}=await import({json.dumps((client_modules / 'schedule_data.js').as_uri())});
const {{addDays}}=await import({json.dumps((client_modules / 'planner_logic.js').as_uri())});
const {{PageView}}=await import({json.dumps((client_modules / 'wb_page.js').as_uri())});
const {{scheduleBuiltIns}}=await import({json.dumps((client_modules / 'wb_view.js').as_uri())});
""" + r"""
const tick=()=>new Promise(setImmediate),entry={programme_name:'Training',name:'Seminar',confirmed_members:2,
  starts_on:'2027-03-02',ends_on:'2027-03-04'};
const excluded=['before','off','denied','other','cards','legacy','off-list','side','print','undated','jump','shift','moved',
  'shifts','panel','replace','archived','source'];
async function run(change=''){
  const tab=Promise.withResolvers(),draft=Promise.withResolvers(),reads=[],sent=[],pending=new Map(),drawn=[],nodes=[];
  const get=path=>{
    if(pending.has(path))return pending.get(path);
    sent.push(path);
    if(path.includes('/calendar?')){
      const r=Promise.withResolvers();reads.push(r);pending.set(path,r.promise);return r.promise;
    }
    return path.endsWith('?view=schedule')?draft.promise:Promise.resolve({});
  };
  const forgetInflight=path=>pending.delete(path),background=get,rotaWhole=(id,read)=>read('/api/workspaces/'+id+'?view=schedule');
  let generation=1,renderSerial=1,workspaceId='draft',ahead=null,earlyError=null,needDraft=true,schedView='people',viewRange='',
    openTabs,scheduleLinked='',searchCleared=false,peopleCells,pickedDay,planDay='2027-03-03';
  const me={identity_id:'coord',organisation:{id:'org',week_start:6,input_revision:1},department:{id:'dept'}},
    sessionKey=()=>generation,ws=6,view='schedule',schedSubPage=()=>false,wholeSeen=new Set(),scheduleEpoch=1,
    workspaceListOffset=0,phoneLite=()=>false,phoneQuery={matches:false},permits=()=>true,CAPABILITY={},
    planDayFromRoute=change!=='undated',jumpToDraft=change==='jump',routeShift=change==='shift'?'s':'',
    routeShifts=change==='shifts'?['s']:[],shiftLink=change==='moved',exportSpan=null,SESSION_GROUPS=['service'],peopleView={group:'rank'},
    routeQuery=new URLSearchParams('edit=draft&look=new'+(change==='panel'?'&panel=session':'')),
    viewDays={},weekView={forPrint:change==='print'},rangeNow=()=>viewRange||VIEW_RANGE[schedView],
    planner=change!=='denied',work=change==='off-list'?[]:[{id:'draft',status:'draft',archived_at:change==='archived'}],
    warm=()=>false,heldNow=()=>null,windowFirst=()=>false,readDraft=(id,seen,whole)=>whole,
    mySerial=1,newLook=change!=='legacy',askedView='',tabsPage={},address=()=>{},visited=false,linked=null;
  let layerMode='edit',sourcePublication='';
  const memo=null,publicationDetail=async()=>({publication:{current:true}});
""" + boot + period + axes + calendar + r"""
  readAhead(true);
  const earlyWhole=ahead.whole;
  layerMode=change==='side'?'side':'edit';
  if(change==='source')sourcePublication='version';
  if(change==='replace')routeQuery.set('replace','s');
  const list=scheduleBuiltIns(true),store={...list[0],meta:{builtin:true},on(){},find:f=>list.find(t=>f(t.view))?.id,
    open:id=>Object.assign(store,list.find(t=>t.id===id)),change(fn){fn(store.view);return true;}};
  const state={opened(){},show({planner:p}){setLayoutRange(MODE_VIEW[p.mode]||'calendar',p.range);weekView.groupBy=p.group_by;},
    read:()=>({planner:{mode:({people:'person',timeline:'timeline'})[schedView]||'week',range:rangeNow(),group_by:groupNow()}})};
  const page=new PageView(store,state,()=>{});
  function settle(){
    page.settle(true,()=>{schedView='people';viewRange='';});
    if(change==='off')page.view.layers.leave=false;
    if(change==='other')page.view.layout='grid';
    if(change==='cards')schedView='people';
    return page;
  }
  const wb=newLook?{openPage:settle,openSchedule:async()=>{await tab.promise;return settle();}}:null;
  const el=(tag,attrs,...children)=>{nodes.push(tag);return children.join('');},plural=n=>String(n),zone=()=>'UTC',
    formatDate=d=>d,lastIncludedDate=d=>addDays(d,-1),viewPanel={append:(...bands)=>drawn.push(...bands)},
    scheduleGrid=(ctx,data,shifts,days,axes)=>drawn.push([days[0],days.at(-1),axes]),sctx=()=>({}),
    applyFilters=x=>x,rows=()=>[{id:'s1',name:'Clinic'}],scheduleCatalogues={},seeksPeople=true,searchText='',weekHooks={};
  async function draw(){
""" + early + select + r"""
    const w=draftData.workspace,drawnData=draftData,period=periodNow(planDay,ws);
""" + band + grid + r"""
  }
  const task=draw(),before=sent.slice();
  if(change==='before')renderSerial++;
  tab.resolve();await tick();
  const held=reads.length;
  if(excluded.includes(change))return held;
  if(change==='fast')reads[0].resolve({programme_calendar:[entry]});
  if(change==='failed'){pending.clear();reads[0].reject(new Error('offline'));}
  if(change==='revision')me.organisation.input_revision++;
  if(change==='identity')me.identity_id='other';
  if(change==='org')me.organisation.id='other';
  if(change==='dept')me.department.id='other';
  if(change==='session')generation++;
  if(change==='period')planDay='2027-03-17';
  if(change==='left')renderSerial++;
  await tick();
  const speculative=nodes.length;
  draft.resolve({workspace:work[0],shifts:[]});await tick();
  const blocked=drawn.length;
  if(change==='stale')renderSerial++;
  if(reads.length===2)reads[0].reject(new Error('superseded'));
  reads.at(-1).resolve({programme_calendar:change?[entry]:[]});
  await task;
  const total=reads.length;
  pending.clear();  // Only the academic cache can answer another draw after the network has settled.
  if(!['stale','left'].includes(change))void academicBand(periodNow(planDay,ws).days);
  return {before,held,speculative,blocked,drawn,total,after:reads.length,paths:sent.slice(before.length)};
}
const result={};
for(const c of ['','fast','failed','revision','identity','org','dept','session','period','left','stale',...excluded])
  result[c]=await run(c);
console.log(JSON.stringify(result));
""")
    span = 'start=2027-02-28&end=2027-03-14'
    path = '/api/calendar?' + span
    axes = dict(rows='person', columns='day', group='rank', subgroup='none', cells='codes', find='')
    grid = ['2027-02-28', '2027-03-13', axes]
    label = 'Academic calendar · 1Training: Seminar · 2027-03-02 – 2027-03-03'
    expected = dict(before=['/api/workspaces?limit=50&offset=0', '/api/workspaces/draft?view=schedule',
                            '/api/schedule/sessions?' + span], held=1, speculative=0, blocked=0, total=1,
                    after=1, paths=[path], drawn=[grid])
    assert got.pop('') == expected
    assert got.pop('fast') == dict(expected, blocked=2, drawn=[label, grid])
    assert got.pop('failed') == dict(expected, blocked=1, after=2, paths=[path, path])
    for case in ['revision', 'identity', 'org', 'dept', 'session']:
        assert got.pop(case) == dict(expected, total=2, after=2, paths=[path, path], drawn=[label, grid])
    assert got.pop('period') == dict(expected, total=2, after=2, paths=[path, '/api/calendar?start=2027-03-14&end=2027-03-28'],
                                     drawn=[label, ['2027-03-14', '2027-03-27', axes]])
    for case in ['left', 'stale']:
        assert got.pop(case) == dict(expected, drawn=[])
    assert got and all(count == 0 for count in got.values()), got


PICK = r"""
const sent=[],get=path=>{sent.push(path);return Promise.resolve({});},rotaMeta=id=>get('/api/workspaces/'+id+'?view=compact');
const partPath=(id,part,range)=>`/api/workspaces/${id}/parts?part=${part}&${range}&offset=0`,scheduleEpoch=2,sourcePublication='',
  me={organisation:{week_start:6}},SCHEDULE_SESSIONS_MAX_DAYS=45,sessionPieces=()=>[1],canBrowsePublishedDuties=()=>false,staffAllDuties=false,
  departmentToday=()=>'2026-12-25',addDays=()=>'END';
const periodNow=day=>({days:[day,'LAST']});
let ahead={id:'left'};
"""


@pytest.mark.parametrize(('row', 'state', 'expected'), [
    # Its first day, or the day in view when the draft covers it: detail, sessions, findings and published days together.
    ({}, {}, ['/api/workspaces/w?view=compact', '/api/workspaces/w/parts?part=shifts&start=2026-10-04&end=END&offset=0',
              '/api/workspaces/w/parts?part=validation&start=2026-10-04&end=END&offset=0', '/api/schedule/sessions?start=2026-10-04&end=END']),
    ({}, {'day': '2026-10-06', 'first': False}, ['/api/schedule/sessions?start=2026-10-06&end=END']),  # read whole by the draw itself
    ({'base_publication_id': 'p'}, {}, []),  # an amendment: whole, on its change's week
    ({}, {'view': 'year'}, []), ({}, {'mode': 'side'}, []),
])
def test_a_picked_draft_starts_its_reads_together_from_its_row(client_modules, row, state, expected):
    got = node(PICK + f"const planDay={json.dumps(state.get('day', ''))},schedView={json.dumps(state.get('view', 'week'))},"
               f"layerMode={json.dumps(state.get('mode', 'edit'))},row={json.dumps({'id': 'w', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11', **row})};"
               + app_function(client_modules, 'readPicked') + f"readPicked(row,8,{json.dumps(state.get('first', True))});"
               + "console.log(JSON.stringify({sent,id:ahead?.id??null,draw:ahead?.draw??null}));")
    assert got == {'sent': expected, 'id': 'w' if expected else None, 'draw': 8 if expected else None}


@pytest.mark.parametrize(('revision', 'range_', 'shifts', 'asked'), [
    (3, 'start=2026-10-04&end=2026-10-11', ['early'], 0),  # what the pick started, asked once
    (2, 'start=2026-10-04&end=2026-10-11', None, 0),       # the draft changed since: refused, so it is read whole
    (3, 'start=2026-10-11&end=2026-10-18', ['now'], 2),    # other days than the ones drawn
])
def test_parts_started_ahead_count_only_for_the_same_revision_and_days(client_modules, revision, range_, shifts, asked):
    got = node(r"""
const sent=[],meta={workspace:{id:'w',revision:3}},addDays=()=>'2026-10-11';
const page=(revision,id)=>Promise.resolve({revision,limit:50,has_more:false,coverage_has_more:false,items:[{id}],coverage:[]});
const get=path=>{sent.push(path);return page(3,'now');};
const partPath=(id,part,range,offset)=>`${id}/${part}?${range}&offset=${offset}`;
""" + f"const started={{range:{json.dumps(range_)},shifts:page({revision},'early'),validation:page({revision},'early')}};"
               + app_function(client_modules, 'readWindow') + r"""
const r=await readWindow(meta,['2026-10-04','2026-10-10'],started);
console.log(JSON.stringify({shifts:r&&r.shifts.map(s=>s.id),asked:sent.length}));""")
    assert got == {'shifts': shifts, 'asked': asked}


def whole_state(client_modules):
    return (
        f"const {{keepNewerDraft}}=await import({json.dumps((client_modules / 'edit_delta.js').as_uri())});"
        + r"""
let scheduleEpoch=0,draftReadIn='';const schedView='week',wholeSeen=new Set(),wholeReads=new Map(),
  scheduleCache={drafts:new Map()},sent=[],answers=[],forgotten=[];
function get(path,options){sent.push({path,options});return new Promise((resolve,reject)=>answers.push({resolve,reject}));}
const rotaWhole=(id,reader)=>reader('/api/workspaces/'+id+'?view=schedule');
const forgetRotaRead=id=>forgotten.push(id);
const rota=(revision,extra={})=>({...extra,workspace:{id:'w',revision,...(extra.workspace||{})},shifts:extra.shifts||[]});
let known;const knownRevision=()=>known;
class ApiError extends Error{constructor(code,message,status){super(message);this.code=code;this.status=status;}}
const ROTA_CHANGED_WORDS='The rota changed while it loaded. Try again.';
"""
        + app_function(client_modules, 'behindKnown')
    )


def week_return(client_modules, scenario):
    """Hold the second whole read across the list and published reads of a dated navigation."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    page = app_function(client_modules, 'schedulePage')
    reads = cut(page, r'\n    (const bareSchedule = .*?const initialViews = await savedViewsOutcome;)')
    draft = (cut(page, r'\n    (const named = work\.find\([^\n]+;)\n')
             + cut(page, r'\n    (const showsPeopleBand = .*?\n    let pre = [^\n]+;)\n'))
    published = cut(page, r'\n    (const sideBySide = layerMode .*?)\n    const issued = ')
    return node(whole_state(client_modules)
                + ''.join(app_function(client_modules, name) for name in ('wholeRota', 'readAhead', 'takeAhead'))
                + cut(source, r'\n(const latestDuties = .*?\nasync function currentDutyReads\(.*?\n\})\n')
                + cut(source, r'\n(const colleaguesNow = .*?\nconst publishedDaysPath = .*?\n\};)\n')
                + f"\nconst scenario={json.dumps(scenario)};\n" + r"""
const initial=wholeRota('w');answers.shift().resolve(rota(1));await initial;sent.length=0;
// An amendment not yet read whole this visit: its draw reads it whole, and the address starts the rest ahead.
const unread=scenario==='unread',row={id:'w',...(unread?{base_publication_id:'p'}:{})};
if(unread)wholeSeen.clear();
const rotaMeta=(id,reader)=>reader('/api/workspaces/'+id+'?view=compact');
scheduleCache.windows=new Map();
const view='schedule',routeParts=['week','2026-10-06'],routeQuery=new URLSearchParams('edit=w'),
  me={organisation:{week_start:6,input_revision:2,availability_revision:1}},ws=6,weekView={},viewDays={},
  routeView='',routeShift='',layerMode='edit',sourcePublication='',phoneLite=()=>false,phoneQuery={matches:false},
  CAPABILITY={},permits=()=>true,planner=true,schedSubPage=()=>false,wb=null,workspaceListOffset=0,
  canBrowsePublishedDuties=()=>true,SCHEDULE_SESSIONS_MAX_DAYS=92,
  sessionPieces=(a,b)=>[[a,b]],addDays=day=>day==='2026-10-10'?'2026-10-11':'2026-10-18',
  periodNow=day=>({days:day===routeParts[1]?['2026-10-04','2026-10-10']:['2026-10-11','2026-10-17']}),
  plannerViewsLast=[],readViews=async()=>({status:'empty',data:[]}),panelWakes=0,generationApplyEpoch=0,
  keptPanelJobs=(_,reuse)=>reuse,remoteDrafts=new WeakSet(),plannerMemo={offset:0,page:{workspaces:[row]},views:[]},
  document={querySelector:()=>null},sessionChanged=e=>['SESSION_CHANGED','PAGE_LEFT'].includes(e.code),couldntLoad=()=>'',notify=()=>{},
  fresh=[],pageReadSignal=()=>null,request=async path=>{fresh.push(path);return duties('fresh');},
  duties=(id,revision=2)=>({id,current_input_revision:revision,current_availability_revision:1});
const calendars=[],useGrid=()=>true,academicEntries=days=>{calendars.push(days);return {};},
  tabs=['calendar','left'].includes(scenario)?{view:{layout:'people',layers:{leave:true}}}:null,
  jumpToDraft=false,exportSpan=null,shiftLink=null,routeShifts=[];
let staffAllDuties=scenario==='colleagues',workspaceId=routeQuery.get('edit'),planDay=routeParts[1],planDayFromRoute=true,rotaRows=[row],ahead=null,
  renderSerial=2,reuseFor=0,lostRota,jobsEarly,drawFailure;
async function draw(mySerial){
""" + reads + r"""
const selectedData=undefined,source=null;
""" + draft + r"""
const period=periodNow(planDay,ws),earlyPubCache=new Map(),w=draftData.workspace;
""" + published + r"""
return win?.id||drawFailure?.cause.message;
}
const paths=()=>sent.map(x=>x.path),pending=draw(renderSerial),before=paths();
if(unread){
  // The page is left before its rota list answers: that draw never takes what it started, and its reads are aborted.
  renderSerial++;
  for(const {reject} of answers)reject(new ApiError('PAGE_LEFT','',0));
  const left=await pending.catch(e=>e.code),back=draw(++renderSerial),asked=paths().slice(before.length);
  for(const [i,{path}] of sent.entries())if(i>=before.length)
    answers[i].resolve(path.includes('/schedule/sessions?')?duties('back'):path.includes('/workspaces/w')?rota(2):plannerMemo.page);
  console.log(JSON.stringify({before,left,asked,shown:await back.catch(e=>e.code)}));process.exit(0);
}
const whole=before.indexOf('/api/workspaces/w?view=schedule'),sessions=before.findIndex(p=>p.startsWith('/api/schedule/sessions?'));
for(const [i,answer] of answers.entries()){
  if(i===whole||i===sessions)continue;
  answer.resolve(plannerMemo.page);
}
if(sessions>=0){
  if(scenario==='reject')answers[sessions].reject(new Error('offline'));
  else if(scenario!=='session')answers[sessions].resolve(duties('early',scenario==='stale'?1:2));
}
await new Promise(setImmediate);
if(scenario==='epoch')scheduleEpoch++;
if(scenario==='range')planDay='2026-10-13';
if(scenario==='scope')staffAllDuties=true;
if(scenario==='left')renderSerial++;
answers[whole].resolve(rota(2));
await new Promise(setImmediate);
if(scenario==='session'){dutyRevisions=latestDuties([]);answers[sessions].resolve(duties('old'));}
for(const more of answers.slice(before.length))more.resolve(duties('later'));
const shown=await pending.catch(e=>e.code),after=paths();
const windows=scheduleCache.windows.size;let next;
if(scenario==='normal'){reuseFor=++renderSerial;planDayFromRoute=false;await draw(renderSerial);}
if(scenario==='left'){
  // The draw that overtook it starts its own published read and never takes the one left behind.
  const newer=draw(renderSerial);
  for(const [i,{path}] of sent.entries())if(i>=after.length)
    answers[i].resolve(path.includes('/schedule/sessions?')?duties('next'):path.includes('view=schedule')?rota(3):plannerMemo.page);
  next=await newer;
}
console.log(JSON.stringify({before,after,shown,fresh,extra:paths().slice(after.length),windows,next,calendars}));
""")


@pytest.mark.parametrize('scenario', ['normal', 'colleagues', 'reject', 'stale', 'epoch', 'range', 'scope', 'session', 'calendar'])
def test_dated_week_return_reads_only_matching_published_days_alongside_whole(client_modules, scenario):
    got = week_return(client_modules, scenario)
    path = '/api/schedule/sessions?start=2026-10-04&end=2026-10-11'
    if scenario == 'colleagues':
        path += '&include_colleagues=true'
    assert sorted(got['before']) == sorted([path, '/api/workspaces/w?view=schedule', '/api/jobs?workspace_id=w',
                                            '/api/workspaces?limit=50&offset=0'])
    replacement = {'epoch': [path], 'scope': [path + '&include_colleagues=true'],
                   'range': ['/api/schedule/sessions?start=2026-10-11&end=2026-10-18']}
    assert got['after'] == got['before'] + replacement.get(scenario, [])
    assert got['fresh'] == ([path] if scenario == 'stale' else [])
    expected = {'reject': 'offline', 'stale': 'fresh', 'session': 'SESSION_CHANGED'}
    assert got['shown'] == expected.get(scenario, 'later' if scenario in replacement else 'early')
    assert got['windows'] == (0 if scenario == 'reject' else 1)
    assert got['extra'] == []
    assert got['calendars'] == ([['2026-10-04', '2026-10-10']] if scenario == 'calendar' else [])


def test_a_dated_return_overtaken_beside_its_calendar_read_leaves_the_newer_draw_its_own_days(client_modules):
    got = week_return(client_modules, 'left')
    path = '/api/schedule/sessions?start=2026-10-04&end=2026-10-11'
    assert 'shown' not in got and got['windows'] == 0
    assert got['after'] == got['before'] and got['before'].count(path) == 1
    assert got['extra'].count(path) == 1 and got['next'] == 'next' and got['fresh'] == []


def test_a_return_to_a_schedule_left_while_loading_never_takes_the_reads_that_page_aborted(client_modules):
    got = week_return(client_modules, 'unread')
    reads = {'/api/workspaces?limit=50&offset=0', '/api/workspaces/w?view=schedule', '/api/workspaces/w?view=compact',
             '/api/schedule/sessions?start=2026-10-04&end=2026-10-11', '/api/jobs?workspace_id=w'}
    assert set(got['before']) == reads and got['left'] == 'PAGE_LEFT'
    assert set(got['asked']) == reads and got['shown'] == 'back'


def test_whole_reads_coalesce_until_answered_and_keep_the_newer_draft(client_modules):
    got = node(whole_state(client_modules) + app_function(client_modules, 'wholeRota') + r"""
const a=wholeRota('w'),b=wholeRota('w');const same=a===b;
scheduleCache.drafts.set('w',rota(5));answers[0].resolve(rota(4));
const revisions=(await Promise.all([a,b])).map(d=>d.workspace.revision);
console.log(JSON.stringify({same,revisions,sent,seen:wholeSeen.has('w'),pending:wholeReads.size,
  kept:scheduleCache.drafts.get('w').workspace.revision}));""")
    assert got == {'same': True, 'revisions': [5, 5], 'sent': [{'path': '/api/workspaces/w?view=schedule', 'options': {'quiet': False}}],
                   'seen': True, 'pending': 0, 'kept': 5}


def test_a_failed_whole_read_is_forgotten_and_the_next_action_can_read_again(client_modules):
    got = node(whole_state(client_modules) + app_function(client_modules, 'wholeRota') + r"""
const a=wholeRota('w');answers[0].reject(new Error('read failed'));const error=await a.catch(e=>e.message);
const failed={seen:wholeSeen.has('w'),pending:wholeReads.size,kept:scheduleCache.drafts.size};
const b=wholeRota('w');answers[1].resolve(rota(3));await b;
console.log(JSON.stringify({error,failed,reads:sent.length,seen:wholeSeen.has('w'),kept:scheduleCache.drafts.get('w').workspace.revision}));""")
    assert got == {'error': 'read failed', 'failed': {'seen': False, 'pending': 0, 'kept': 0},
                   'reads': 2, 'seen': True, 'kept': 3}


def test_an_old_epoch_cannot_cache_a_reply_or_drop_a_newer_read(client_modules):
    got = node(whole_state(client_modules) + app_function(client_modules, 'wholeRota') + r"""
const old=wholeRota('w');scheduleEpoch++;const current=wholeRota('w');answers[0].resolve(rota(1));await old;
const afterOld={pending:wholeReads.size,kept:scheduleCache.drafts.size};answers[1].resolve(rota(2));await current;
console.log(JSON.stringify({afterOld,reads:sent.length,kept:scheduleCache.drafts.get('w').workspace.revision,draftReadIn}));""")
    assert got == {'afterOld': {'pending': 1, 'kept': 0}, 'reads': 2, 'kept': 2, 'draftReadIn': 'week'}


def test_a_fix_list_read_does_not_mark_the_planner_whole_seen(client_modules):
    got = node(whole_state(client_modules) + app_function(client_modules, 'wholeRota') + r"""
const read=wholeRota('w',true,false);answers[0].resolve(rota(1));await read;
console.log(JSON.stringify({seen:wholeSeen.has('w'),sent,kept:scheduleCache.drafts.size}));""")
    assert got == {'seen': False, 'sent': [{'path': '/api/workspaces/w?view=schedule', 'options': {'quiet': True}}], 'kept': 1}


def test_forget_whole_read_prevents_reuse_and_stops_a_delayed_reply_overwriting_a_newer_check(client_modules):
    got = node(
        whole_state(client_modules)
        + app_function(client_modules, 'forgetWholeRead')
        + app_function(client_modules, 'wholeRota')
        + r"""
const check=(current,scope,at,code)=>rota(4,{current_fingerprint:'fp',current_input_revision:1,current_availability_revision:1,
  workspace:{validation_current:current,validation:{fingerprint:current?'fp':'old',scope,evaluated_at:at,findings:[{code}],coverage:[]}}});
const old=wholeRota('w');
scheduleCache.drafts.set('w',check(true,'full','2026-10-04T08:00:02+00:00','NEW'));
forgetWholeRead('w');
const next=wholeRota('w',true,false);
const reused=next===old;
answers[0].resolve(check(false,'command_changes','2026-10-04T08:00:01+00:00','OLD'));
const oldResult=await old;
const afterOld={
  oldCode:oldResult.workspace.validation.findings[0].code,
  keptCode:scheduleCache.drafts.get('w').workspace.validation.findings[0].code,
  keptCurrent:scheduleCache.drafts.get('w').workspace.validation_current,
  seen:wholeSeen.has('w'),
  pending:wholeReads.size,
};
answers[1].resolve(check(true,'full','2026-10-04T08:00:03+00:00','FRESH'));
await next;
console.log(JSON.stringify({
  forgotten,reused,reads:sent.length,afterOld,
  finalCode:scheduleCache.drafts.get('w').workspace.validation.findings[0].code,
  pending:wholeReads.size,
}));""")
    assert got == {
        'forgotten': ['w'],
        'reused': False,
        'reads': 2,
        'afterOld': {'oldCode': 'NEW', 'keptCode': 'NEW', 'keptCurrent': True, 'seen': False, 'pending': 1},
        'finalCode': 'FRESH',
        'pending': 0,
    }


def test_whole_reads_behind_the_known_revision_are_never_held_seen_or_drawn(client_modules):
    """#3846 (review repro): known revision 6, a window at 4 and a server still answering 5. The fallback read is fresh
    (past kept replies and reads already going), nothing behind 6 is held, marked seen or warm, and it is refused
    (ROTA_CHANGED); the next draw reads again, and once the server answers 6 that copy is held and then reused."""
    got = node(whole_state(client_modules) + app_function(client_modules, 'forgetWholeRead')
        + app_function(client_modules, 'wholeRota') + app_function(client_modules, 'knownDraft') + r"""
const tick=()=>new Promise(done=>setImmediate(done));
const state=()=>({held:scheduleCache.drafts.get('w')?.workspace.revision??null,seen:wholeSeen.has('w'),warm:draftReadIn===schedView,
  reads:sent.length,fresh:sent.map(s=>!!s.options.fresh),pending:wholeReads.size});
const out={};known=6;
const window4={partial:true,workspace:{id:'w',revision:4}};
// A window behind 6: a fresh whole read, which still answers 5, is refused and nothing is kept.
const first=Promise.resolve(knownDraft(window4)).then(d=>d.workspace.revision,e=>e.code);
await tick();answers[0].resolve(rota(5));
out.first={answer:await first,...state(),forgotten:forgotten.length};
// The next draw of that window reads again (nothing behind was held for it to reuse); the server now answers 6.
const second=Promise.resolve(knownDraft(window4)).then(d=>d.workspace.revision,e=>e.code);
await tick();answers[1].resolve(rota(6));
out.second={answer:await second,...state()};
// A third draw meets 6 from the copy held: no read.
out.third={answer:(await knownDraft(window4)).workspace.revision,...state()};
// A plain whole read answered behind the known revision (a reply kept from before a save) asks once more, fresh.
known=7;scheduleCache.drafts.clear();wholeSeen.clear();draftReadIn='';
const plain=wholeRota('w');await tick();answers[2].resolve(rota(6));await tick();await tick();
out.retried={...state()};answers[3].resolve(rota(7));
out.plain={answer:(await plain).workspace.revision,...state()};
console.log(JSON.stringify(out));""")
    assert got == {
        'first': {'answer': 'ROTA_CHANGED', 'held': None, 'seen': False, 'warm': False, 'reads': 1, 'fresh': [True],
                  'pending': 0, 'forgotten': 1},
        'second': {'answer': 6, 'held': 6, 'seen': True, 'warm': True, 'reads': 2, 'fresh': [True, True], 'pending': 0},
        'third': {'answer': 6, 'held': 6, 'seen': True, 'warm': True, 'reads': 2, 'fresh': [True, True], 'pending': 0},
        'retried': {'held': None, 'seen': False, 'warm': False, 'reads': 4, 'fresh': [True, True, False, True], 'pending': 1},
        'plain': {'answer': 7, 'held': 7, 'seen': True, 'warm': True, 'reads': 4, 'fresh': [True, True, False, True],
                  'pending': 0},
    }


@pytest.mark.parametrize('changed', [False, True])
def test_window_parts_page_sessions_findings_and_coverage_and_reject_mixed_revisions(client_modules, changed):
    got = node(r"""
const sent=[],meta={workspace:{id:'w',revision:3,validation:{valid:false}},health:{fresh:true}},addDays=()=> '2026-10-11';
const partPath=(id,part,range,offset=0)=>`/api/workspaces/${id}/parts?part=${part}&${range}&offset=${offset}`;
async function get(path){sent.push(path);const q=new URL('https://example.test'+path).searchParams,
  shift=q.get('part')==='shifts',offset=Number(q.get('offset'));
return {revision:""" + ('offset?4:3' if changed else '3') + r""",limit:1,has_more:shift&&offset===0,
  coverage_has_more:!shift&&offset===0,items:shift?[{id:'s'+offset}]:offset?[]:[{code:'OPEN'}],
  coverage:shift?[]:[{shift_id:'s'+offset}]};}
""" + app_function(client_modules, 'readWindow') + r"""
const result=await readWindow(meta,['2026-10-04','2026-10-10']);console.log(JSON.stringify({result,sent}));""")
    assert len(got['sent']) == 4
    queries = [url.split('?', 1)[1] for url in got['sent']]
    assert all('start=2026-10-04&end=2026-10-11' in query for query in queries)
    assert {query.split('&')[0] + '&' + query.split('&')[-1] for query in queries} == {
        'part=shifts&offset=0', 'part=shifts&offset=1', 'part=validation&offset=0', 'part=validation&offset=1'}
    assert all(url.startswith('/api/workspaces/w/parts?') for url in got['sent'])
    if changed:
        assert got['result'] is None
    else:
        assert got['result'] == {'partial': True, 'health': {'fresh': True}, 'shifts': [{'id': 's0'}, {'id': 's1'}],
                                'wishes': [], 'workspace': {'id': 'w', 'revision': 3, 'validation': {
                                    'valid': False, 'findings': [{'code': 'OPEN'}], 'coverage': [{'shift_id': 's0'}, {'shift_id': 's1'}]}}}


@pytest.mark.parametrize(('code', 'status', 'expected'), [
    ('WORKSPACE_READ_WINDOW', 422, None),  # longer than the server's limit: read whole instead (null)
    ('WORKSPACE_READ_LIMIT', 422, 'WORKSPACE_READ_LIMIT'),
    ('FORBIDDEN', 403, 'FORBIDDEN'),
    ('INTERNAL_ERROR', 500, 'INTERNAL_ERROR'),
    ('WORKSPACE_READ_WINDOW', 400, 'WORKSPACE_READ_WINDOW'),  # only the server's 422 refusal is a window too long
])
def test_only_a_refused_window_length_falls_back_to_the_whole_read(client_modules, code, status, expected):
    got = node(f"const {{ApiError}}=await import({json.dumps((client_modules / 'api.js').as_uri())});" + r"""
const meta={workspace:{id:'w',revision:3}},addDays=()=> '2026-10-11';
const partPath=(id,part,range,offset=0)=>`/api/workspaces/${id}/parts?part=${part}&${range}&offset=${offset}`;
""" + f"const get=async()=>{{throw new ApiError({json.dumps(code)},'refused',{status});}};" + app_function(client_modules, 'readWindow') + r"""
const result=await readWindow(meta,['2026-10-04','2026-10-10']).then(r=>({read:r}),e=>({thrown:e.code}));
console.log(JSON.stringify(result));""")
    assert got == ({'read': None} if expected is None else {'thrown': expected})


@pytest.mark.parametrize('refused', ['shifts', 'validation'])
@pytest.mark.parametrize('window_first', [True, False])
@pytest.mark.parametrize(('code', 'status'), [
    (None, None),  # the other part reads: still read whole, after it answers
    ('FORBIDDEN', 403), ('INTERNAL_ERROR', 500), ('WORKSPACE_READ_LIMIT', 422),
    ('SESSION_CHANGED', 0), ('PAGE_LEFT', 0),
])
def test_a_refused_window_part_never_hides_the_other_parts_error_in_either_order(client_modules, refused, window_first, code, status):
    """Issue 2399 review: one part refused for its length waits for the other; that part's own error (a changed account, a
    left page, a refusal, a fault) fails the read whichever answers first, so no whole read starts for it."""
    other = 'validation' if refused == 'shifts' else 'shifts'
    got = node(f"const {{ApiError}}=await import({json.dumps((client_modules / 'api.js').as_uri())});" + r"""
const meta={workspace:{id:'w',revision:3}},addDays=()=> '2026-10-11',answers={};
const partPath=(id,part,range,offset=0)=>`/api/workspaces/${id}/parts?part=${part}&${range}&offset=${offset}`;
function get(path){const part=new URL('https://example.test'+path).searchParams.get('part');
  return new Promise((resolve,reject)=>{answers[part]={resolve,reject};});}
""" + app_function(client_modules, 'readWindow') + f"""
const [REFUSED,OTHER,CODE,STATUS,WINDOW_FIRST]=[{json.dumps(refused)},{json.dumps(other)},{json.dumps(code)},{json.dumps(status)},{json.dumps(window_first)}];
""" + r"""
let settled=null;const tick=()=>new Promise(r=>setTimeout(r,0));
readWindow(meta,['2026-10-04','2026-10-10']).then(r=>{settled={read:r};},e=>{settled={thrown:e.code};});
await tick();const asked=Object.keys(answers).sort();
const refuse=()=>answers[REFUSED].reject(new ApiError('WORKSPACE_READ_WINDOW','refused',422));
const answer=()=>CODE?answers[OTHER].reject(new ApiError(CODE,'',STATUS))
  :answers[OTHER].resolve({revision:3,limit:50,has_more:false,coverage_has_more:false,items:[],coverage:[]});
(WINDOW_FIRST?refuse:answer)();await tick();const early=settled;
(WINDOW_FIRST?answer:refuse)();await tick();
console.log(JSON.stringify({asked,early,settled}));""")
    outcome = {'thrown': code} if code else {'read': None}
    assert got['asked'] == ['shifts', 'validation']
    assert got['settled'] == outcome
    # A refused part waits for the other; another error fails the read at once.
    assert got['early'] == (None if window_first or not code else outcome)


@pytest.mark.parametrize(('window', 'superseded', 'whole_reads'), [
    (None, False, 1),  # refused (or changed meanwhile): read whole
    (None, True, 0),   # left or signed out while the window was read: nothing more is read
    ({'partial': True}, False, 0),
])
def test_the_schedule_reads_whole_only_for_the_page_still_shown(client_modules, window, superseded, whole_reads):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    step = cut(source, r'\n\s*(draftData = reuse \|\| await readWindow\(.*?draftData \|\|= await readDraft\(meta\.workspace\.id\);)\n')
    got = node(r"""
let renderSerial=1,draftData=null;const mySerial=1,reuse=null,pre=null,meta={workspace:{id:'w'}},planDay='2026-10-04',ws=6,wholeReads=[];
const periodNow=()=>({days:['2026-10-04','2026-10-10']}),rotaFailed=e=>e;
""" + f"const WINDOW={json.dumps(window)},SUPERSEDED={json.dumps(superseded)};" + r"""
const readWindow=async()=>{if(SUPERSEDED)renderSerial++;return WINDOW;};
const readDraft=async id=>{wholeReads.push(id);return {whole:id};};
async function load(){""" + step + r"""
return 'drawn';}
const out=await load();console.log(JSON.stringify({out:out||null,wholeReads,draftData}));""")
    assert got['wholeReads'] == ['w'] * whole_reads
    assert got['out'] == (None if superseded else 'drawn')
    assert got['draftData'] == (window or (None if superseded else {'whole': 'w'}))


def test_month_layout_overlaps_the_current_draft_window_and_is_awaited_once(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    window = cut(source, r'earlyPubCache\.set\(rk, p\);\s*\}\s*\}\s*(.*?)\n    const whole = draftData')
    layout = cut(source, r'\n\s*(const \[layouts, , yearMod\] = await .*?if \(mySerial !== renderSerial\)\s*return;)')
    got = node(r"""
const tick=()=>new Promise(resolve=>setImmediate(resolve));
async function run(mode){
  const calls=[],gate=Promise.withResolvers(),mySerial=1;
  let renderSerial=mode==='stale'?2:1,draftData=null,style;
  const schedView=mode==='week'?'week':'month',tabs=mode==='classic'?null:{view:{layout:schedView,monthShow:mode}},
    windowFirst=()=>mode!=='ineligible',meta={workspace:{id:'w'}},pre=null,ws=0,planDay='2027-03-03',
    periodNow=()=>({days:[planDay]}),windowKey=()=>planDay,keptAt=planDay,scheduleEpoch=1,windowCuts=0,
    data={partial:true},keptWindow=mode==='cached'?Promise.resolve({data}):null,
    partial=d=>d.partial,behindKnown=()=>false,scheduleCache={windows:new Map()},knownDraft=d=>d,rotaFailed=e=>e;
  const readWindow=()=>{calls.push('window');return gate.promise;},
    layoutsCode={load:async()=>{calls.push('module');return 'loaded';}},
    loadStyle=file=>{calls.push(file);return (style??=Promise.withResolvers()).promise;};
  async function draw(){
""" + window + r"""
    if(['week','classic','rows','ineligible','cached'].includes(mode))return 'other';
""" + layout + r"""
    return layouts;
  }
  const done=draw().catch(e=>e.message);
  await tick();
  const held=calls.slice().sort();
  if(mode==='left')renderSerial++;
  if(['left','failed'].includes(mode))style?.reject(new Error('style failed'));
  else style?.resolve();
  await tick(); // A rejected stylesheet must have a handler even while the window is pending.
  gate.resolve(data);
  await tick();
  style?.resolve();
  const result=await done;
  return [mode,[held,calls.sort(),result]];
}
const modes=['names','failed','left','stale','rows','week','classic','ineligible','cached'];
console.log(JSON.stringify(Object.fromEntries(await Promise.all(modes.map(run)))));
""")
    both = ['module', 'wb_layouts.css', 'window']
    assert got['names'] == [both, both, 'loaded']
    assert got['failed'] == [both, both, 'style failed']
    assert got['left'] == [both, both, None]
    assert got['stale'] == [['window'], ['window'], None]
    for mode in ('rows', 'week', 'classic', 'ineligible'):
        assert got[mode] == [['window'], ['window'], 'other']
    assert got['cached'] == [[], [], 'other']


@pytest.mark.parametrize(('held', 'change', 'expected'), [
    (None, {'scope': 'workspace', 'id': 'w', 'workspace': {'revision': 3}}, False),
    ({'workspace': {'revision': 3}}, {'scope': 'workspace', 'id': 'w', 'workspace': {'revision': 3}}, True),
    ({'workspace': {'revision': 4}}, {'scope': 'workspace', 'id': 'w', 'workspace': {'revision': 3}}, True),
    ({'workspace': {'revision': 2}}, {'scope': 'workspace', 'id': 'w', 'workspace': {'revision': 3}}, False),
    ({'partial': True, 'workspace': {'revision': 4}}, {'scope': 'workspace', 'id': 'w', 'workspace': {'revision': 3}}, False),
    ({'workspace': {'revision': 4}}, {'scope': 'workspace', 'id': 'other', 'workspace': {'revision': 3}}, False),
    ({'workspace': {'revision': 4}}, {'scope': 'rules', 'id': 'w', 'workspace': {'revision': 3}}, False),
    ({'workspace': {'revision': 4}}, {'scope': 'workspace', 'id': 'w'}, False),
    ({'workspace': {'revision': 4}}, {'scope': 'workspace', 'id': 'w', 'workspace': {'revision': 0}}, False),
])
def test_only_a_whole_draft_that_already_includes_a_live_change_can_ignore_it(client_modules, held, change, expected):
    got = node(f"const scheduleCache={{drafts:new Map([['w',{json.dumps(held)}]])}};" +
               "const remoteEdit=c=>c.scope==='workspace'?c:null;" + app_function(client_modules, 'heldAlready') +
               f"console.log(JSON.stringify(heldAlready({json.dumps(change)}))); ")
    assert got is expected


REPLAY_IO = r"""
const handlers=new Map(),messages=[],calls=[],CSS={escape:s=>s};
class Element {
  constructor(){this.localName='button';this.attrs={'data-assignment':'a'};this.dataset={};this.isConnected=true;this.classes=[];
    this.classList={contains:c=>this.classes.includes(c)};}
  closest(s){
    if(s===WINDOW_ONLY)return this.windowOnly?this:null;
    if(s==='.pchip-more')return this.chipMenu?this:null;
    if(s==='button'&&this.ruleMark)return null;
    return this;
  }
  matches(s){
    if(this.ruleMark&&s.startsWith('[data-rk-pin='))return true;
    return s.split(',').some(p=>p.startsWith('.')&&this.classes.includes(p.slice(1)));
  }
  querySelector(s){return s==='.pchip-more'?{dispatchEvent:e=>calls.push('menu '+e.type)}:null;}
  hasAttribute(a){return a in this.attrs;}getAttribute(a){return this.attrs[a];}
  focus(){calls.push('focus');}click(){calls.push('click');}dispatchEvent(e){calls.push(e.type);}
  getBoundingClientRect(){return {left:10,bottom:20};}
}
class MouseEvent {constructor(type,options={}){this.type=type;Object.assign(this,options);}
  preventDefault(){this.prevented=true;}stopImmediatePropagation(){this.stopped=true;}}
class KeyboardEvent extends MouseEvent {}
const original=new Element(),view={addEventListener:(t,f)=>handlers.set(t,f),contains:()=>true,querySelectorAll:()=>[original],hasAttribute:()=>false};
let current=new Element(),pending,answer,loads=0;
const document={querySelector:()=>({querySelector:()=>current,querySelectorAll:()=>current?[current]:[]})},afterWired=(_,f)=>f(),
  focusSpot=()=>({key:'add',nth:0}),sameKey=()=>current?[current]:[],notify=(...v)=>messages.push(v);
function load(pressed,replay){loads++;pending=new Promise(r=>{answer=r;}).then(()=>{replay();return true;});return pending;}
function send(type,options={}){const e=type==='keydown'?new KeyboardEvent(type,options):new MouseEvent(type,options);
  e.target=original;handlers.get(type)(e);return {prevented:!!e.prevented,stopped:!!e.stopped};}
"""


def replay_code(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    constants = cut(source, r'\n(const WHOLE_USE = .*?)\nfunction onWholeUse\(')
    return constants + REPLAY_IO + app_function(client_modules, 'onWholeUse') + "\nonWholeUse(view,'#schedule-view',WHOLE_USE,load);\n"


@pytest.mark.parametrize(('event', 'options', 'actions', 'message'), [
    ('click', {}, ['focus', 'click'], []),
    ('dblclick', {}, ['focus', 'dblclick'], []),
    ('contextmenu', {}, ['focus', 'contextmenu'], []),
    ('keydown', {'key': 'x'}, ['focus', 'keydown'], []),
    ('keydown', {'key': 'ContextMenu'}, ['focus', 'keydown'], []),
    ('keydown', {'key': 'F10', 'shiftKey': True}, ['focus', 'keydown'], []),
    ('dragstart', {}, ['focus'], [['Whole rota loaded · drag again', 'info']]),
])
def test_whole_use_waits_and_replays_each_action_once_despite_repeat_presses(client_modules, event, options, actions, message):
    got = node(replay_code(client_modules) + f"const first=send({json.dumps(event)},{json.dumps(options)});" + r"""
send('click');send('contextmenu');const before=[...calls];answer();await pending;
console.log(JSON.stringify({first,before,loads,calls,messages}));""")
    assert got == {'first': {'prevented': True, 'stopped': True}, 'before': [], 'loads': 1, 'calls': actions, 'messages': message}


@pytest.mark.parametrize('key', ['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown', 'Home', 'End', 'Tab', 'Escape', 'Enter', ' '])
def test_focus_and_native_button_keys_do_not_start_a_whole_read_on_keydown(client_modules, key):
    got = node(replay_code(client_modules) + f"const event=send('keydown',{{key:{json.dumps(key)}}});" +
               "console.log(JSON.stringify({event,loads,calls}));")
    assert got == {'event': {'prevented': False, 'stopped': False}, 'loads': 0, 'calls': []}


@pytest.mark.parametrize(('action', 'event', 'options', 'calls'), [
    ('ruleMark', 'keydown', {'key': 'Enter', 'shiftKey': True}, ['focus', 'keydown']),
    ('chipMenu', 'click', {}, ['focus', 'menu click']),
])
def test_rule_enter_and_the_chip_menu_replay_on_the_new_control(client_modules, action, event, options, calls):
    got = node(replay_code(client_modules) +
               f"original.{action}=true;const first=send({json.dumps(event)},{json.dumps(options)});" + r"""
send('click');const before=[...calls];answer();await pending;
console.log(JSON.stringify({first,before,loads,calls}));""")
    assert got == {'first': {'prevented': True, 'stopped': True}, 'before': [], 'loads': 1, 'calls': calls}


@pytest.mark.parametrize('modifier', ['ctrlKey', 'metaKey', 'altKey'])
def test_modified_x_is_left_to_the_browser(client_modules, modifier):
    got = node(replay_code(client_modules) + f"const event=send('keydown',{{key:'x',{modifier}:true}});" +
               "console.log(JSON.stringify({event,loads}));")
    assert got == {'event': {'prevented': False, 'stopped': False}, 'loads': 0}


def test_window_only_overflow_does_not_load_whole(client_modules):
    got = node(replay_code(client_modules) + r"""
original.windowOnly=true;const event=send('click');console.log(JSON.stringify({event,loads,calls}));""")
    assert got == {'event': {'prevented': False, 'stopped': False}, 'loads': 0, 'calls': []}


def test_a_target_missing_after_the_read_is_said_and_never_replayed(client_modules):
    got = node(replay_code(client_modules) + r"""
send('click');current=null;answer();await pending;console.log(JSON.stringify({loads,calls,messages}));""")
    assert got == {'loads': 1, 'calls': [], 'messages': [['This duty is no longer in the rota.', 'info']]}


def test_a_toolbar_action_is_refound_before_its_busy_label_changes(client_modules):
    got = node(replay_code(client_modules) + r"""
original.attrs={};send('click');original.textContent='Loading';answer();await pending;
console.log(JSON.stringify({loads,calls,messages}));""")
    assert got == {'loads': 1, 'calls': ['focus', 'click'], 'messages': []}


def test_a_press_is_replayed_on_the_same_kind_of_control_among_those_naming_its_session(client_modules):
    # One session draws its open place (a gap) and an assignment chip, both naming it: the gap pressed is the gap replayed.
    got = node(replay_code(client_modules) + r"""
const control=(classes,attrs,name)=>{const n=new Element();n.classes=classes;n.attrs=attrs;n.focus=()=>calls.push(name+' focus');
  n.dispatchEvent=e=>calls.push(name+' '+e.type);return n;};
original.classes=['gap'];original.attrs={'data-shift':'s','data-open':'fill'};
view.querySelectorAll=()=>[control(['pchip'],{'data-shift':'s'},'old chip'),original];
const chip=control(['pchip'],{'data-shift':'s'},'chip'),gap=control(['gap'],{'data-shift':'s','data-open':'fill'},'gap');
document.querySelector=()=>({querySelectorAll:()=>[chip,gap]});
send('click');answer();await pending;console.log(JSON.stringify({loads,calls,messages}));""")
    assert got == {'loads': 1, 'calls': ['gap focus', 'gap click'], 'messages': []}


@pytest.mark.parametrize('modifier', ['ctrlKey', 'metaKey', 'shiftKey'])
def test_a_deferred_click_keeps_the_modifier_that_selects_instead_of_opening(client_modules, modifier):
    got = node(replay_code(client_modules) + r"""
const replayed=[];
const record=e=>replayed.push({ctrlKey:!!e.ctrlKey,metaKey:!!e.metaKey,shiftKey:!!e.shiftKey});
// HTMLElement.click() generates a click without keyboard modifiers.
current.click=()=>record({});current.dispatchEvent=record;
""" + f"send('click',{{{modifier}:true}});" + r"""
answer();await pending;console.log(JSON.stringify({loads,replayed}));""")
    assert got == {'loads': 1, 'replayed': [{key: key == modifier for key in ('ctrlKey', 'metaKey', 'shiftKey')}]}


def test_a_press_on_another_control_while_the_whole_rota_loads_runs_instead_and_the_same_control_once(client_modules):
    # A duty chip, then a gap (twice), before the read answers: the gap waits for that read and runs, the chip does not.
    got = node(replay_code(client_modules) + r"""
const control=(classes,attrs,name)=>{const n=new Element();n.classes=classes;n.attrs=attrs;n.focus=()=>calls.push(name+' focus');
  n.dispatchEvent=e=>calls.push(name+' '+e.type);return n;};
original.classes=['pchip'];const gap=control(['gap'],{'data-shift':'s','data-open':'fill'},'old gap');
view.querySelectorAll=s=>s.includes('data-assignment')?[original]:[gap];
const chip=control(['pchip'],{'data-assignment':'a'},'chip'),gapNow=control(['gap'],{'data-shift':'s','data-open':'fill'},'gap');
document.querySelector=()=>({querySelectorAll:s=>s.includes('data-assignment')?[chip]:[gapNow]});
const press=n=>{const e=new MouseEvent('click');e.target=n;handlers.get('click')(e);return !!e.prevented;};
const kept=[press(original),press(gap),press(gap)];answer();await pending;
console.log(JSON.stringify({kept,loads,calls,messages}));""")
    assert got == {'kept': [True, True, True], 'loads': 2, 'calls': ['gap focus', 'gap click'], 'messages': []}


COMBINED_IO = r"""
const handlers=new Map(),tbarHandlers=new Map(),messages=[],calls=[],CSS={escape:s=>s};
class Element {
  constructor(name=''){this.name=name;this.localName='button';this.attrs={};this.dataset={};this.isConnected=true;this.classes=[];
    this.classList={contains:c=>this.classes.includes(c)};}
  closest(s){
    if(s===WINDOW_ONLY)return this.windowOnly?this:null;
    if(s==='.pchip-more')return this.chipMenu?this:null;
    if(s==='button'&&this.nonButton)return null;
    return this;
  }
  matches(s){return s.split(',').some(p=>p.startsWith('.')&&this.classes.includes(p.slice(1)));}
  querySelector(){return null;}
  hasAttribute(a){return a in this.attrs;}getAttribute(a){return this.attrs[a];}
  focus(){calls.push(this.name+' focus');}dispatchEvent(e){calls.push(this.name+' '+e.type);}
  getBoundingClientRect(){return {left:10,bottom:20};}
}
class MouseEvent {constructor(type,options={}){this.type=type;Object.assign(this,options);}
  preventDefault(){this.prevented=true;}stopImmediatePropagation(){this.stopped=true;}}
class KeyboardEvent extends MouseEvent {}
const control=(classes,attrs,name)=>{const n=new Element(name);n.classes=classes;n.attrs=attrs;return n;};
const chip=control(['pchip'],{'data-assignment':'a'},'old chip'),
  gap=control(['gap'],{'data-shift':'s2','data-open':'fill'},'old gap'),
  lock=control(['wk-lock'],{'data-shift':'s1'},'old lock'),
  agAdd=control(['ag-add'],{},'old ag-add'),
  other=control(['pchip'],{'data-assignment':'b'},'old other'),
  tbarAdd=control(['add-session'],{},'old tbar-add'),
  autoBtn=control(['auto-button'],{},'auto');
const now={
  chip:control(['pchip'],{'data-assignment':'a'},'chip'),
  gap:control(['gap'],{'data-shift':'s2','data-open':'fill'},'gap'),
  lock:control(['wk-lock'],{'data-shift':'s1'},'lock'),
  agAdd:control(['ag-add'],{},'ag-add'),
  other:control(['pchip'],{'data-assignment':'b'},'other'),
  tbarAdd:control(['add-session'],{},'tbar-add'),
};
const viewNodes=[chip,gap,lock,agAdd,other];
const viewAttrs={},tbarAttrs={};
const panel={
  addEventListener:(t,f)=>handlers.set(t,f),
  contains:n=>viewNodes.includes(n),
  setAttribute(k,v=''){viewAttrs[k]=v;if(k==='aria-busy')this.busy=true;},
  removeAttribute(k){delete viewAttrs[k];if(k==='aria-busy')this.busy=false;},
  hasAttribute:k=>k in viewAttrs,
  querySelectorAll:s=>s.includes('data-assignment="a"')?[chip]:s.includes('data-assignment="b"')?[other]:s.includes('data-shift="s2"')?[gap]:[lock],
  busy:false,
};
const tbar={
  addEventListener:(t,f)=>tbarHandlers.set(t,f),
  contains:n=>n===tbarAdd,
  hasAttribute:k=>k in tbarAttrs,
  querySelectorAll:()=>[tbarAdd],
};
const newView={
  querySelectorAll:s=>s.includes('data-assignment="a"')?[now.chip]:s.includes('data-assignment="b"')?[now.other]:s.includes('data-shift="s2"')?[now.gap]:[now.lock],
};
const newTbar={querySelectorAll:()=>[now.tbarAdd]};
const w={id:'w',content_revision:1},schedSubPage=()=>'';
let planDay='2026-10-04',schedView='week',plannerMemo={id:'w'},latestRender=Promise.resolve();
let renderSerial=1,workspaceId='w',view='schedule',reads=0,redraws=0,busied=0,released=0,cached=false,redrawn=false,answer;
let step;
const openingStep=()=>step,reviewRun=(...a)=>a.join('|'),reviewRuns=new Map(),dropRun=()=>{step=undefined;dropped++;},stepReads=new Map();let dropped=0;
const mySerial=renderSerial,wholeSeen=new Set(),announced=[],errors=[],toasts=[],retries=[],busyButtons=[];
const held=()=>cached?{workspace:w}:null;
async function wholeRota(){reads++;await new Promise(done=>{answer=done;});cached=true;}
async function redraw(){redraws++;renderSerial++;redrawn=true;}
const document={
  activeElement:null,
  querySelector:s=>s==='#schedule-view'?(redrawn?newView:panel):s==='.planner-toolbar'?(redrawn?newTbar:tbar):null,
};
const say=s=>announced.push(s),
  setScheduleBusy=(p,on)=>{if(!p)return;if(on)p.setAttribute('aria-busy','true');else p.removeAttribute('aria-busy');},
  busy=b=>{busied++;busyButtons.push(b.name||'');b.disabled=true;return ()=>{released++;b.disabled=false;};},
  openCardTarget=()=>null,showHoverOn=()=>{},reportError=e=>errors.push(e.message),
  notify=(...v)=>messages.push(v),sessionChanged=()=>false,couldntLoad=what=>'Couldn’t load '+what+'.',
  afterWired=(_,f)=>f(),
  focusSpot=(root,n)=>({key:root===tbar?'tbar-add':'ag-add',nth:0}),
  sameKey=(root,key)=>key==='tbar-add'?[now.tbarAdd]:[now.agAdd];
const press=(n,type='click')=>{const e=new MouseEvent(type);e.target=n;handlers.get(type)(e);};
const pressTbar=(n=tbarAdd,type='click')=>{const e=new MouseEvent(type);e.target=n;tbarHandlers.get(type)(e);};
"""


def combined_load_code(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    constants = cut(source, r'\n(const WHOLE_USE = .*?)\nfunction onWholeUse\(')
    loader = cut(source, r'\n    (let loadingWhole = .*?\n    const readWhole = async .*?\n    \};)\n')
    return (constants + COMBINED_IO + app_function(client_modules, 'onWholeUse') + '\n' + loader +
            "\nonWholeUse(panel,'#schedule-view',WHOLE_USE,loadWhole);\n"
            "onWholeUse(tbar,'.planner-toolbar','.add-session',loadWhole);\n")


@pytest.mark.parametrize(('steps', 'ran', 'busy_names'), [
    # Second non-write schedule press replaces the first even though both are buttons (one read, latest wins).
    ("press(chip);press(gap);", ['gap focus', 'gap click'], ['old chip', 'old gap']),
    # Rota tools choice followed by a schedule button press: the schedule press wins.
    ("loadWhole(null,()=>calls.push('tools'));press(chip);", ['chip focus', 'chip click'], ['old chip']),
    # Schedule press followed by a Rota tools choice: the Rota tools choice wins.
    ("press(chip);loadWhole(null,()=>calls.push('tools'));", ['tools'], ['old chip']),
    # Write/drag pressed while a schedule choice waits only shows the busy wait and never replaces it.
    ("press(chip);press(lock);", ['chip focus', 'chip click'], ['old chip', 'old lock']),
    ("press(chip);press(agAdd);", ['chip focus', 'chip click'], ['old chip', 'old ag-add']),
    ("press(chip);press(other,'dragstart');", ['chip focus', 'chip click'], ['old chip', 'old other']),
    ("press(chip);pressTbar();", ['chip focus', 'chip click'], ['old chip', 'old tbar-add']),
    # Write pressed while a Rota tools or Submit choice waits (including toolbar Add session without data-whole-loading on tbar, and Auto-schedule).
    ("loadWhole(null,()=>calls.push('tools'));press(lock);", ['tools'], ['old lock']),
    ("loadWhole(null,()=>calls.push('submit'));pressTbar();", ['submit'], ['old tbar-add']),
    ("loadWhole(null,()=>calls.push('submit'));loadWhole(autoBtn,()=>calls.push('auto'),true);", ['submit'], ['auto']),
    # A waiting write is never displaced by a later schedule press or Rota tools choice (same surface or cross-surface).
    ("press(lock);press(chip);", ['lock focus', 'lock click'], ['old lock', 'old chip']),
    ("press(lock);loadWhole(null,()=>calls.push('tools'));", ['lock focus', 'lock click'], ['old lock']),
    ("pressTbar();press(chip);", ['tbar-add focus', 'tbar-add click'], ['old tbar-add', 'old chip']),
    ("pressTbar();loadWhole(null,()=>calls.push('tools'));", ['tbar-add focus', 'tbar-add click'], ['old tbar-add']),
    # Toolbar Add session pressed when idle runs normally once the whole rota loads.
    ("pressTbar();", ['tbar-add focus', 'tbar-add click'], ['old tbar-add']),
])
def test_schedule_toolbar_and_rota_tools_share_waiting_choice_and_protect_writes(client_modules, steps, ran, busy_names):
    got = node(combined_load_code(client_modules) + steps + r"""
const p=loadingWhole;answer();await p;
console.log(JSON.stringify({reads,calls,messages,errors,busyButtons,releasedEqual:released===busied,panelBusy:panel.busy}));""")
    assert got == {
        'reads': 1, 'calls': ran, 'messages': [], 'errors': [],
        'busyButtons': busy_names, 'releasedEqual': True, 'panelBusy': False,
    }


def test_repressing_a_schedule_control_after_rota_tools_displaced_it_selects_it_again(client_modules):
    # Cross-source edge case: schedule chip A -> Rota tools choice -> schedule chip A again while still loading.
    got = node(combined_load_code(client_modules) + r"""
press(chip);
const disabledAfterFirst=chip.disabled;
loadWhole(null,()=>calls.push('tools'));
const disabledAfterTools=chip.disabled,panelBusyAfterTools=panel.busy;
await Promise.resolve();
press(chip);
const p=loadingWhole;answer();await p;
console.log(JSON.stringify({
  disabledAfterFirst,disabledAfterTools,panelBusyAfterTools,
  reads,calls,messages,errors,releasedEqual:released===busied,panelBusy:panel.busy,
}));""")
    assert got == {
        'disabledAfterFirst': True, 'disabledAfterTools': False, 'panelBusyAfterTools': True,
        'reads': 1, 'calls': ['chip focus', 'chip click'], 'messages': [], 'errors': [],
        'releasedEqual': True, 'panelBusy': False,
    }


@pytest.mark.parametrize('reading', [True, False], ids=['rota', 'review'])
@pytest.mark.parametrize('steps', ["loadWhole(autoBtn,()=>calls.push('auto'),true);", "pressTbar();", "press(lock);",
                                   "press(other,'dragstart');"])
def test_a_submit_still_opening_holds_every_write_and_lets_it_go_with_its_end(client_modules, steps, reading):
    """From the press to the dialog or the words, in both reads: a write shows the wait, starts no load and never runs
    later; when the step ends its button is back and the same press works."""
    got = node(combined_load_code(client_modules) + f"let end;step=new Promise(done=>{{end=done;}});if({json.dumps(reading)})stepReads.set('w',step);"
               + steps + r"""
const during={reads,busied,said:messages.length,loading:!!loadingWhole};
await Promise.resolve();step=undefined;stepReads.clear();end();await new Promise(done=>setTimeout(done));
const after={calls:[...calls],reads,releasedEqual:released===busied};
""" + steps + r"""
const p=loadingWhole;answer();await p;
console.log(JSON.stringify({during,after,dropped,again:reads}));""")
    assert got == {'during': {'reads': 0, 'busied': 1, 'said': 0, 'loading': False},
                   'after': {'calls': [], 'reads': 0, 'releasedEqual': True}, 'dropped': 0, 'again': 1}


LOAD_IO = r"""
const w={id:'w',content_revision:1},schedSubPage=()=>'';let planDay='2026-10-04',schedView='week',plannerMemo={id:'w'},latestRender=Promise.resolve();
const WHOLE_LOADING='Loading the whole rota…',wholeSeen=new Set(),panel={
  setAttribute(key){if(key==='aria-busy')this.busy=true;},removeAttribute(key){if(key==='aria-busy')this.busy=false;},busy:false},announced=[],errors=[],toasts=[],retries=[];
let renderSerial=1,workspaceId='w',view='schedule',reads=0,redraws=0,replays=0,released=0,busied=0,opened=null,chip=null;
const mySerial=renderSerial,openingStep=()=>undefined,stepReads=new Map();
const document={activeElement:null,querySelector:s=>s==='#schedule-view'?panel:chip},CSS={escape:s=>s},
  say=s=>announced.push(s),busy=()=>{busied++;return ()=>{released++;};},
  setScheduleBusy=(p,on)=>{if(!p)return;if(on)p.setAttribute('aria-busy','true');else p.removeAttribute('aria-busy');},
  openCardTarget=()=>opened,showHoverOn=()=>{shown++;},reportError=e=>errors.push(e.message),
  notify=(words,tone,action)=>{toasts.push([words,tone]);if(action)retries.push(action);},sessionChanged=()=>false,couldntLoad=what=>'Couldn’t load '+what+'.';
let shown=0,focused=0;
async function redraw(){redraws++;renderSerial++;document.activeElement=null;}
"""


def load_code(client_modules):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    return LOAD_IO + cut(source, r'\n    (let loadingWhole = .*?\n    const readWhole = async .*?\n    \};)\n')


@pytest.mark.parametrize('pressed', [False, True])
@pytest.mark.parametrize('outcome', ['read', 'kept', 'failed', 'left', 'action_failed'])
def test_loading_whole_releases_busy_state_and_distinguishes_read_and_action_failures(client_modules, pressed, outcome):
    got = node(load_code(client_modules) + f"const outcome={json.dumps(outcome)};" + r"""
let cached=outcome==='kept';const held=()=>cached?{workspace:w}:null;
async function wholeRota(){reads++;if(outcome==='failed')throw new Error('read failure');if(outcome==='left')workspaceId='other';cached=true;}
const replay=()=>{replays++;if(outcome==='action_failed')throw new Error('action failure');};
""" + f"const ok=await loadWhole({'{}' if pressed else 'null'},replay);" + r"""
console.log(JSON.stringify({ok,reads,redraws,replays,released,busied,busy:panel.busy,announced,errors,toasts,seen:wholeSeen.has('w')}));""")
    successful = outcome not in ('failed', 'left')
    assert got == {'ok': successful, 'reads': 0 if outcome == 'kept' else 1,
                   'redraws': int(successful), 'replays': int(successful), 'released': int(pressed), 'busied': int(pressed),
                   'busy': False, 'announced': ['Loading the whole rota…'] + (['Ready to edit'] if successful else []),
                   'errors': ['action failure'] if outcome == 'action_failed' else [],
                   'toasts': [['Couldn’t load the whole rota.', 'error']] if outcome == 'failed' else [],
                   'seen': outcome == 'kept'}


@pytest.mark.parametrize(('change', 'expected'), [
    ('', {'ok': True, 'replays': 1, 'toasts': []}),
    ('day', {'ok': True, 'replays': 0, 'toasts': [['The view changed while the rota loaded · press again.', 'info']]}),
    ('layout', {'ok': True, 'replays': 0, 'toasts': [['The view changed while the rota loaded · press again.', 'info']]}),
    ('content', {'ok': True, 'replays': 0, 'toasts': [['The rota changed while it loaded · press again.', 'info']]}),
    ('window', {'ok': False, 'replays': 0, 'toasts': [['The rota changed while it loaded · press again.', 'info']]}),
])
def test_a_press_is_never_replayed_on_another_period_or_on_sessions_changed_while_it_loaded(client_modules, change, expected):
    got = node(load_code(client_modules) + f"const change={json.dumps(change)};" + r"""
let rota=null;const held=()=>rota;
async function wholeRota(){reads++;rota={workspace:{...w,content_revision:change==='content'?2:1}};
  if(change==='day')planDay='2026-10-11';if(change==='layout')schedView='day';if(change==='window')plannerMemo={id:'w',window:{}};}
const ok=await loadWhole(null,()=>{replays++;});console.log(JSON.stringify({ok,replays,toasts}));""")
    assert got == expected


@pytest.mark.parametrize('fails', [False, True])
def test_a_choice_made_while_the_whole_rota_loads_waits_for_that_read_and_the_latest_runs(client_modules, fails):
    got = node(load_code(client_modules) + f"const fails={json.dumps(fails)};" + r"""
let cached=false,answer;const held=()=>cached?{workspace:w}:null,ran=[];
async function wholeRota(){reads++;await new Promise(done=>{answer=done;});if(fails)throw new Error('read failure');cached=true;}
const first=loadWhole(null,()=>ran.push('first')),second=loadWhole(null,()=>ran.push('second')),again=loadWhole(null,()=>ran.push('second'));
answer();const ok=await Promise.all([first,second,again]);
console.log(JSON.stringify({ok,reads,redraws,ran,same:first===second&&second===again,toasts}));""")
    assert got == {'ok': [not fails] * 3, 'reads': 1, 'redraws': int(not fails), 'ran': [] if fails else ['second'],
                   'same': True, 'toasts': [['Couldn’t load the whole rota.', 'error']] if fails else []}



@pytest.mark.parametrize('overtaken', [False, True])
def test_a_failed_whole_reads_retry_acts_only_while_its_page_is_the_newest_draw(client_modules, overtaken):
    """The failed read's Retry belongs to the page that failed: pressed after a newer draw replaced that page, it draws
    the page again and neither reads nor runs the waiting choice for the old one."""
    got = node(load_code(client_modules) + f"const overtaken={json.dumps(overtaken)};" + r"""
let cached=false;const held=()=>cached?{workspace:w}:null,ran=[];
async function wholeRota(){reads++;if(reads===1)throw new Error('read failure');cached=true;}
const ok=await loadWhole(null,()=>ran.push('choice'));
if(overtaken)renderSerial++;  // a newer draw (a live update) replaced the page the toast was raised on
await retries[0].run();
console.log(JSON.stringify({ok,retries:retries.length,reads,redraws,ran}));""")
    assert got == {'ok': False, 'retries': 1, 'reads': 1 if overtaken else 2, 'redraws': 1,
                   'ran': [] if overtaken else ['choice']}


def test_a_retry_on_an_overtaken_page_says_to_press_the_waiting_choice_again(client_modules):
    """The overtaken page's Retry draws the page again and never runs the old page's waiting choice: it says so, so that
    choice is pressed again on the page drawn now, never dropped in silence."""
    got = node(load_code(client_modules) + r"""
let cached=false;const held=()=>cached?{workspace:w}:null,ran=[];
async function wholeRota(){reads++;if(reads===1)throw new Error('read failure');cached=true;}
await loadWhole(null,()=>ran.push('choice'));
renderSerial++;  // a newer draw (a live update) replaced the page the toast was raised on
await retries[0].run();
console.log(JSON.stringify({reads,redraws,ran,toasts}));""")
    assert got == {'reads': 1, 'redraws': 1, 'ran': [],
                   'toasts': [['Couldn’t load the whole rota.', 'error'], ['The schedule was refreshed · press again.', 'info']]}


def test_an_overtaken_retry_pressed_on_another_page_says_nothing_of_the_schedule(client_modules):
    # An error with Retry stays a while after a page change: its notice belongs to this rota's schedule only.
    got = node(load_code(client_modules) + r"""
let cached=false;const held=()=>cached?{workspace:w}:null,ran=[];
async function wholeRota(){reads++;if(reads===1)throw new Error('read failure');cached=true;}
await loadWhole(null,()=>ran.push('choice'));
renderSerial++;view='people';
await retries[0].run();
console.log(JSON.stringify({reads,redraws,ran,toasts}));""")
    assert got == {'reads': 1, 'redraws': 1, 'ran': [], 'toasts': [['Couldn’t load the whole rota.', 'error']]}

@pytest.mark.parametrize(('mode', 'available', 'expected'), [
    ('focus', True, {'shown': 1, 'focused': 1, 'sameFocus': True}),
    ('hover', True, {'shown': 1, 'focused': 0, 'sameFocus': False}),
    ('left', True, {'shown': 0, 'focused': 0, 'sameFocus': False}),
    ('focus', False, {'shown': 0, 'focused': 0, 'sameFocus': True}),
])
def test_an_open_name_card_is_restored_on_the_redrawn_chip_without_stealing_focus(client_modules, mode, available, expected):
    got = node(load_code(client_modules) + f"const mode={json.dumps(mode)};" + r"""
let cached=false;const held=()=>cached?{workspace:w}:null,wholeRota=async()=>{cached=true;};opened={matches:()=>true,dataset:{assignment:'a'}};
if(mode==='focus')document.activeElement=opened;
""" + (r"""chip={matches:()=>mode==='hover',focus(){focused++;document.activeElement=chip;}};""" if available else '') + r"""
await loadWhole();console.log(JSON.stringify({shown,focused,sameFocus:document.activeElement===chip}));""")
    assert got == expected


@pytest.mark.parametrize('whole', [False, True])
def test_card_totals_and_rest_require_whole_data_but_other_same_day_duties_stay_visible(client_modules, whole):
    from .test_client_autoschedule_live import GLOBALS
    from .test_client_planner_facts import A, B, OTHER_CLINIC

    source = (client_modules / 'planner_week.js').read_text(encoding='utf-8')
    person_facts = (cut(source, r'\nexport (function workLines\(.*?\n\})\n') + '\n'
                    + cut(source, r'\n    (function personFacts\(s, pid\) \{.*?\n    \})\n'))
    got = node(GLOBALS + f"const m=await import({json.dumps((client_modules / 'planner_week.js').as_uri())});" +
               f"const rota={json.dumps([A, B, OTHER_CLINIC])},hooks={{windowOnly:{json.dumps(not whole)}}};" + r"""
const {attendance,workFacts}=m,facts=new Map(),dayOf=s=>s.start.slice(0,10),weekFrom=0,line=(...v)=>v,time=()=> '08:00';
for(const s of rota)s.type_snapshot={name:'Duty'};
""" + person_facts + "\nconsole.log(JSON.stringify(personFacts(rota[1],'p1')));")
    assert got == ([['info', '16 h this week · 16 h this rota', 'Rested 24 h']] if whole else []) + [
        ['info', 'Also today', 'Duty 08:00']]


@pytest.mark.parametrize('source', ['window', 'held', 'drawn'])
def test_top_bar_actions_receive_whole_data_from_the_drawn_or_held_copy_or_one_read(client_modules, source):
    compiled = (client_modules / 'app.js').read_text(encoding='utf-8')
    with_draft = cut(compiled, r'\n    (const withDraft = .*?;)\n')
    got = node(f"const source={json.dumps(source)};" + r"""
let reads=0;const w={id:'w'},full={workspace:{revision:4},shifts:['whole']},
  whole=source==='drawn'?full:null,windowDraft=source==='window',readDraft=async()=>{reads++;return full;},
  held=()=>source==='drawn'||(!windowDraft||reads)?full:null,reportError=e=>{throw e;},stepWait=()=>undefined;
async function loadWhole(_,act){await readDraft();return act();}
""" + with_draft + r"""
const used=await withDraft(d=>({revision:d.workspace.revision,shifts:d.shifts}))();console.log(JSON.stringify({reads,used}));""")
    assert got == {'reads': int(source == 'window'), 'used': {'revision': 4, 'shifts': ['whole']}}


@pytest.mark.parametrize('status', ['draft', 'submitted'])
def test_a_submit_on_the_window_opens_on_the_rota_read_whole_or_says_it_no_longer_applies(client_modules, status):
    """One opening from the press to the dialog, over the whole read and the redraw it brings: it is never pressed again
    on the redrawn bar (which that opening holds), and never runs as another step (a draft submitted meanwhile)."""
    compiled = (client_modules / 'app.js').read_text(encoding='utf-8')
    parts = cut(compiled, r'\n(const reviewRuns = new Map\(\);\n.*?\nconst openStep = .*?\n\}\);\n)') + cut(compiled, r'\n    (const withDraft = .*?;)\n')
    got = node(f"const {{joinRun,dropRun}}=await import({json.dumps((client_modules / 'loading.js').as_uri())}),status={json.dumps(status)};" + r"""
const ran=[],w={id:'w',status:'draft'},full={workspace:{...w,status,revision:4},shifts:[]},whole=null,windowDraft=true,held=()=>full,reportError=e=>{throw e;},
  view='schedule',workspaceId='w',schedSubPage=()=>false,onSessionReset=()=>{},notify=message=>ran.push(message),publishDialog=async d=>{ran.push('dialog '+d.workspace.revision);},stepWait=()=>undefined,stepSaveBlock=()=>null;
async function loadWhole(_,act){return act();}
""" + parts + r"""
const press=()=>openStep(w,open=>withDraft(open)()),first=press();press();await first;
console.log(JSON.stringify({ran,left:reviewRuns.size}));""")
    assert got == {'ran': ['dialog 4'] if status == 'draft' else ['This action is no longer available.'], 'left': 0}


@pytest.mark.parametrize(('held', 'updated', 'revision'), [(None, 5, 5), (None, None, 3), (7, 5, 7)])
def test_an_undo_on_a_window_names_the_revision_from_its_own_save_receipt(client_modules, held, updated, revision):
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    draft_on_screen = cut(source, r'\n(const draftOnScreen = .*?;)\n')
    got = node(f"const heldRevision={json.dumps(held)},updated={json.dumps(updated)};" + r"""
const workspaceId='w',scheduleCache={drafts:new Map(heldRevision?[['w',{workspace:{id:'w',revision:heldRevision}}]]:[])},
  plannerMemo={id:'w',window:{workspace:{id:'w',revision:updated??3}}},knownRevision=()=>8,
  rotaMeta=async()=>{throw new Error('no read expected');};
""" + draft_on_screen + "\nconsole.log(JSON.stringify((await draftOnScreen()).revision));")
    assert got == revision


def test_apply_edit_delta_clears_provisional_scope_when_reply_returns_complete_check(client_modules):
    """Issue 3092: applyEditDelta must not inherit provisional check fields (scope, stale_since, stale_shift_ids) from
    the previous draft validation when an Undo or edit reply carries a complete check without those fields."""
    got = node(
        f"const {{applyEditDelta}}=await import({json.dumps((client_modules / 'edit_delta.js').as_uri())});"
        + r"""
const base={
  workspace:{id:'w',revision:4,validation_current:false,validation:{
    fingerprint:'old',scope:'command_changes',stale_since:'2026-10-04T08:00:00+00:00',stale_shift_ids:['s1'],
    error_count:1,findings:[],coverage:[]}},
  shifts:[{id:'s1',start:'2026-10-04T08:00:00+00:00',participants:[]}],
  current_fingerprint:'fp4',current_input_revision:1,current_availability_revision:1,
};
const completeReply={
  workspace:{id:'w',revision:5,validation:{fingerprint:'fp5',error_count:0,evaluated_at:'2026-10-04T08:00:05+00:00'}},
  health:{open_places:0},
  delta:{base_revision:4,revision:5,current_fingerprint:'fp5'},
};
const complete=applyEditDelta(base,completeReply);
const provisionalReply={
  workspace:{id:'w',revision:6,validation:{fingerprint:'fp5',scope:'command_changes',stale_since:'2026-10-04T08:00:06+00:00',stale_shift_ids:['s1'],error_count:0}},
  health:{open_places:0},
  delta:{base_revision:5,revision:6,current_fingerprint:'fp6'},
};
const provisional=applyEditDelta(complete,provisionalReply);
const staleReply={
  workspace:{id:'w',revision:6,validation:{fingerprint:'fp5',error_count:0}},
  health:{open_places:0},
  delta:{base_revision:5,revision:6,current_fingerprint:'fp6'},
};
const stale=applyEditDelta(complete,staleReply);
const omittedBase={...base,workspace:{id:'w',revision:4,validation:{fingerprint:'old',error_count:0,findings:[],coverage:[]}}};
const omitted=applyEditDelta(omittedBase,completeReply);
console.log(JSON.stringify({
  complete:{
    scope:complete.workspace.validation.scope??null,
    stale_since:complete.workspace.validation.stale_since??null,
    stale_shift_ids:complete.workspace.validation.stale_shift_ids??null,
    current:complete.workspace.validation_current,
  },
  provisional:{
    scope:provisional.workspace.validation.scope??null,
    stale_since:provisional.workspace.validation.stale_since??null,
    current:provisional.workspace.validation_current,
  },
  staleCurrent:stale.workspace.validation_current,
  omittedHasCurrent:'validation_current' in omitted.workspace,
}));""")
    assert got == {
        'complete': {'scope': None, 'stale_since': None, 'stale_shift_ids': None, 'current': True},
        'provisional': {'scope': 'command_changes', 'stale_since': '2026-10-04T08:00:06+00:00', 'current': False},
        'staleCurrent': False,
        'omittedHasCurrent': False,
    }, got


def test_clear_settled_check_preserves_same_revision_refused_or_explicit_stop(client_modules):
    """clearSettledCheck reconciles stale checking state on a fresh complete read while never wiping a same-revision
    refused or explicit checkStop (still clearing older revisions and recovered non-refused non-explicit stops)."""
    got = node(r"""
let autoChecking=true,autoCheckKey='w:5:pending',checkSync=true,checkExplicit=false;
let checkJob={id:'j1',key:'w:5:pending',activity:9},checkCancelled='w:5:pending',checkUnstarted='w:5:pending',checkGone='',lastJobs={id:'w',outcome:{status:'loaded',data:{jobs:[{kind:'validation',status:'queued'}]}}};
let checkStop=null,checkDueTimer=0;
const checksEnded=new Set(),checkOwed=new Map([['w',{revision:5}]]),fixCache=new Map([['w',{key:'k',list:{summary:{checking:true}}}]]),woken=[],noted=[],adopted=[],window={clearTimeout(){}};
const checkWake=id=>woken.push(id),noteCheckActivity=(id,a)=>noted.push([id,a]),adoptCheckActivity=id=>adopted.push(id);
""" + jobs_helpers(client_modules) + '\n' + app_function(client_modules, 'clearSettledCheck') + r"""
// 1. Same-revision refused checkStop is preserved while stale job/checking state still clears.
checkStop={rota:'w',revision:5,lead:'The check stopped',cause:'refused',refused:true,explicit:false};
clearSettledCheck('w',5);
const afterRefusedSameRev={autoChecking,autoCheckKey,checkJob,checkGone,woken:[...woken],stop:checkStop?.cause??null,lastJobs,owed:checkOwed.has('w')};

// 2. Same-revision explicit checkStop is also preserved.
checkStop={rota:'w',revision:5,lead:'The check stopped',cause:'explicit',refused:false,explicit:true};
clearSettledCheck('w',5);
const afterExplicitSameRev=checkStop?.cause??null;

// 3. Same-revision non-refused non-explicit stop clears once a complete check lands.
checkStop={rota:'w',revision:5,lead:'The check stopped',cause:'transient',refused:false,explicit:false};
clearSettledCheck('w',5);
const afterTransientSameRev=checkStop;

// 4. Older-revision refused checkStop clears when the draft moves to a newer revision.
checkStop={rota:'w',revision:5,lead:'The check stopped',cause:'old-refused',refused:true,explicit:true};
clearSettledCheck('w',6);
const afterNewerRev=checkStop;

console.log(JSON.stringify({afterRefusedSameRev,afterExplicitSameRev,afterTransientSameRev,afterNewerRev}));""")
    assert got == {
        'afterRefusedSameRev': {
            'autoChecking': False, 'autoCheckKey': '', 'checkJob': None,
            'checkGone': 'j1', 'woken': ['j1'], 'stop': 'refused', 'lastJobs': None, 'owed': False,
        },
        'afterExplicitSameRev': 'explicit',
        'afterTransientSameRev': None,
        'afterNewerRev': None,
    }, got


def test_clear_settled_check_never_clears_a_newer_revisions_check(client_modules):
    """A read of an older revision can land after a newer revision owns the draft's check (asked for, joined or
    running): clearSettledCheck leaves that check's state as it is; the newer revision's own complete read settles it."""
    got = node(r"""
let autoChecking=true,autoCheckKey='w:6:fp',checkSync=false,checkExplicit=false;
let checkJob={id:'j6',key:'w:6:fp',activity:1},checkCancelled='',checkUnstarted='',checkGone='',lastJobs=null;
let checkStop=null,checkDueTimer=0;
const checksEnded=new Set(),checkOwed=new Map([['w',{revision:6}]]),fixCache=new Map(),woken=[],noted=[],adopted=[],window={clearTimeout(){}};
const checkWake=id=>woken.push(id),noteCheckActivity=(id,a)=>noted.push([id,a]),adoptCheckActivity=id=>adopted.push(id);
""" + jobs_helpers(client_modules) + '\n' + app_function(client_modules, 'clearSettledCheck') + r"""
// 1. Revision 6 owns the check (asked for, joined, running) when a read of revision 5 lands: nothing of it is cleared.
clearSettledCheck('w',5);
const olderRead={autoChecking,autoCheckKey,job:checkJob?.id??null,owed:checkOwed.get('w')?.revision??null,woken:[...woken]};
// 2. Only asked for (a save's checkOwed, no check joined yet): the older read leaves it owed.
autoChecking=false;autoCheckKey='';checkJob=null;
clearSettledCheck('w',5);
const olderOwed=checkOwed.get('w')?.revision??null;
// 3. Revision 6's own complete read settles it.
autoChecking=true;autoCheckKey='w:6:fp';checkJob={id:'j6',key:'w:6:fp',activity:1};
clearSettledCheck('w',6);
const ownRead={autoChecking,autoCheckKey,job:checkJob,owed:checkOwed.has('w'),woken:[...woken]};
console.log(JSON.stringify({olderRead,olderOwed,ownRead}));""")
    assert got == {
        'olderRead': {'autoChecking': True, 'autoCheckKey': 'w:6:fp', 'job': 'j6', 'owed': 6, 'woken': []},
        'olderOwed': 6,
        'ownRead': {'autoChecking': False, 'autoCheckKey': '', 'job': None, 'owed': False, 'woken': ['j6']},
    }, got


def test_year_navigation_resolves_the_exact_draft_even_past_the_picker_page(client_modules):
    """Run Year's navigation and the following draw's draft selection with a paged list."""
    from .test_client_autoschedule_live import GLOBALS
    app = (client_modules / 'app.js').read_text(encoding='utf-8')
    go = cut(app, r'\n\s*(const goTo = \(day, to.*?void redraw\(\);\s*\};)')
    resolve = cut(app, r'\n    (let selectedData;.*?)(?=\n    if \(named && \(named.published_change_copy)')
    got = node(GLOBALS + f"""
const yearMod=await import({json.dumps((client_modules / 'schedule_year.js').as_uri())});
const {{LIVE}}=await import({json.dumps((client_modules / 'schedule_data.js').as_uri())});
""" + r"""
const day='2026-11-14',april={id:'april',kind:'draft',status:'draft',starts_on:'2026-03-01',ends_on:'2026-04-02'},
  nov={...april,id:'nov',starts_on:'2026-11-01',ends_on:'2026-12-01'},other={...nov,id:'other',status:'approved'};
class ApiError extends Error{constructor(status){super();this.status=status;}}
async function open({listed=false,w=april,planner=true,none=false,sourcePublication='',sources=[nov,other],reply=nov,late=false,link=false}={}){
  const yearDays={sources,days:{[day]:sources.map(s=>({source:s.id}))}},newLook=true,selected=new Set(),memo={id:w?.id||''},
    drafts=[april,...Array.from({length:49},(_,i)=>({id:String(i)}))],sent=[],warnings=[],notify=msg=>warnings.push(msg);
  if(listed)drafts[1]=nov;
  let workspaceId=memo.id,draftNone=none,planDay='',pickedDay='',schedView='year',plannerViewId='',draftWhy='',compareId='',draw,renderSerial=1,yearPick=null;
  const switchView=v=>schedView=v,redraw=()=>draw=(async()=>{
    const work=[...drafts],earlyData=Promise.resolve(),earlyError=null,earlyId=workspaceId,lostRota=null,mySerial=renderSerial;
    const readDraft=async id=>{
      sent.push(id);
      if(late){renderSerial++;workspaceId='dec';planDay='2026-12-01';}
      if(typeof reply==='number')throw new ApiError(reply);
      return {workspace:reply};
    };
""" + resolve + r"""
    return named?.id;
  })();
""" + go + r"""
  // A link, Back or the picker also switches drafts on a redraw, to any rota and day the reader may open.
  if(link){workspaceId='nov';planDay=day;switchView('week');redraw();}
  else goTo(day,'week',yearMod.draftOn(yearDays,day,w?.id));
  const opened=await draw.catch(e=>e.message);
  return [workspaceId,planDay,schedView,opened,sent,warnings.length,draftNone];
}
const cases={offPage:{},onPage:{listed:true},edited:{w:other,reply:other},empty:{sources:[]},
  noDraft:{w:null,none:true,listed:true},publication:{w:null,sourcePublication:'p'},staff:{w:null,planner:false},
  issued:{sources:[{...nov,kind:'published'}]},inactive:{sources:[{...nov,status:'discarded'}]},
  denied:{reply:403},deleted:{reply:404},lateError:{reply:404,late:true},lateSuccess:{late:true},
  archived:{reply:{...nov,archived_at:'now'}},published:{reply:{...nov,status:'published'}},
  moved:{reply:{...nov,ends_on:day}},wrongDraft:{reply:other},
  linkOutside:{link:true,reply:{...nov,ends_on:day}},linkArchived:{link:true,w:null,reply:{...nov,archived_at:'now'}}};
const results=await Promise.all(Object.entries(cases).map(async ([key,input])=>[key,await open(input)]));
console.log(JSON.stringify(Object.fromEntries(results)));
""")

    def result(selected, opened, sent=(), warnings=0, none=False, day='2026-11-14'):
        return [selected, day, 'week', opened, list(sent), warnings, none]

    unchanged = result('april', 'april')
    published = result('', None)
    refused = result('', None, ['nov'], 1, True)
    newer = result('dec', None, ['nov'], day='2026-12-01')
    changed = result('nov', 'This rota has changed. Open the schedule without it or choose another draft.', ['nov'])
    assert got == {
        'offPage': result('nov', 'nov', ['nov']), 'onPage': result('nov', 'nov'), 'edited': result('other', 'other', ['other']),
        'empty': unchanged, 'noDraft': result('', None, none=True), 'publication': published, 'staff': published,
        'issued': unchanged, 'inactive': unchanged, 'denied': refused, 'deleted': refused,
        'lateError': newer, 'lateSuccess': newer, 'archived': changed, 'published': changed, 'moved': changed, 'wrongDraft': changed,
        'linkOutside': result('nov', 'nov', ['nov']), 'linkArchived': result('nov', 'nov', ['nov']),
    }
