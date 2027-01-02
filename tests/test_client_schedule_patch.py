"""Deterministic client regression tests for issue #4496:
1. api.ts sendRequest / earlyReply AbortSignal listener cleanup (0 leaked abort listeners across N requests).
2. dom.ts openedLater / returnFocus + lazy.ts already-loaded fast path (no PointerEvent retention or stacked listeners).
3. schedule_patch.ts diffScheduleData + sameDisplayedNames fail-closed invariants.
4. planner_week.ts patchWeekGrid & schedule_layouts.ts patchLayout in-place O(1) patching:
   - Untouched sibling cells/day cards/headers preserve exact DOM identity (`===`).
   - Patched DOM matches a fresh full render (text, classes, ARIA attributes, badges, coverage sr-only state).
   - Structural changes (day/group/row move, add/remove, bulk threshold, name collision, detached host) fail closed (`false`).
"""
import json
import subprocess

from .client_clock import RUNNING_CLOCK
from .test_client_toast_save import FAKE_DOM


DOM_EXTRA = r"""
globalThis.window=globalThis;
const _winTarget=new EventTarget();
window.addEventListener=_winTarget.addEventListener.bind(_winTarget);
window.removeEventListener=_winTarget.removeEventListener.bind(_winTarget);
window.dispatchEvent=_winTarget.dispatchEvent.bind(_winTarget);
const _docTarget=new EventTarget();
document.addEventListener=_docTarget.addEventListener.bind(_docTarget);
document.removeEventListener=_docTarget.removeEventListener.bind(_docTarget);
document.dispatchEvent=_docTarget.dispatchEvent.bind(_docTarget);
globalThis.ResizeObserver=class{observe(){}unobserve(){}disconnect(){}};
globalThis.CSS={escape:s=>String(s)};
globalThis.Element=N;globalThis.HTMLButtonElement=N;globalThis.HTMLAnchorElement=N;globalThis.HTMLInputElement=N;
N.prototype.getAnimations=()=>[];
N.prototype.animate=()=>({});
const _origMatches=N.prototype.matches;
N.prototype.matches=function(s){
  return s.split(',').some(part=>{
    const segs=part.trim().replace(/^:scope>/,'').split(/\s*>\s*/);
    const checkOne=(node,sel)=>{
      if(!node||node.tagName==='#TEXT')return false;
      const eqs=[...sel.matchAll(/\[([\w-]+)="([^"]*)"\]/g)];
      for(const [,k,v] of eqs)if(node.getAttribute(k)!==v)return false;
      const stripped=sel.replace(/\[[\w-]+="[^"]*"\]/g,'');
      return !stripped||_origMatches.call(node,stripped);
    };
    const lastParts=segs.at(-1).trim().split(/\s+/);
    if(!checkOne(this,lastParts.at(-1)))return false;
    if(segs.length>1&&!checkOne(this.parentElement,segs[segs.length-2].trim().split(/\s+/).at(-1)))return false;
    return true;
  });
};
"""


def _run_node(script: str):
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_send_request_and_early_reply_clean_up_abort_listeners(client_modules):
    """After N completed and failed requests sharing an AbortSignal, zero abort listeners remain on the signal."""
    script = FAKE_DOM + DOM_EXTRA + RUNNING_CLOCK + f"""
let call=0;
globalThis.fetch=async(url,opts)=>{{
  call++;
  if(String(url).includes('/fail'))return new Response(JSON.stringify({{detail:'boom'}}),{{status:500,headers:{{'Content-Type':'application/json'}}}});
  return new Response(JSON.stringify({{ok:call}}),{{status:200,headers:{{'Content-Type':'application/json'}}}});
}};
const api=await import({json.dumps((client_modules / 'api.js').as_uri())});
const controller=new AbortController();
let activeAbortListeners=0,added=0,removed=0;
const origAdd=controller.signal.addEventListener.bind(controller.signal);
const origRemove=controller.signal.removeEventListener.bind(controller.signal);
controller.signal.addEventListener=(type,fn,opts)=>{{
  if(type==='abort'){{activeAbortListeners++;added++;}}
  return origAdd(type,fn,opts);
}};
controller.signal.removeEventListener=(type,fn,opts)=>{{
  if(type==='abort'){{activeAbortListeners--;removed++;}}
  return origRemove(type,fn,opts);
}};
for(let i=0;i<15;i++){{
  await api.request('/api/ping?i='+i,{{signal:controller.signal,fresh:true}});
}}
let failed=0;
for(let i=0;i<5;i++){{
  try{{await api.request('/api/fail?i='+i,{{signal:controller.signal,fresh:true}});}}
  catch{{failed++;}}
}}
console.log(JSON.stringify({{added,removed,activeAbortListeners,failed}}));
"""
    got = _run_node(script)
    assert got['added'] >= 20
    assert got['failed'] == 5
    assert got['activeAbortListeners'] == 0, f"Leaked abort listeners on shared AbortSignal: {got}"
    assert got['removed'] == got['added']


def test_opened_later_releases_event_and_return_focus_does_not_stack_listeners(client_modules):
    """openedLater clears its captured PointerEvent after the click microtask; lazy.later skips arrival once loaded;
    repeated returnFocus calls replace rather than stack document focusin listeners."""
    script = FAKE_DOM + DOM_EXTRA + RUNNING_CLOCK + f"""
let focusinActive=0,focusinAdded=0,focusinRemoved=0;
const docAdd=document.addEventListener,docRemove=document.removeEventListener;
document.addEventListener=(type,fn,opts)=>{{if(type==='focusin'){{focusinActive++;focusinAdded++;}}return docAdd.call(document,type,fn,opts);}};
document.removeEventListener=(type,fn,opts)=>{{if(type==='focusin'){{focusinActive--;focusinRemoved++;}}return docRemove.call(document,type,fn,opts);}};
const dom=await import({json.dumps((client_modules / 'dom.js').as_uri())});
const lazyMod=await import({json.dumps((client_modules / 'lazy.js').as_uri())});

// 1. openedLater releases captured click event in a microtask so detached event paths are never held.
const btn=document.createElement('button');body.append(btn);
const ev=new Event('click',{{bubbles:true}});
Object.defineProperty(ev,'target',{{value:btn}});
const cap=dom.openedLater();
let loads=0;
const box=lazyMod.lazy(async()=>{{loads++;return {{run:()=>42}};}});
const fn=box.opens('run');
const first=fn();
await first;
const afterMicrotask=cap(()=>dom.pressedFrom()===btn);

// 2. Once loaded, lazy().later runs synchronously without calling openedLater / arrival again.
const second=fn();
const isSync=(second===42);

// 3. Repeated returnFocus calls cancel prior observers/listeners instead of stacking.
const baseFocusin=focusinActive;
const openers=[];
for(let i=0;i<5;i++){{
  const b=document.createElement('button');b.setAttribute('aria-label','Opener '+i);
  const op=dom.openerOf(b); // detached button -> schedules MutationObserver + document focusin listener
  openers.push(op);
  dom.returnFocus(op);
}}
const stackedDelta=focusinActive-baseFocusin;
dom.returnFocus(null);
const afterClearDelta=focusinActive-baseFocusin;

console.log(JSON.stringify({{loads,afterMicrotask,isSync,stackedDelta,afterClearDelta,focusinAdded,focusinRemoved}}));
"""
    got = _run_node(script)
    assert got['loads'] == 1
    assert got['afterMicrotask'] is False
    assert got['isSync'] is True
    assert got['stackedDelta'] == 1, f"returnFocus stacked document focusin listeners: {got}"
    assert got['afterClearDelta'] == 0, f"returnFocus(null) left focusin listener active: {got}"


