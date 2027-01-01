"""D-010/D-049: Home, Schedule and Requests share one unlinked-identity empty-state component (`unlinkedEmpty`)
and suppress collection toolbars when an unlinked sign-in identity cannot use the collection.
Runs the real compiled client modules in Node against the shared fake DOM (no browser)."""
import json
import re
import subprocess

from apps.api.auth import effective_roles
from tests.test_client_empty_state_actions import EMPTY_STATE_DOM


def cut(source: str, pattern: str) -> str:
    match = re.search(pattern, source, re.S)
    assert match, f'missing fragment: {pattern}'
    return match.group(1)


def run_node(client_modules, body: str):
    script = (
        EMPTY_STATE_DOM
        + r"""
if(!N.prototype.replaceWith){
  N.prototype.replaceWith=function(...ns){this.before(...ns);this.remove();};
}
"""
        + f"const MODULES_DIR={json.dumps(str(client_modules))};"
          "const {pathToFileURL}=await import('node:url');"
          "const loadModule=f=>import(pathToFileURL(MODULES_DIR+'/'+f).href);"
        + body
    )
    out = subprocess.run(['node', '--input-type=module'], input=script, capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_shared_unlinked_empty_component_and_collection_gate(client_modules):
    """unlinkedEmpty produces one consistent panel+empty-state structure, and unlinkedCollectionBlocked blocks only
    unlinked personal readers lacking team schedule/request read access."""
    cases = [
        ('unlinked_staff', ['staff'], None, True),
        ('unlinked_credentialer', ['credentialer'], None, True),
        ('linked_credentialer', ['credentialer'], 'p1', False),
        ('credentialer_with_team_access', ['credentialer', 'approver'], None, False),
        ('unlinked_operator', ['operator'], None, False),
        ('unlinked_staff_credentialer', ['staff', 'credentialer'], None, True),
        ('unlinked_staff_operator', ['staff', 'operator'], None, True),
        ('linked_staff', ['staff'], 'p1', False),
        ('unlinked_admin', sorted(effective_roles({'admin'})), None, False),
        ('unlinked_coordinator', ['coordinator'], None, False),
        ('unlinked_approver', ['approver'], None, False),
        ('unlinked_programme_lead', ['programme_lead'], None, False),
        ('unlinked_auditor', ['auditor'], None, False),
        ('unlinked_staff_coordinator', ['staff', 'coordinator'], None, False),
        ('unlinked_staff_approver', ['staff', 'approver'], None, False),
        ('unlinked_staff_programme_lead', ['staff', 'programme_lead'], None, False),
        ('unlinked_staff_auditor', ['staff', 'auditor'], None, False),
    ]
    got = run_node(
        client_modules,
        f"const CASES={json.dumps([[name, roles, pid] for name, roles, pid, _ in cases])};\n"
        + r"""
const dom=await loadModule('dom.js');
const terms=await loadModule('terms.js');
const inspect=node=>{
  const box=node.querySelector('.empty-state');
  const iconSvg=box?.querySelector('.empty-icon svg');
  return {
    tag:node.tagName.toLowerCase(),
    classes:node.className.split(/\s+/).filter(Boolean),
    hasEmptyState:!!box,
    icon:iconSvg?.attrs?.['data-icon']||'',
    title:box?.querySelector('h2')?.textContent||'',
    text:box?.querySelector('p')?.textContent||'',
    buttons:node.querySelectorAll('button').length,
  };
};
const blocked={};
for(const [name,roles,person_id] of CASES){
  blocked[name]=terms.unlinkedCollectionBlocked({roles,person_id});
}
console.log(JSON.stringify({
  plain:inspect(dom.unlinkedEmpty()),
  home:inspect(dom.unlinkedEmpty('home-unlinked')),
  expected:terms.UNLINKED_STAFF,
  blocked,
}));
process.exit(0);
""",
    )
    assert got['plain'] == {
        'tag': 'section',
        'classes': ['panel', 'unlinked-empty'],
        'hasEmptyState': True,
        'icon': 'lock',
        'title': got['expected']['title'],
        'text': got['expected']['text'],
        'buttons': 0,
    }, got['plain']
    assert got['home'] == {
        'tag': 'section',
        'classes': ['panel', 'unlinked-empty', 'home-unlinked'],
        'hasEmptyState': True,
        'icon': 'lock',
        'title': got['expected']['title'],
        'text': got['expected']['text'],
        'buttons': 0,
    }, got['home']
    expected_blocked = {name: flag for name, _, _, flag in cases}
    assert got['blocked'] == expected_blocked, got['blocked']


def test_home_uses_shared_unlinked_empty_component(client_modules):
    """Home renders the shared unlinkedEmpty component after Needs you for unlinked staff on desktop and phone,
    with zero collection toolbars, and omits it for linked staff and unlinked admins."""
    admin_roles = sorted(effective_roles({'admin'}))
    got = run_node(
        client_modules,
        f"const ADMIN_ROLES={json.dumps(admin_roles)};\n"
        + r"""
const dom=await loadModule('dom.js');
const home=await loadModule('home.js');
const terms=await loadModule('terms.js');

globalThis.fetch=async url=>{
  const u=String(url);
  const body=u.includes('/api/home')?{attention:[],rotas:0,my_requests:[],recent_changes:[]}
    :u.includes('/api/content')?{items:[],total:0,limit:20,offset:0,has_more:false}
    :u.includes('/api/calendar')?{assignments:[]}
    :{};
  return {ok:true,status:200,headers:new Headers({'content-type':'application/json'}),json:async()=>body,text:async()=>JSON.stringify(body)};
};

const mountHome=async(roles,person_id,phone)=>{
  setPhoneMode(phone);
  document.body.replaceChildren();
  const topbar=dom.el('div',{class:'topbar'},dom.el('div',{class:'page-title'},dom.el('h1',{},'Home')));
  const target=dom.el('main',{id:'main'});
  document.body.append(topbar,target);
  const ctxObj={
    me:{roles,person_id,identity_id:'id-1',display_name:'Staff 01',staff_swap_access:false,
      organisation:{timezone:'UTC',week_start:0},department:{id:'d1',name:'Department 01'}},
    permits:(...ks)=>ks.some(k=>dom.hasAccess(roles,k)),
    catalogues:{people:[],leave_types:[],duty_types:[],assignment_types:[],locations:[],categories:[],tags:[]},
    refresh:async()=>{},
    navigate:()=>{},
    setWorkspace:()=>{},
  };
  await home.homePage(ctxObj,target,{
    openCatalogue:()=>{},
    auditWords:()=>({chip:'',verb:'',what:'',colour:'neutral'}),
    selfApproved:()=>{},
    subscription:{},
    readDutyCalendar:async()=>({assignments:[]}),
    allowed:()=>true,
    phone,
    reviewCount:()=>{},
  });
  const mainCol=target.querySelector('.home-main');
  const card=target.querySelector('.unlinked-empty');
  return {
    cardCount:target.querySelectorAll('.unlinked-empty').length,
    tag:card?.tagName.toLowerCase()||'',
    classes:card?card.className.split(/\s+/).filter(Boolean):[],
    isFirstInMain:mainCol?.children?.[0]===card,
    icon:card?.querySelector('.empty-state .empty-icon svg')?.attrs?.['data-icon']||'',
    title:card?.querySelector('.empty-state h2')?.textContent||'',
    text:card?.querySelector('.empty-state p')?.textContent||'',
    toolbars:target.querySelectorAll('.dt-toolbar').length+target.querySelectorAll('.planner-toolbar').length,
  };
};

console.log(JSON.stringify({
  expected:terms.UNLINKED_STAFF,
  unlinkedDesktop:await mountHome(['staff'],null,false),
  unlinkedPhone:await mountHome(['staff'],null,true),
  linkedStaff:await mountHome(['staff'],'p1',false),
  unlinkedAdmin:await mountHome(ADMIN_ROLES,null,false),
}));
process.exit(0);
""",
    )
    for key in ('unlinkedDesktop', 'unlinkedPhone'):
        row = got[key]
        assert row['cardCount'] == 1, (key, row)
        assert row['tag'] == 'section', (key, row)
        assert set(row['classes']) == {'panel', 'unlinked-empty', 'home-unlinked'}, (key, row)
        assert row['isFirstInMain'] is False, (key, row)
        assert row['icon'] == 'lock', (key, row)
        assert row['title'] == got['expected']['title'], (key, row)
        assert row['text'] == got['expected']['text'], (key, row)
        assert row['toolbars'] == 0, (key, row)
    assert got['linkedStaff']['cardCount'] == 0, got['linkedStaff']
    assert got['unlinkedAdmin']['cardCount'] == 0, got['unlinkedAdmin']


def test_requests_uses_shared_unlinked_empty_without_collection_toolbar(client_modules):
    """Requests renders the shared unlinkedEmpty component with zero collection toolbars or list fetches when an
    unlinked staff identity cannot use Requests, while linked staff and unlinked team/admin roles keep the toolbar."""
    admin_roles = sorted(effective_roles({'admin'}))
    got = run_node(
        client_modules,
        f"const ADMIN_ROLES={json.dumps(admin_roles)};\n"
        + r"""
const dom=await loadModule('dom.js');
const req=await loadModule('requests.js');
const terms=await loadModule('terms.js');

const fetched=[];
globalThis.fetch=async url=>{
  const u=String(url);
  fetched.push(u);
  const body=u.includes('/api/requests/all')?{items:[],total:0,limit:100,offset:0,has_more:false,counts:{to_decide:0,stages:{}},wishes:null}
    :u.includes('/api/table-views')?{views:[],defaults:{}}
    :u.includes('/api/overtime-eligibility')?{eligible:false}
    :u.includes('/api/my-leave-balances')?{balances:[]}
    :{};
  return {ok:true,status:200,headers:new Headers({'content-type':'application/json'}),json:async()=>body,text:async()=>JSON.stringify(body)};
};

const mountRequests=async(roles,person_id,phone,queryStr='')=>{
  fetched.length=0;
  setPhoneMode(phone);
  document.body.replaceChildren();
  const target=dom.el('main',{id:'main'});
  document.body.append(target);
  const counts=[];
  const ctxObj={
    me:{roles,person_id,identity_id:'id-1',display_name:'Staff 01',staff_swap_access:false,
      organisation:{timezone:'UTC',week_start:0},department:{id:'d1',name:'Department 01'}},
    permits:(...ks)=>ks.some(k=>dom.hasAccess(roles,k)),
    catalogues:{people:[],leave_types:[],duty_types:[],assignment_types:[],locations:[],categories:[],tags:[]},
    refresh:async()=>{},
    navigate:()=>{},
  };
  await req.requestsPage(ctxObj,target,{
    query:new URLSearchParams(queryStr),
    setQuery:()=>{},
    showDay:()=>{},
    onCount:n=>counts.push(n),
  });
  const card=target.querySelector('.unlinked-empty');
  return {
    cardCount:target.querySelectorAll('.unlinked-empty').length,
    tag:card?.tagName.toLowerCase()||'',
    classes:card?card.className.split(/\s+/).filter(Boolean):[],
    icon:card?.querySelector('.empty-state .empty-icon svg')?.attrs?.['data-icon']||'',
    title:card?.querySelector('.empty-state h2')?.textContent||'',
    text:card?.querySelector('.empty-state p')?.textContent||'',
    toolbars:target.querySelectorAll('.dt-toolbar').length,
    tables:target.querySelectorAll('.dt').length,
    searches:target.querySelectorAll('input[type="search"]').length,
    savedMenus:target.querySelectorAll('.dt-saved').length,
    emptyButtons:card?card.querySelectorAll('button').length:0,
    counts,
    fetched:[...fetched],
  };
};

console.log(JSON.stringify({
  expected:terms.UNLINKED_STAFF,
  unlinkedDesktop:await mountRequests(['staff'],null,false),
  unlinkedPhone:await mountRequests(['staff'],null,true),
  unlinkedFilteredLink:await mountRequests(['staff'],null,false,'type=swap'),
  unlinkedCredentialer:await mountRequests(['credentialer'],null,false),
  unlinkedStaffCredentialer:await mountRequests(['staff','credentialer'],null,false),
  linkedStaff:await mountRequests(['staff'],'p1',false),
  unlinkedCoordinator:await mountRequests(['coordinator'],null,false),
  unlinkedApprover:await mountRequests(['approver'],null,false),
  unlinkedAuditor:await mountRequests(['auditor'],null,false),
  unlinkedProgrammeLead:await mountRequests(['programme_lead'],null,false),
  unlinkedStaffCoordinator:await mountRequests(['staff','coordinator'],null,false),
  unlinkedStaffAuditor:await mountRequests(['staff','auditor'],null,false),
  unlinkedAdmin:await mountRequests(ADMIN_ROLES,null,false),
}));
process.exit(0);
""",
    )
    for key in ('unlinkedDesktop', 'unlinkedPhone', 'unlinkedFilteredLink', 'unlinkedCredentialer', 'unlinkedStaffCredentialer'):
        row = got[key]
        assert row['cardCount'] == 1, (key, row)
        assert row['tag'] == 'section', (key, row)
        assert row['classes'] == ['panel', 'unlinked-empty'], (key, row)
        assert row['icon'] == 'lock', (key, row)
        assert row['title'] == got['expected']['title'], (key, row)
        assert row['text'] == got['expected']['text'], (key, row)
        assert row['toolbars'] == 0 and row['tables'] == 0 and row['searches'] == 0 and row['savedMenus'] == 0, (key, row)
        assert row['emptyButtons'] == 0, (key, row)
        assert row['counts'] == [0], (key, row)
        assert row['fetched'] == [], (key, row)

    for key in (
        'linkedStaff',
        'unlinkedCoordinator',
        'unlinkedApprover',
        'unlinkedAuditor',
        'unlinkedProgrammeLead',
        'unlinkedStaffCoordinator',
        'unlinkedStaffAuditor',
        'unlinkedAdmin',
    ):
        row = got[key]
        assert row['cardCount'] == 0, (key, row)
        assert row['toolbars'] == 1, (key, row)


def test_schedule_uses_shared_unlinked_empty_without_collection_toolbar(client_modules):
    """Schedule renders the shared unlinkedEmpty component without the collection toolbar or period navigator
    for unlinked staff on desktop and phone across views, while keeping Schedule tools and letting linked staff and
    unlinked team/admin roles enter the normal Schedule collection path."""
    app_source = (client_modules / 'app.js').read_text(encoding='utf-8')
    schedule_fn = cut(app_source, r'\n(async function schedulePage\(target, mySerial\) \{.*?\n\})\n')
    admin_roles = sorted(effective_roles({'admin'}))

    got = run_node(
        client_modules,
        f"const ADMIN_ROLES={json.dumps(admin_roles)};\n"
        + r"""
const dom=await loadModule('dom.js');
const sched=await loadModule('schedule.js');
const terms=await loadModule('terms.js');

const fromHelper=sched.scheduleEmpty('week',{filtered:false,hooks:{unlinked:true},published:true});
const helperShape={
  tag:fromHelper.tagName.toLowerCase(),
  classes:fromHelper.className.split(/\s+/).filter(Boolean),
  icon:fromHelper.querySelector('.empty-state .empty-icon svg')?.attrs?.['data-icon']||'',
  title:fromHelper.querySelector('.empty-state h2')?.textContent||'',
  text:fromHelper.querySelector('.empty-state p')?.textContent||'',
};

// Minimal harness around the compiled schedulePage function to verify its unlinked branch and non-blocked handoff.
const {
  CAPABILITY, hasAccess, el, empty, unlinkedEmpty, footerStatus, iconButton, menu, menuItem, menuSource, opens,
  phoneQuery, fitRow, departmentToday,
}=dom;
const {periodLabel, periodFor}=sched;
const {unlinkedCollectionBlocked}=terms;

let me=null, plannerViewId='', routeParts=[], workspaceId='', planDay='2026-12-15', schedView='week';
let plannerRota='stale', dragWorkspace='stale', lastScheduleLayer='stale', exportRota='stale';
let exportSessions=['stale'], exportVisibleSessions=['stale'], exportBefore, scheduleSettings='stale', scheduleSync='stale', drawFailure='stale';
let exportServerState={rota:{id:'stale'}}, scheduleExport=null;
let enteredCollection=0, toolbarCalls=0, readViewsCalls=0, notifications=[];
const permits=(...ks)=>ks.some(k=>hasAccess(me.roles,k));
const phoneLite=()=>phoneQuery.matches;
const phoneDraftOpen=()=>false;
const zone=()=>me.organisation.timezone;
const rangeNow=()=>schedView==='year'?'year':'week';
const periodNow=(day,ws)=>periodFor(rangeNow(),day,ws);
const awaitAdoptionOnShow=()=>{};
const undoInPlace=()=>{};
const notify=(msg,tone)=>{notifications.push([msg,tone]);};
const publishedTools=(item)=>{
  const list=[{label:'Print or export…',glyph:'printer',run:()=>{},may:true,phone:true},
    {label:'Subscribe in my calendar…',glyph:'calendar',run:()=>{},may:!!me?.person_id,phone:true}];
  return list.filter(t=>t.may&&(t.phone||!phoneQuery.matches)).map(t=>item(t.label,t.glyph,t.run));
};
const commitPlannerBar=(_serial,apply)=>apply();
const swapPlannerBar=(bar,fallback)=>{
  const barHost=document.querySelector('.topbar');
  const slot=barHost?.querySelector('.department-title')||barHost?.querySelector('.planner-bar');
  if(slot)slot.replaceWith(bar); else fallback.append(bar);
};
const collectionToolbar=()=>{toolbarCalls++;return {root:el('div',{class:'dt-toolbar planner-toolbar'}),sync:()=>{}};};
const readViews=()=>{readViewsCalls++;enteredCollection++;throw new Error('ENTERED_COLLECTION');};
const readAhead=()=>{enteredCollection++;throw new Error('ENTERED_COLLECTION');};
const reuseFor=-1, plannerMemo=null, workspaceListOffset=0, weekView={forPrint:false}, wholeSeen=new Set();
const workbenchOn=()=>false, routeView='';
const routeShift='', routeQuery=new URLSearchParams(), layerMode='edit', proposal=null, selected=new Set();
const schedulingSettings={open:false}, fixPanelRota='', hasPendingRulePanel=()=>false, phoneReview='', phoneRota='', sourcePublication='';
const draftReadIn='week', scheduleCache={drafts:new Map(),windows:new Map()};
const ahead=null;
let lostRota=null;
""" + schedule_fn + r"""

const runSchedule=async(roles,person_id,phone,viewMode='week',initialWorkspace='')=>{
  setPhoneMode(phone);
  me={roles,person_id,identity_id:'id-1',display_name:'Staff 01',organisation:{timezone:'UTC',week_start:0},department:{id:'d1',name:'Department 01'}};
  schedView=viewMode;
  workspaceId=initialWorkspace;
  enteredCollection=0;toolbarCalls=0;readViewsCalls=0;notifications=[];
  document.body.replaceChildren();
  const topbar=el('div',{class:'topbar'},el('div',{class:'department-title page-title'},el('h1',{},'Home')));
  const target=el('main',{id:'main'});
  document.body.append(topbar,target);
  let handoff=false;
  try{
    await schedulePage(target,1);
  }catch(e){
    if(String(e?.message)==='ENTERED_COLLECTION')handoff=true;
    else throw e;
  }
  const viewPanel=target.querySelector('#schedule-view');
  const card=viewPanel?.querySelector('.unlinked-empty');
  const toolsBtn=topbar.querySelector('button[data-schedule-tools]');
  return {
    handoff,
    enteredCollection,
    toolbarCalls,
    readViewsCalls,
    workspaceId,
    notifications,
    unavailableReason:exportServerState.unavailableReason||'',
    hasScheduleExport:typeof scheduleExport==='function',
    hasPlannerToolbar:target.querySelectorAll('.planner-toolbar').length+target.querySelectorAll('.dt-toolbar').length+target.querySelectorAll('.wk-nav').length,
    barTitle:topbar.querySelector('.planner-bar')?.querySelector('h1')?.textContent||'',
    hasToolsButton:!!toolsBtn,
    cardCount:target.querySelectorAll('.unlinked-empty').length,
    tag:card?.tagName.toLowerCase()||'',
    classes:card?card.className.split(/\s+/).filter(Boolean):[],
    icon:card?.querySelector('.empty-state .empty-icon svg')?.attrs?.['data-icon']||'',
    title:card?.querySelector('.empty-state h2')?.textContent||'',
    text:card?.querySelector('.empty-state p')?.textContent||'',
  };
};

console.log(JSON.stringify({
  expected:terms.UNLINKED_STAFF,
  helperShape,
  unlinkedCredentialer:await runSchedule(['credentialer'],null,false,'week'),
  unlinkedWeekDesktop:await runSchedule(['staff'],null,false,'week'),
  unlinkedYearDesktop:await runSchedule(['staff'],null,false,'year'),
  unlinkedWeekPhone:await runSchedule(['staff'],null,true,'week'),
  unlinkedWithStaleDraft:await runSchedule(['staff'],null,false,'week','draft-1'),
  linkedStaff:await runSchedule(['staff'],'p1',false,'week'),
  unlinkedCoordinator:await runSchedule(['coordinator'],null,false,'week'),
  unlinkedStaffApprover:await runSchedule(['staff','approver'],null,false,'week'),
  unlinkedAdmin:await runSchedule(ADMIN_ROLES,null,false,'week'),
}));
process.exit(0);
""",
    )
    assert got['helperShape'] == {
        'tag': 'section',
        'classes': ['panel', 'unlinked-empty'],
        'icon': 'lock',
        'title': got['expected']['title'],
        'text': got['expected']['text'],
    }, got['helperShape']

    for key in ('unlinkedCredentialer', 'unlinkedWeekDesktop', 'unlinkedYearDesktop', 'unlinkedWeekPhone', 'unlinkedWithStaleDraft'):
        row = got[key]
        assert row['handoff'] is False and row['enteredCollection'] == 0, (key, row)
        assert row['toolbarCalls'] == 0 and row['readViewsCalls'] == 0 and row['hasPlannerToolbar'] == 0, (key, row)
        assert row['barTitle'] == 'Schedule' and row['hasToolsButton'] is True, (key, row)
        assert row['hasScheduleExport'] is True, (key, row)
        assert row['unavailableReason'] == 'Your account is not linked to a staff record.', (key, row)
        assert row['cardCount'] == 1, (key, row)
        assert row['tag'] == 'section' and row['classes'] == ['panel', 'unlinked-empty'], (key, row)
        assert row['icon'] == 'lock', (key, row)
        assert row['title'] == got['expected']['title'] and row['text'] == got['expected']['text'], (key, row)
    assert got['unlinkedWithStaleDraft']['workspaceId'] == ''
    assert got['unlinkedWithStaleDraft']['notifications'] == [
        ['That rota is not available. Showing the published schedule.', 'warning']
    ]

    for key in ('linkedStaff', 'unlinkedCoordinator', 'unlinkedStaffApprover', 'unlinkedAdmin'):
        row = got[key]
        assert row['handoff'] is True and row['enteredCollection'] >= 1, (key, row)
        assert row['cardCount'] == 0, (key, row)