def test_diff_schedule_data_and_same_displayed_names_invariants(client_modules):
    """diffScheduleData isolates single-session edits, detects finding/coverage shifts, and fails closed on structural changes;
    sameDisplayedNames fails closed when a participant change alters disambiguation for an untouched person."""
    script = FAKE_DOM + DOM_EXTRA + f"""
const patch=await import({json.dumps((client_modules / 'schedule_patch.js').as_uri())});
const pl=await import({json.dumps((client_modules / 'person_label.js').as_uri())});
pl.useNames({{label:()=>({{parts:['short']}})}});
const mkShift=(id,day,people,extra={{}})=>({{
  id,assignment_type_id:'t1',location_id:'l1',service_ids:['svc1'],
  start:day+'T08:00:00Z',end:day+'T12:00:00Z',locked:false,cancelled:false,context:false,
  type_snapshot:{{name:'Clinic',definition:{{}}}},
  participants:people.map((pid,i)=>({{id:id+'-a'+i,person_id:pid,team_lead:false,supervisor_person_id:null}})),
  ...extra,
}});
const base={{
  workspace:{{id:'w1',status:'draft',revision:1,starts_on:'2027-03-01',ends_on:'2027-03-08',
    validation:{{findings:[],coverage:[
      {{shift_id:'s1',status:'covered',required:1,places_needed:1,places_filled:1,places_open:0,available_eligible:1}},
      {{shift_id:'s2',status:'covered',required:1,places_needed:1,places_filled:1,places_open:0,available_eligible:1}},
    ]}}}},
  shifts:[mkShift('s1','2027-03-01',['p1']),mkShift('s2','2027-03-02',['p2'])],
}};
const days=['2027-03-01','2027-03-02','2027-03-03'];

// Single-session edit on s1
const edited={{...base,workspace:{{...base.workspace,revision:2}},shifts:[mkShift('s1','2027-03-01',['p3']),base.shifts[1]]}};
const d1=patch.diffScheduleData(base,edited,days,'UTC');

// Finding with detail.affected_shift_ids pointing to s2
const withFinding={{...base,workspace:{{...base.workspace,revision:2,validation:{{...base.workspace.validation,
  findings:[{{severity:'error',code:'REST',shift_id:'s1',detail:{{affected_shift_ids:['s2']}}}}]}}}}}};
const dFinding=patch.diffScheduleData(base,withFinding,days,'UTC');

// Structural: move s1 across days
const movedDay={{...base,shifts:[mkShift('s1','2027-03-03',['p1']),base.shifts[1]]}};
const dMoved=patch.diffScheduleData(base,movedDay,days,'UTC');

// Structural: add shift inside period
const added={{...base,shifts:[...base.shifts,mkShift('s3','2027-03-03',['p1'])]}};
const dAdded=patch.diffScheduleData(base,added,days,'UTC');

// Structural: remove shift inside period
const removed={{...base,shifts:[base.shifts[1]]}};
const dRemoved=patch.diffScheduleData(base,removed,days,'UTC');

// Structural: unchecked -> checked
const unchecked={{...base,workspace:{{...base.workspace,validation:null}}}};
const dCheck=patch.diffScheduleData(unchecked,base,days,'UTC');

// sameDisplayedNames: untouched p2 ("S. Khan") collides with newly added p4 ("S. Khan") -> expands p2 to "Sam Khan"!
const people=new Map([
  ['p1',{{id:'p1',full_name:'Alex Smith',display_name:'Alex Smith'}}],
  ['p2',{{id:'p2',full_name:'Sam Khan',display_name:'Sam Khan'}}],
  ['p3',{{id:'p3',full_name:'Lee Patel',display_name:'Lee Patel'}}],
  ['p4',{{id:'p4',full_name:'Sara Khan',display_name:'Sara Khan'}}],
]);
const sameOk=patch.sameDisplayedNames(base.shifts,edited.shifts,people,false,new Set(['s1']));
const collided={{...base,shifts:[mkShift('s1','2027-03-01',['p4']),base.shifts[1]]}};
const sameCollision=patch.sameDisplayedNames(base.shifts,collided.shifts,people,false,new Set(['s1']));

console.log(JSON.stringify({{
  d1:{{structural:d1.structural,shifts:[...d1.changedShiftIds],days:[...d1.changedDays]}},
  dFinding:{{structural:dFinding.structural,shifts:[...dFinding.changedShiftIds].sort(),days:[...dFinding.changedDays].sort()}},
  dMoved:dMoved.structural,dAdded:dAdded.structural,dRemoved:dRemoved.structural,dCheck:dCheck.structural,
  sameOk,sameCollision,
}}));
"""
    got = _run_node(script)
    assert got['d1'] == {'structural': False, 'shifts': ['s1'], 'days': ['2027-03-01']}
    assert got['dFinding'] == {'structural': False, 'shifts': ['s1', 's2'], 'days': ['2027-03-01', '2027-03-02']}
    assert got['dMoved'] is True
    assert got['dAdded'] is True
    assert got['dRemoved'] is True
    assert got['dCheck'] is True
    assert got['sameOk'] is True
    assert got['sameCollision'] is False


def test_week_grid_incremental_patch_identity_parity_and_fail_closed(client_modules):
    """patchWeekGrid updates ONLY the affected cell(s)/rowhead/dayhead/group-summary, preserves exact DOM identity (`===`)
    on untouched sibling cells & chips, matches a fresh full weekGrid render identically (including fresh->stale coverage
    sr-only updates), and fails closed (`false`) on structural edits."""
    script = FAKE_DOM + DOM_EXTRA + f"""
globalThis.requestAnimationFrame=f=>f();

const pw=await import({json.dumps((client_modules / 'planner_week.js').as_uri())});
const pl=await import({json.dumps((client_modules / 'person_label.js').as_uri())});

const ctx={{
  me:{{person_id:'p1',organisation:{{timezone:'UTC',week_start:0}},roles:['coordinator']}},
  permits:()=>true,
  catalogues:{{
    people:[
      {{id:'p1',first_name:'Alex',last_name:'Smith',display_name:'Alex Smith',active:true}},
      {{id:'p2',first_name:'Sam',last_name:'Khan',display_name:'Sam Khan',active:true}},
      {{id:'p3',first_name:'Lee',last_name:'Patel',display_name:'Lee Patel',active:true}},
    ],
    locations:[
      {{id:'l1',name:'Ward A'}},
      {{id:'l2',name:'Ward B'}},
    ],
    services:[
      {{id:'svc1',name:'General'}},
      {{id:'svc2',name:'Acute'}},
    ],
    assignment_types:[
      {{id:'t1',name:'Clinic AM',definition:{{}}}},
      {{id:'t2',name:'Clinic PM',definition:{{}}}},
    ],
    categories:[],programmes:[],memberships:[],programme_memberships:[],
  }},
}};
const mkShift=(id,day,typeId,locId,svcId,people,extra={{}})=>({{
  id,assignment_type_id:typeId,location_id:locId,service_ids:[svcId],
  start:day+(typeId==='t1'?'T08:00:00Z':'T13:00:00Z'),
  end:day+(typeId==='t1'?'T12:00:00Z':'T17:00:00Z'),
  locked:false,cancelled:false,context:false,
  type_snapshot:{{name:typeId==='t1'?'Clinic AM':'Clinic PM',definition:{{requirements:[{{minimum:1}}]}}}},
  participants:people.map((pid,i)=>({{id:id+'-a'+i,person_id:pid,team_lead:false,supervisor_person_id:null}})),
  ...extra,
}});
const days=['2027-03-01','2027-03-02','2027-03-03'];
const period={{days,unit:'week',start:days[0],end:days[2],label:'Mar 2027'}};
const baseShifts=[
  mkShift('s1','2027-03-01','t1','l1','svc1',['p1']),
  mkShift('s2','2027-03-02','t1','l1','svc1',['p2']),
  mkShift('s3','2027-03-03','t2','l2','svc2',['p3']),
];
const mkCov=(shifts)=>shifts.map(s=>({{
  shift_id:s.id,status:s.participants.length?'covered':'gap',required:1,
  places_needed:1,places_filled:s.participants.length,places_open:Math.max(0,1-s.participants.length),
  scheduled:s.participants.length,available_eligible:s.participants.length,
}}));
const data1={{
  workspace:{{id:'w1',status:'draft',revision:1,starts_on:'2027-03-01',ends_on:'2027-03-08',
    validation_current:true,validation:{{findings:[],coverage:mkCov(baseShifts)}}}},
  shifts:baseShifts,
}};
const mkHooks=(fresh)=>({{
  name:p=>pl.displayName(p),code:p=>p?.first_name||'',details(){{}},view(){{}},
  dnd:n=>n,proposal:null,editable:true,fresh,selected:new Set(),onSelect(){{}},refresh:async()=>{{}},
}});

const host=document.createElement('div');body.append(host);
host.append(pw.weekGrid(ctx,data1,data1.shifts,period,()=>{{}},mkHooks(true)));

const cellOf=(root,sid)=>root.querySelectorAll('.wk-cell').find(c=>c.dataset.session===sid);
const chipOf=(root,sid)=>root.querySelectorAll('.pchip').find(c=>c.dataset.shift===sid);
const dayHeads=(root)=>root.querySelectorAll('.wk-head .wk-day');

const beforeS1Cell=cellOf(host,'s1');
const beforeS2Cell=cellOf(host,'s2');
const beforeS3Cell=cellOf(host,'s3');
const beforeS2Chip=chipOf(host,'s2');
const beforeS3Chip=chipOf(host,'s3');
const beforeDay1Head=dayHeads(host)[0];
const beforeDay2Head=dayHeads(host)[1];
const beforeDay3Head=dayHeads(host)[2];

// Edit ONLY s1 (change participant p1 -> p3, lock it, and transition fresh true -> false)
const nextShifts=[
  mkShift('s1','2027-03-01','t1','l1','svc1',['p3'],{{locked:true}}),
  baseShifts[1],
  baseShifts[2],
];
const data2={{
  workspace:{{id:'w1',status:'draft',revision:2,starts_on:'2027-03-01',ends_on:'2027-03-08',
    validation_current:false,
    validation:{{scope:'command_changes',changed_shift_ids:['s1'],findings:[{{severity:'error',code:'RULE_X',shift_id:'s1',message:'Rule X'}}],coverage:mkCov(nextShifts)}}}},
  shifts:nextShifts,
}};

const serializeDom=(node)=>{{
  if(node.tagName==='#TEXT')return node.textContent;
  const attrs=Object.keys(node.attrs||{{}}).sort().map(k=>`${{k}}=${{JSON.stringify(node.attrs[k])}}`).join(' ');
  const data=Object.keys(node.dataset||{{}}).sort().map(k=>`data-${{k}}=${{JSON.stringify(node.dataset[k])}}`).join(' ');
  const flags=`${{node.hidden?' hidden':''}}${{node.disabled?' disabled':''}}`;
  const kids=(node.childNodes||[]).map(serializeDom).join('');
  return `<${{node.tagName}}${{attrs?' '+attrs:''}}${{data?' '+data:''}}${{flags}}>${{kids}}</${{node.tagName}}>`;
}};
const srTexts=(root)=>root.querySelectorAll('.wk-coverage-state > .sr-only').map(s=>s.textContent);
const beforeDryDom=serializeDom(host);
const beforeDrySr=srTexts(host);

// dryRun: true succeeds (fresh true -> false populates srCoverageUpdates for untouched s2/s3) — must leave DOM 100% unchanged.
const dryOk=pw.patchWeekGrid(host,ctx,data2,data2.shifts,mkHooks(false),true);
const dryUntouched=(cellOf(host,'s1')===beforeS1Cell);
const afterDryOkDom=serializeDom(host);
const afterDryOkSr=srTexts(host);
const patched=pw.patchWeekGrid(host,ctx,data2,data2.shifts,mkHooks(false),false);

// Compare DOM identity of touched vs untouched siblings
const identity={{
  s1CellReplaced:cellOf(host,'s1')!==beforeS1Cell,
  s2CellKept:cellOf(host,'s2')===beforeS2Cell,
  s3CellKept:cellOf(host,'s3')===beforeS3Cell,
  s2ChipKept:chipOf(host,'s2')===beforeS2Chip,
  s3ChipKept:chipOf(host,'s3')===beforeS3Chip,
  day1HeadReplaced:dayHeads(host)[0]!==beforeDay1Head,
  day2HeadKept:dayHeads(host)[1]===beforeDay2Head,
  day3HeadKept:dayHeads(host)[2]===beforeDay3Head,
}};

// Parity check against a fresh full render of data2
const freshHost=document.createElement('div');body.append(freshHost);
freshHost.append(pw.weekGrid(ctx,data2,data2.shifts,period,()=>{{}},mkHooks(false)));
const snap=n=>({{
  cls:n.className.split(' ').filter(c=>c&&c!=='is-changed'&&c!=='is-new').sort().join(' '),
  text:n.textContent,
  session:n.dataset.session||'',
  chips:n.querySelectorAll('.pchip').map(c=>({{text:c.textContent,cls:c.className,person:c.dataset.person||'',aria:c.getAttribute('aria-label')||''}})),
  sr:n.querySelectorAll('.wk-coverage-state > .sr-only').map(s=>s.textContent),
  locked:n.querySelectorAll('.wk-lock').length,
}});
const parity={{
  s1:JSON.stringify(snap(cellOf(host,'s1')))===JSON.stringify(snap(cellOf(freshHost,'s1'))),
  s2:JSON.stringify(snap(cellOf(host,'s2')))===JSON.stringify(snap(cellOf(freshHost,'s2'))),
  s3:JSON.stringify(snap(cellOf(host,'s3')))===JSON.stringify(snap(cellOf(freshHost,'s3'))),
  s2Snap:snap(cellOf(host,'s2')),
  freshS2Snap:snap(cellOf(freshHost,'s2')),
  s2SrText:snap(cellOf(host,'s2')).sr,
  freshS2SrText:snap(cellOf(freshHost,'s2')).sr,
}};

// Fail-closed checks:
// 1) Move shift across days
const movedDay={{...data2,workspace:{{...data2.workspace,revision:3}},shifts:[mkShift('s1','2027-03-03','t1','l1','svc1',['p3']),baseShifts[1],baseShifts[2]]}};
const failMovedDay=pw.patchWeekGrid(host,ctx,movedDay,movedDay.shifts,mkHooks(false));
// 2) Move shift across service group
const movedGroup={{...data2,workspace:{{...data2.workspace,revision:3}},shifts:[mkShift('s1','2027-03-01','t1','l1','svc2',['p3']),baseShifts[1],baseShifts[2]]}};
const failMovedGroup=pw.patchWeekGrid(host,ctx,movedGroup,movedGroup.shifts,mkHooks(false));
// 3) Add a new shift
const addedShift={{...data2,workspace:{{...data2.workspace,revision:3}},shifts:[...nextShifts,mkShift('s4','2027-03-02','t2','l2','svc2',['p1'])]}};
const failAdded=pw.patchWeekGrid(host,ctx,addedShift,addedShift.shifts,mkHooks(false));
// 4) Detached host
host.remove();
const failDetached=pw.patchWeekGrid(host,ctx,data2,data2.shifts,mkHooks(false));

console.log(JSON.stringify({{dryOk,dryUntouched,dryDomSame:beforeDryDom===afterDryOkDom,beforeDrySr,afterDryOkSr,patched,identity,parity,failMovedDay,failMovedGroup,failAdded,failDetached}}));
"""
    got = _run_node(script)
    assert got['dryOk'] is True
    assert got['dryUntouched'] is True
    assert got['dryDomSame'] is True, "patchWeekGrid(..., dryRun=true) mutated the live DOM!"
    assert got['beforeDrySr'] == got['afterDryOkSr'], f"dryRun mutated coverage .sr-only textContent: {got['beforeDrySr']} -> {got['afterDryOkSr']}"
    assert 'Covered' in got['beforeDrySr']
    assert got['patched'] is True
    assert all(got['identity'].values()), f"DOM identity mismatch: {got['identity']}"
    assert got['parity']['s1'] is True
    assert got['parity']['s2'] is True, f"s2 mismatch: patched={got['parity']['s2Snap']} fresh={got['parity']['freshS2Snap']}"
    assert got['parity']['s3'] is True
    assert got['parity']['s2SrText'] == got['parity']['freshS2SrText'] == ['Unknown']
    assert got['failMovedDay'] is False
    assert got['failMovedGroup'] is False
    assert got['failAdded'] is False
    assert got['failDetached'] is False


def test_month_builds_only_kept_lines_and_redraws_a_newly_urgent_group(client_modules):
    from .test_client_schedule_facts import gap, session, workspace

    shifts = [session(key, [key]) for key in 'abcdef']
    data = workspace(shifts, coverage=[gap(s['id'], 1, 1) for s in shifts])
    script = FAKE_DOM + DOM_EXTRA + f"""
const month=await import({json.dumps((client_modules / 'schedule_month.js').as_uri())});
const {{getSchedulePatcher}}=await import({json.dumps((client_modules / 'schedule_patch.js').as_uri())});
const data={json.dumps(data)};
""" + """
const day='2027-03-01', host=document.createElement('div'), opts={show:'names',cells:'names'};
body.append(host);
const built=[],drags=[],opens=[];
const shown=key=>({key,name:key,hue:'teal',icon(){built.push(key);return document.createElement('i');}});
const board=data=>({
  data,sessions:data.shifts,ctx:{me:{},catalogues:{people:[]}},days:[day],weekStart:0,today:'',zone:'UTC',
  density:'compact',heads:{trouble:true},legend:{mark:n=>n,tag:()=>null},
  hooks:{editable:true,selected:new Set(),dnd:(n,p)=>drags.push(p.person_id)},
  name:id=>id,fullName:id=>id,open:(...args)=>opens.push(args),duty:s=>shown(s.id),
  groups:ss=>ss.map(s=>({shown:shown(s.id),sessions:[s]}))
});
const read=h=>h.querySelectorAll('.wl-line').map(n=>[n.dataset.session,n.getAttribute('aria-label'),n.className]);
month.monthLayout(host,board(data),opts);
const before=read(host),initialIcons=built.splice(0),initialDrags=drags.splice(0);
host.querySelector('.wl-rest').click();
// Saving d suppresses its old check. The waiting e and the new problem on f displace b and c.
const next={...data,shifts:data.shifts.map(s=>s.id==='d'?{...s,saving:'saving'}:s),
  workspace:{...data.workspace,validation:{...data.workspace.validation,stale_shift_ids:['d','e'],
  findings:[{shift_id:'f',severity:'error',code:'RULE_X',message:'Fix this'}]}}};
const patch=getSchedulePatcher(host),change={board:board(next),options:opts};
const prepared=patch({...change,dryRun:true}),during=read(host),patched=patch(change);
const after=read(host),patchIcons=built.splice(0);
host.querySelectorAll('.wl-line')[2].click();
const fresh=document.createElement('div');month.monthLayout(fresh,board(next),opts);
const paper=document.createElement('div');month.monthLayout(paper,{...board(next),hooks:undefined},{...opts,whole:true});
const diff=document.createElement('div');
month.monthLayout(diff,board(next),{...opts,show:'diff',usual:()=>({start:'09:00',end:'13:00'})});
console.log(JSON.stringify({before,initialIcons,initialDrags,opens,prepared,during,patched,after,patchIcons,
  fresh:read(fresh),paper:read(paper),diff:read(diff)}));
"""
    got = _run_node(script)
    assert [line[0] for line in got['before']] == ['a', 'b', 'c', 'd e f']
    assert got['prepared'] and got['during'] == got['before'] and got['patched']
    assert got['after'] == got['fresh']
    assert [line[0] for line in got['after']] == ['a', 'e', 'f', 'b c d']
    assert 'checking' in got['after'][1][1].lower() and 'Fix this' in got['after'][2][1]
    assert got['opens'] == [['day', '2027-03-01', ['2027-03-01']], ['session', 'f', list('abcdef')]]
    assert [line[0] for line in got['paper']] == list('abcdef')
    assert got['initialIcons'] == got['initialDrags'] == list('abc')
    assert got['patchIcons'] == list('aef')
    # A session can have a separate line for an unusual time. Hidden IDs retain first occurrence order.
    assert [line[0] for line in got['diff']] == ['e', 'f', 'e', 'd a b c f']
    assert '6 more lines' in got['diff'][-1][1] and 'Must fix: Fix this' in got['diff'][-1][1]


def test_month_layout_incremental_patch_identity_parity_and_fail_closed(client_modules):
    """schedule_layouts.patchLayout patches ONLY affected day card(s) and week header(s) in place, preserves exact DOM
    identity (`===`) on all untouched day cards, matches a fresh full monthLayout render identically, and fails closed
    on structural changes."""
    script = FAKE_DOM + DOM_EXTRA + f"""
globalThis.requestAnimationFrame=f=>f();

const layouts=await import({json.dumps((client_modules / 'schedule_layouts.js').as_uri())});

const people=[
  {{id:'p1',person_id:'p1',first_name:'Alex',last_name:'Smith',display_name:'Alex Smith'}},
  {{id:'p2',person_id:'p2',first_name:'Sam',last_name:'Khan',display_name:'Sam Khan'}},
  {{id:'p3',person_id:'p3',first_name:'Lee',last_name:'Patel',display_name:'Lee Patel'}},
];
const days=Array.from({{length:14}},(_,i)=>`2027-03-${{String(i+1).padStart(2,'0')}}`);
const mkShift=(id,day,pids)=>({{
  id,assignment_type_id:'t1',location_id:'l1',service_ids:['svc1'],
  start:day+'T08:00:00Z',end:day+'T12:00:00Z',locked:false,cancelled:false,context:false,
  type_snapshot:{{name:'Clinic',definition:{{}}}},
  participants:pids.map((pid,i)=>({{id:id+'-a'+i,person_id:pid,team_lead:false,supervisor_person_id:null}})),
}});
const shifts1=[mkShift('s1','2027-03-01',['p1']),mkShift('s2','2027-03-02',['p2']),mkShift('s3','2027-03-10',['p2'])];
const mkData=(rev,shifts,findings=[])=>({{
  workspace:{{id:'w1',status:'draft',revision:rev,starts_on:'2027-03-01',ends_on:'2027-04-01',
    validation:{{findings,coverage:shifts.map(s=>({{shift_id:s.id,status:'covered',required:1,places_needed:1,places_filled:s.participants.length,places_open:Math.max(0,1-s.participants.length),available_eligible:s.participants.length}}))}}}},
  shifts,
}});
const dims={{
  keys:()=>['svc1'],
  groups:(ss)=>[{{key:'svc1',name:'General',hue:'teal',icon:null,sessions:[...ss]}}],
  name:(_dim,key)=>key==='svc1'?'General':String(key),
  icon:()=>null,hue:()=>'teal',tint:()=>'teal',openOf:()=>0,
  groupLabel:'General',
}};
const view={{layout:'month',monthShow:'names',cells:'names',group:'service',then:'none',size:{{density:'cosy',text:0}},
  shadeWeekends:false,head:{{count:true,trouble:true,away:true,wish:true}},layers:{{leave:false,wishes:false}},props:null}};
const mkInput=(data)=>({{
  ctx:{{me:{{person_id:'p1',organisation:{{timezone:'UTC',week_start:0}}}},catalogues:{{people,locations:[{{id:'l1',name:'Room 1'}}],services:[{{id:'svc1',name:'General'}}]}}}},
  data,sessions:data.shifts,days,paper:false,today:'2027-03-01',zone:'UTC',weekStart:0,view,
  legend:{{mark:n=>n,tag:()=>null,root:document.createElement('ul')}},
  name:p=>p?.display_name||'',change(){{}},open(){{}},go(){{}},dims,
}});

const data1=mkData(1,shifts1);
const host=document.createElement('div');body.append(host);
layouts.drawLayout(host,mkInput(data1));

const cardOf=(root,day)=>root.querySelectorAll('.wl-day').find(c=>c.querySelector('.wl-day-head')?.getAttribute('data-day')===day);
const weekHeads=(root)=>root.querySelectorAll('.wl-month-week');
const beforeCards=new Map(days.map(d=>[d,cardOf(host,d)]));
const beforeWeek0=weekHeads(host)[0];
const beforeWeek1=weekHeads(host)[1];

// Edit ONLY s1 on 2027-03-01 (p1 -> p3 + add error finding)
const shifts2=[mkShift('s1','2027-03-01',['p3']),shifts1[1],shifts1[2]];
const data2=mkData(2,shifts2,[{{severity:'error',code:'RULE_Y',shift_id:'s1',message:'Rule Y'}}]);
const dryOk=layouts.patchLayout(host,mkInput(data2),true);
const dryUntouched=(cardOf(host,'2027-03-01')===beforeCards.get('2027-03-01'));
const patched=layouts.patchLayout(host,mkInput(data2),false);

const untouchedKept=days.slice(1).every(d=>cardOf(host,d)===beforeCards.get(d));
const day1Replaced=cardOf(host,'2027-03-01')!==beforeCards.get('2027-03-01');
const week0Replaced=weekHeads(host)[0]!==beforeWeek0;
const week1Kept=weekHeads(host)[1]===beforeWeek1;

// Parity check against a fresh full drawLayout of data2
const freshHost=document.createElement('div');body.append(freshHost);
layouts.drawLayout(freshHost,mkInput(data2));
const daySnap=(root,d)=>{{
  const c=cardOf(root,d);
  return {{cls:c.className,text:c.textContent,headAria:c.querySelector('.wl-day-head')?.getAttribute('aria-label'),
    lines:c.querySelectorAll('.wl-line').map(l=>({{cls:l.className,text:l.textContent,aria:l.getAttribute('aria-label')}}))}};
}};
const parityDay1=JSON.stringify(daySnap(host,'2027-03-01'))===JSON.stringify(daySnap(freshHost,'2027-03-01'));
const parityDay2=JSON.stringify(daySnap(host,'2027-03-02'))===JSON.stringify(daySnap(freshHost,'2027-03-02'));

// Fail-closed: moving s1 across days returns false
const moved=mkData(3,[mkShift('s1','2027-03-05',['p3']),shifts1[1],shifts1[2]]);
const failMoved=layouts.patchLayout(host,mkInput(moved),false);

console.log(JSON.stringify({{dryOk,dryUntouched,patched,untouchedKept,day1Replaced,week0Replaced,week1Kept,parityDay1,parityDay2,failMoved}}));
"""
    got = _run_node(script)
    assert got['dryOk'] is True
    assert got['dryUntouched'] is True
    assert got['patched'] is True
    assert got['untouchedKept'] is True
    assert got['day1Replaced'] is True
    assert got['week0Replaced'] is True
    assert got['week1Kept'] is True
    assert got['parityDay1'] is True
    assert got['parityDay2'] is True
    assert got['failMoved'] is False


def test_week_grid_dry_run_never_mutates_dom_on_success_or_late_fail_closed(client_modules):
    """Regression test for P0-Blocker on PR #5657: patchWeekGrid(..., dryRun=true) must never mutate
    the live DOM or coverage .sr-only textContent—neither when dryRun succeeds nor when a later guard
    (such as weekView.look.rows row-order change) causes dryRun to fail closed."""
    script = FAKE_DOM + DOM_EXTRA + f"""
globalThis.requestAnimationFrame=f=>f();

const pw=await import({json.dumps((client_modules / 'planner_week.js').as_uri())});
const pl=await import({json.dumps((client_modules / 'person_label.js').as_uri())});

const ctx={{
  me:{{person_id:'p1',organisation:{{timezone:'UTC',week_start:0}},roles:['coordinator']}},
  permits:()=>true,
  catalogues:{{
    people:[
      {{id:'p1',first_name:'Alex',last_name:'Smith',display_name:'Alex Smith',active:true}},
      {{id:'p2',first_name:'Sam',last_name:'Khan',display_name:'Sam Khan',active:true}},
      {{id:'p3',first_name:'Lee',last_name:'Patel',display_name:'Lee Patel',active:true}},
    ],
    locations:[{{id:'l1',name:'Ward A'}},{{id:'l2',name:'Ward B'}}],
    services:[{{id:'svc1',name:'General'}}],
    assignment_types:[
      {{id:'t1',name:'Clinic AM',definition:{{}}}},
      {{id:'t2',name:'Clinic PM',definition:{{}}}},
    ],
    categories:[],programmes:[],memberships:[],programme_memberships:[],
  }},
}};
const mkShift=(id,day,typeId,locId,people,extra={{}})=>({{
  id,assignment_type_id:typeId,location_id:locId,service_ids:['svc1'],
  start:day+(typeId==='t1'?'T08:00:00Z':'T13:00:00Z'),
  end:day+(typeId==='t1'?'T12:00:00Z':'T17:00:00Z'),
  locked:false,cancelled:false,context:false,
  type_snapshot:{{name:typeId==='t1'?'Clinic AM':'Clinic PM',definition:{{requirements:[{{minimum:1}}]}}}},
  participants:people.map((pid,i)=>({{id:id+'-a'+i,person_id:pid,team_lead:false,supervisor_person_id:null}})),
  ...extra,
}});
const days=['2027-03-01','2027-03-02'];
const period={{days,unit:'week',start:days[0],end:days[1],label:'Mar 2027'}};
// Two sibling rows inside the SAME group (svc1) so weekView.look.rows can reorder them.
const baseShifts=[
  mkShift('s1','2027-03-01','t1','l1',['p1']),
  mkShift('s2','2027-03-02','t1','l1',['p2']),
  mkShift('s3','2027-03-01','t2','l2',['p3']),
];
const mkCov=(shifts)=>shifts.map(s=>({{
  shift_id:s.id,status:s.participants.length?'covered':'gap',required:1,
  places_needed:1,places_filled:s.participants.length,places_open:Math.max(0,1-s.participants.length),
  scheduled:s.participants.length,available_eligible:s.participants.length,
}}));
const data1={{
  workspace:{{id:'w1',status:'draft',revision:1,starts_on:'2027-03-01',ends_on:'2027-03-08',
    validation_current:true,validation:{{findings:[],coverage:mkCov(baseShifts)}}}},
  shifts:baseShifts,
}};
const mkHooks=(fresh)=>({{
  name:p=>pl.displayName(p),code:p=>p?.first_name||'',details(){{}},view(){{}},
  dnd:n=>n,proposal:null,editable:true,fresh,selected:new Set(),onSelect(){{}},refresh:async()=>{{}},
}});
const serializeDom=(node)=>{{
  if(node.tagName==='#TEXT')return node.textContent;
  const attrs=Object.keys(node.attrs||{{}}).sort().map(k=>`${{k}}=${{JSON.stringify(node.attrs[k])}}`).join(' ');
  const data=Object.keys(node.dataset||{{}}).sort().map(k=>`data-${{k}}=${{JSON.stringify(node.dataset[k])}}`).join(' ');
  const flags=`${{node.hidden?' hidden':''}}${{node.disabled?' disabled':''}}`;
  const kids=(node.childNodes||[]).map(serializeDom).join('');
  return `<${{node.tagName}}${{attrs?' '+attrs:''}}${{data?' '+data:''}}${{flags}}>${{kids}}</${{node.tagName}}>`;
}};
const srTexts=(root)=>root.querySelectorAll('.wk-coverage-state > .sr-only').map(s=>s.textContent);

const host=document.createElement('div');body.append(host);
host.append(pw.weekGrid(ctx,data1,data1.shifts,period,()=>{{}},mkHooks(true)));

// Lock s3 on row 2 and flip fresh true -> false so s1 and s2 enter srCoverageUpdates ("Covered" -> "Unknown").
const nextShifts=[
  baseShifts[0],
  baseShifts[1],
  mkShift('s3','2027-03-01','t2','l2',['p3'],{{locked:true}}),
];
const data2={{
  workspace:{{id:'w1',status:'draft',revision:2,starts_on:'2027-03-01',ends_on:'2027-03-08',
    validation_current:false,
    validation:{{scope:'command_changes',changed_shift_ids:['s3'],findings:[],coverage:mkCov(nextShifts)}}}},
  shifts:nextShifts,
}};

const beforeDom=serializeDom(host);
const beforeSr=srTexts(host);

// Case 1: dryRun succeeds -> serialized DOM and coverage .sr-only textContent must be 100% unchanged.
const dryOk=pw.patchWeekGrid(host,ctx,data2,data2.shifts,mkHooks(false),true);
const afterSuccessDom=serializeDom(host);
const afterSuccessSr=srTexts(host);

// Case 2: dryRun fails closed at the late weekView.look.rows row-order guard -> DOM and .sr-only must still be 100% unchanged.
const prevLook=pw.weekView.look;
pw.weekView.look={{rows:(a,b)=>(b.some(s=>s.locked)?1:0)-(a.some(s=>s.locked)?1:0)}};
const dryFailOrder=pw.patchWeekGrid(host,ctx,data2,data2.shifts,mkHooks(false),true);
pw.weekView.look=prevLook;
const afterFailDom=serializeDom(host);
const afterFailSr=srTexts(host);

// Case 3: real patch (dryRun=false) now applies the srCoverageUpdates -> .sr-only updates to "Unknown".
const applied=pw.patchWeekGrid(host,ctx,data2,data2.shifts,mkHooks(false),false);
const afterApplySr=srTexts(host);

console.log(JSON.stringify({{
  beforeSr,dryOk,successDomSame:beforeDom===afterSuccessDom,afterSuccessSr,
  dryFailOrder,failDomSame:beforeDom===afterFailDom,afterFailSr,
  applied,afterApplySr,
}}));
"""
    got = _run_node(script)
    assert got['beforeSr'] == ['Covered', 'Covered', 'Covered']
    assert got['dryOk'] is True
    assert got['successDomSame'] is True, "dryRun=true mutated serialized DOM on success"
    assert got['afterSuccessSr'] == got['beforeSr'], f"dryRun=true mutated .sr-only on success: {got['afterSuccessSr']}"
    assert got['dryFailOrder'] is False, "expected weekView.look.rows row-order guard to fail closed"
    assert got['failDomSame'] is True, "dryRun=true mutated serialized DOM before failing closed"
    assert got['afterFailSr'] == got['beforeSr'], f"dryRun=true mutated .sr-only before failing closed: {got['afterFailSr']}"
    assert got['applied'] is True
    assert got['afterApplySr'] == ['Unknown', 'Unknown', 'Unknown']


def test_week_grid_saving_only_and_bench_affected_people_stay_minimal(client_modules):
    """Regression test for #4591 + #4496:
    1. Optimistic savingOnly repaints replace only the edited cell and keep rowHead/dayHead/untouched cells intact.
    2. People-bench patchUnder receives only people whose bench-visible assignment, attendance, or quota changed
       (empty on supervisor-only or saving-state transitions; exact diff on participant add/remove or quota change)."""
    script = FAKE_DOM + DOM_EXTRA + f"""
globalThis.requestAnimationFrame=f=>f();

const pw=await import({json.dumps((client_modules / 'planner_week.js').as_uri())});
const pl=await import({json.dumps((client_modules / 'person_label.js').as_uri())});
const sp=await import({json.dumps((client_modules / 'schedule_patch.js').as_uri())});
const ss=await import({json.dumps((client_modules / 'saving_shown.js').as_uri())});

const ctx={{
  me:{{person_id:'p1',organisation:{{timezone:'UTC',week_start:0}},roles:['coordinator']}},
  permits:()=>true,
  catalogues:{{
    people:[
      {{id:'p1',first_name:'Alex',last_name:'Smith',display_name:'Alex Smith',active:true}},
      {{id:'p2',first_name:'Sam',last_name:'Khan',display_name:'Sam Khan',active:true}},
      {{id:'p3',first_name:'Lee',last_name:'Patel',display_name:'Lee Patel',active:true}},
      {{id:'p4',first_name:'Dana',last_name:'Ng',display_name:'Dana Ng',active:true}},
    ],
    locations:[{{id:'l1',name:'Ward A'}}],
    services:[{{id:'svc1',name:'General'}}],
    assignment_types:[{{id:'t1',name:'Clinic AM',definition:{{}}}}],
    categories:[],programmes:[],memberships:[],programme_memberships:[],
  }},
}};
const mkShift=(id,day,participants)=>({{
  id,assignment_type_id:'t1',location_id:'l1',service_ids:['svc1'],
  start:day+'T08:00:00Z',end:day+'T12:00:00Z',
  locked:false,cancelled:false,context:false,
  type_snapshot:{{name:'Clinic AM',definition:{{requirements:[{{minimum:1}}]}}}},
  attributes:{{}},
  participants,
}});
const days=['2027-03-01','2027-03-02'];
const period={{days,unit:'week',start:days[0],end:days[1],label:'Mar 2027'}};
const pBase=[
  {{id:'a1',person_id:'p1',participation:'trainee',supervisor_person_id:'p2',team_lead:false}},
  {{id:'a2',person_id:'p2',participation:'supervisor',supervisor_person_id:null,team_lead:false}},
  {{id:'a3',person_id:'p3',participation:'supervisor',supervisor_person_id:null,team_lead:false}},
];
const s1=mkShift('s1','2027-03-01',pBase);
const s2=mkShift('s2','2027-03-02',[{{id:'a4',person_id:'p2',participation:'supervisor',supervisor_person_id:null,team_lead:false}}]);
const mkCov=(shifts)=>shifts.map(s=>({{
  shift_id:s.id,status:'covered',required:1,places_needed:1,places_filled:s.participants.length,
  places_open:0,scheduled:s.participants.length,available_eligible:s.participants.length,
}}));
const quota1=[{{person_id:'p1',metric:'duties',actual:1,amount:5}},{{person_id:'p2',metric:'duties',actual:2,amount:5}}];
const data1={{
  workspace:{{id:'w1',status:'draft',revision:1,starts_on:'2027-03-01',ends_on:'2027-03-08',
    validation_current:true,validation:{{findings:[],coverage:mkCov([s1,s2]),quota_report:{{rows:quota1}}}}}},
  shifts:[s1,s2],
}};
const mkHooks=(fresh)=>({{
  name:p=>pl.displayName(p),code:p=>p?.first_name||'',details(){{}},view(){{}},
  dnd:n=>n,proposal:null,editable:true,fresh,selected:new Set(),onSelect(){{}},refresh:async()=>{{}},
}});

const benchCalls=[];
const prevLook=pw.weekView.look;
pw.weekView.look={{
  heading(){{}},row(){{}},summary:()=>null,
  under:()=>document.createElement('section'),
  patchUnder:(root,_host,people)=>{{benchCalls.push([...(people||[])].sort());return root;}},
  fill:()=>false,
}};
try{{
  const host=document.createElement('div');body.append(host);
  const root=pw.weekGrid(ctx,data1,data1.shifts,period,()=>{{}},mkHooks(true));
  host.append(root);
  const patch=sp.getSchedulePatcher(root);

  const cellOf=(sid)=>host.querySelectorAll('.wk-cell').find(c=>c.dataset.session===sid);
  const rowHead=()=>host.querySelector('.wk-rowhead');
  const dayHeads=()=>host.querySelectorAll('.wk-head .wk-day');

  const beforeS1Cell=cellOf('s1'),beforeS2Cell=cellOf('s2'),beforeRowHead=rowHead(),beforeDay1Head=dayHeads()[0];

  // 1) Optimistic supervisor-only change via showSaving -> savingOnly patch.
  const form=document.createElement('form');
  const supChangedParticipants=[
    {{...pBase[0],supervisor_person_id:'p3'}},pBase[1],pBase[2],
  ];
  const sentPayload={{workspace_id:'w1',shift_id:'s1',attributes:{{}},participants:supChangedParticipants}};
  let savingPatched=false;
  const shown=ss.showSaving({{
    form,rota:'w1',shift:s1,sent:sentPayload,from:1,label:'Clinic AM',
    park:()=>({{back(){{}},end(){{}}}}),
    draw:()=>{{savingPatched=!!patch?.({{savingOnly:true}});return savingPatched;}},
    version:()=>1,show:async()=>{{}},now:()=>s1,
  }});
  const afterSaving={{
    shown,savingPatched,
    s1CellReplaced:cellOf('s1')!==beforeS1Cell,
    hasSavingMark:cellOf('s1').querySelectorAll('.wk-saving').length===1,
    rowHeadKept:rowHead()===beforeRowHead,
    day1HeadKept:dayHeads()[0]===beforeDay1Head,
    s2CellKept:cellOf('s2')===beforeS2Cell,
    benchAffected:benchCalls.at(-1),
  }};

  // 2) Confirmed settlement for the supervisor-only change -> benchAffected still empty; dayHead updates for stale check.
  const s1Confirmed=mkShift('s1','2027-03-01',supChangedParticipants);
  ss.confirmSaving('w1',sentPayload,()=>s1Confirmed);
  form.dispatchEvent(new Event('rota-form-saved'));
  const data2={{
    workspace:{{id:'w1',status:'draft',revision:2,starts_on:'2027-03-01',ends_on:'2027-03-08',
      validation_current:false,validation:{{scope:'command_changes',changed_shift_ids:['s1'],stale_shift_ids:['s1'],
        findings:[],coverage:mkCov([s1Confirmed,s2]),quota_report:{{rows:quota1}}}}}},
    shifts:[s1Confirmed,s2],
  }};
  const settledOk=pw.patchWeekGrid(host,ctx,data2,data2.shifts,mkHooks(false),false);
  const afterSettle={{
    settledOk,
    savingMarkCleared:cellOf('s1').querySelectorAll('.wk-saving').length===0,
    day1HeadReplaced:dayHeads()[0]!==beforeDay1Head,
    benchAffected:benchCalls.at(-1),
  }};

  // 3) Adding a new participant p4 affects ONLY p4 in bench (not p1, p2, p3).
  const s1WithP4=mkShift('s1','2027-03-01',[...supChangedParticipants,{{id:'a5',person_id:'p4',participation:'staff',supervisor_person_id:null,team_lead:false}}]);
  const data3={{
    workspace:{{...data2.workspace,revision:3,validation:{{...data2.workspace.validation,coverage:mkCov([s1WithP4,s2])}}}},
    shifts:[s1WithP4,s2],
  }};
  const addOk=pw.patchWeekGrid(host,ctx,data3,data3.shifts,mkHooks(false),false);
  const afterAdd={{addOk,benchAffected:benchCalls.at(-1)}};

  // 4) Updating quota_report for p2 affects ONLY p2 in bench.
  const quota2=[quota1[0],{{person_id:'p2',metric:'duties',actual:3,amount:5}}];
  const data4={{
    workspace:{{...data3.workspace,revision:4,validation:{{...data3.workspace.validation,quota_report:{{rows:quota2}}}}}},
    shifts:[s1WithP4,s2],
  }};
  const quotaOk=pw.patchWeekGrid(host,ctx,data4,data4.shifts,mkHooks(false),false);
  const afterQuota={{quotaOk,benchAffected:benchCalls.at(-1)}};

  console.log(JSON.stringify({{afterSaving,afterSettle,afterAdd,afterQuota}}));
}}finally{{
  pw.weekView.look=prevLook;
}}
"""
    got = _run_node(script)
    assert got['afterSaving'] == {
        'shown': True,
        'savingPatched': True,
        's1CellReplaced': True,
        'hasSavingMark': True,
        'rowHeadKept': True,
        'day1HeadKept': True,
        's2CellKept': True,
        'benchAffected': [],
    }
    assert got['afterSettle'] == {
        'settledOk': True,
        'savingMarkCleared': True,
        'day1HeadReplaced': True,
        'benchAffected': [],
    }
    assert got['afterAdd'] == {'addOk': True, 'benchAffected': ['p4']}
    assert got['afterQuota'] == {'quotaOk': True, 'benchAffected': ['p2']}


def test_week_and_month_patch_handle_disambiguated_names_and_replaced_bench_in_place(client_modules):
    """Assigning someone who triggers short-name disambiguation on another shift patches ONLY the edited shift and
    the disambiguated shift(s) in place (preserving untouched cells), and weekGrid still updates `.wg-bench` after
    the bench replaces its own DOM element (e.g. choosePlace / clicking Everyone)."""
    script = FAKE_DOM + DOM_EXTRA + f"""
globalThis.requestAnimationFrame=f=>f();

const patch=await import({json.dumps((client_modules / 'schedule_patch.js').as_uri())});
const pw=await import({json.dumps((client_modules / 'planner_week.js').as_uri())});
const sl=await import({json.dumps((client_modules / 'schedule_layouts.js').as_uri())});
const pl=await import({json.dumps((client_modules / 'person_label.js').as_uri())});
pl.useNames({{label:()=>({{parts:['short']}})}});

const peopleList=[
  {{id:'p1',first_name:'Alex',last_name:'Smith',display_name:'Alex Smith',full_name:'Alex Smith',active:true}},
  {{id:'p2',first_name:'Sam',last_name:'Khan',display_name:'Sam Khan',full_name:'Sam Khan',active:true}},
  {{id:'p3',first_name:'Lee',last_name:'Patel',display_name:'Lee Patel',full_name:'Lee Patel',active:true}},
  {{id:'p4',first_name:'Sara',last_name:'Khan',display_name:'Sara Khan',full_name:'Sara Khan',active:true}},
];
const peopleMap=new Map(peopleList.map(p=>[p.id,p]));
const ctx={{
  me:{{person_id:'p1',organisation:{{timezone:'UTC',week_start:0}},roles:['coordinator']}},
  permits:()=>true,
  catalogues:{{
    people:peopleList,
    locations:[{{id:'l1',name:'Ward A'}}],
    services:[{{id:'svc1',name:'General'}}],
    assignment_types:[{{id:'t1',name:'Clinic AM',definition:{{}}}}],
    categories:[],programmes:[],memberships:[],programme_memberships:[],
  }},
}};
const mkShift=(id,day,people)=>({{
  id,assignment_type_id:'t1',location_id:'l1',service_ids:['svc1'],
  start:day+'T08:00:00Z',end:day+'T12:00:00Z',locked:false,cancelled:false,context:false,
  type_snapshot:{{name:'Clinic AM',definition:{{requirements:[{{minimum:1}}]}}}},
  participants:people.map((pid,i)=>({{id:id+'-a'+i,person_id:pid,team_lead:false,supervisor_person_id:null}})),
}});
const mkCov=(shifts)=>shifts.map(s=>({{
  shift_id:s.id,status:s.participants.length?'covered':'gap',required:1,
  places_needed:1,places_filled:s.participants.length,places_open:Math.max(0,1-s.participants.length),
  scheduled:s.participants.length,available_eligible:s.participants.length,
}}));

const days=['2027-03-01','2027-03-02','2027-03-03'];
const period={{days,unit:'week',start:days[0],end:days[2],label:'Mar 2027'}};
const s1Base=mkShift('s1','2027-03-01',[]);
const s2Base=mkShift('s2','2027-03-02',['p2']);
const s3Base=mkShift('s3','2027-03-03',['p3']);
const s1After=mkShift('s1','2027-03-01',['p4']); // Sara Khan collides with Sam Khan on s2!

const changedByName=[...patch.displayedNameChangedShiftIds(
  [s1Base,s2Base,s3Base],[s1After,s2Base,s3Base],peopleMap,false,new Set(['s1'])
)];

const data1={{
  workspace:{{id:'w1',status:'draft',revision:1,starts_on:'2027-03-01',ends_on:'2027-03-08',
    validation_current:true,validation:{{findings:[],coverage:mkCov([s1Base,s2Base,s3Base])}}}},
  shifts:[s1Base,s2Base,s3Base],
}};
const data2={{
  workspace:{{id:'w1',status:'draft',revision:2,starts_on:'2027-03-01',ends_on:'2027-03-08',
    validation_current:true,validation:{{findings:[],coverage:mkCov([s1After,s2Base,s3Base])}}}},
  shifts:[s1After,s2Base,s3Base],
}};
const mkHooks=()=>({{
  name:pl.displayName,code:p=>p?.first_name||'',details(){{}},view(){{}},
  dnd:n=>n,proposal:null,editable:true,fresh:true,selected:new Set(),onSelect(){{}},refresh:async()=>{{}},
}});

// 1. Week grid: patch in place on surname collision + after .wg-bench replaced itself.
const benchPatchLog=[];
const prevLook=pw.weekView.look;
pw.weekView.look={{
  heading(){{}},row(){{}},summary:()=>null,
  under:()=>{{const b=document.createElement('section');b.className='wg-bench';b.dataset.gen='orig';return b;}},
  patchUnder:(root,_host,affected)=>{{benchPatchLog.push({{gen:root.dataset.gen,affected:[...(affected||[])].sort()}});return root;}},
  fill:()=>false,
}};
try{{
  const host=document.createElement('div');body.append(host);
  host.append(pw.weekGrid(ctx,data1,data1.shifts,period,()=>{{}},mkHooks()));
  const cellOf=(root,sid)=>root.querySelectorAll('.wk-cell').find(c=>String(c.dataset.session||'').split(' ').includes(sid));
  const beforeS2=cellOf(host,'s2'),beforeS3=cellOf(host,'s3');
  const beforeS2Text=beforeS2.textContent;
  // Simulate wb_bench redraw() (choosePlace / clicking Everyone) replacing .wg-bench with a fresh element.
  const origBench=host.querySelector('.wg-bench');
  const freshBench=document.createElement('section');freshBench.className='wg-bench';freshBench.dataset.gen='replaced';
  origBench.replaceWith(freshBench);

  const weekPatched=pw.patchWeekGrid(host,ctx,data2,data2.shifts,mkHooks(),false);
  const afterS2=cellOf(host,'s2'),afterS3=cellOf(host,'s3');
  const freshHost=document.createElement('div');body.append(freshHost);
  freshHost.append(pw.weekGrid(ctx,data2,data2.shifts,period,()=>{{}},mkHooks()));

  // 2. Month layout: same surname collision patches s1 + s2 day cards in place and keeps s3 day card ===.
  const mHost=document.createElement('div');body.append(mHost);
  const mView={{layout:'month',monthShow:'names',cells:'names',group:'none',then:'none',hiddenGroups:[],flipped:[],
    sort:[],status:[],search:'',filter:null,hideEmpty:false,size:{{density:'cosy'}},shadeWeekends:true,
    head:{{count:true,trouble:true,away:false,wish:false}},rowHead:{{icon:false,place:true,time:true}},
    layers:{{leave:false,wishes:false}},palette:{{}},bench:{{on:'off'}}}};
  const dims={{
    groups:(list)=>[{{key:'all',name:'All',sessions:[...list]}}],
    name:(_d,k)=>k,keys:()=>[],sessionKeys:()=>[],isOpen:()=>true,tint:()=>'blue',
    icon:()=>'',hue:()=>'blue',clock:()=>'08:00',compare:()=>0,comparePeople:()=>0,trouble:()=>0,
  }};
  const mkMonthIn=(d)=>({{
    ctx,data:d,sessions:d.shifts,only:{{open:false,fix:false}},days,paper:false,today:'2027-03-01',zone:'UTC',weekStart:0,
    view:mView,legend:{{mark(){{}},tag:()=>document.createElement('span')}},name:pl.displayName,
    change(){{}},hooks:mkHooks(),dims,empty:()=>document.createElement('div'),open(){{}},go(){{}},
  }});
  sl.drawLayout(mHost,mkMonthIn(data1));
  const cardOf=(root,day)=>root.querySelectorAll('.wl-day').find(c=>c.textContent.includes(day));
  const mBeforeS3=cardOf(mHost,'3');
  const monthPatched=sl.patchLayout(mHost,mkMonthIn(data2),false);
  const mAfterS3=cardOf(mHost,'3');

  console.log(JSON.stringify({{
    changedByName,
    weekPatched,
    s3Kept:afterS3===beforeS3,
    s2Updated:afterS2!==beforeS2&&afterS2.textContent!==beforeS2Text,
    s2Parity:afterS2.textContent===cellOf(freshHost,'s2').textContent,
    benchPatchLog,
    monthPatched,
    mS3Kept:mAfterS3===mBeforeS3,
  }}));
}}finally{{
  pw.weekView.look=prevLook;
}}
"""
    got = _run_node(script)
    assert got['changedByName'] == ['s2']
    assert got['weekPatched'] is True
    assert got['s3Kept'] is True
    assert got['s2Updated'] is True
    assert got['s2Parity'] is True
    assert got['benchPatchLog'] == [{'gen': 'replaced', 'affected': ['p4']}]
    assert got['monthPatched'] is True
    assert got['mS3Kept'] is True
