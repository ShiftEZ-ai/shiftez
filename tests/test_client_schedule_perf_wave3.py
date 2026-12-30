"""Deterministic client regression tests for Wave 3 / Lane 16 Schedule DOM patch & parallel /parts optimizations:
1. Single-pass prepared patch planning (zero duplicate dryRun+apply diffing) & fast structural shift comparison.
2. roving() zero getClientRects() on non-uniform grids, O(1) focusin, suspendRoving coalescing, and .uniform parity.
3. fitRow() rAF coalescing & width-unchanged skip, observeSize single plannerPutBack.fit frame batching, and O(1) keepFocus.
4. readWindow() parallel remaining /parts pagination (order-preserving, revision-safe, error-safe) & readAhead(true) for People view.
"""
import json
import subprocess

from .test_client_draft_window import app_function
from .test_client_schedule_patch import DOM_EXTRA
from .test_client_toast_save import FAKE_DOM


def _run_node(script: str):
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stdout + out.stderr
    return json.loads(out.stdout)


def test_schedule_patch_structural_equality_and_single_pass_plan(client_modules):
    """sameShiftRender matches shiftRenderSignature across all fields; patchWeekGrid & patchLayout execute diff/validation
    only once across dryRun -> commit (via both planOut.commit() and dryRun=true -> dryRun=false) and fail closed if state
    changes in between."""
    script = FAKE_DOM + DOM_EXTRA + f"""
globalThis.requestAnimationFrame=f=>f();
const sp=await import({json.dumps((client_modules / 'schedule_patch.js').as_uri())});
const pw=await import({json.dumps((client_modules / 'planner_week.js').as_uri())});
const pl=await import({json.dumps((client_modules / 'person_label.js').as_uri())});
const layouts=await import({json.dumps((client_modules / 'schedule_layouts.js').as_uri())});

// 1. sameShiftRender parity with shiftRenderSignature
const sBase={{
  id:'s1',start:'2027-03-08T08:00:00Z',end:'2027-03-08T12:00:00Z',assignment_type_id:'t1',type_revision:1,
  location_id:'l1',service_ids:['svc1'],locked:false,cancelled:false,closed:false,
  cancellation_reason:null,closure_reason:null,uncounted_people:0,context:false,
  attributes:{{note:'a'}},participants:[{{id:'a1',person_id:'p1',team_lead:false,supervisor_person_id:null}}],
  saving:null,double_booking_conflicts:null,absence_reports:null,usual_assignee_unavailability:null,
  supervisor_count:1,trainee_count:0,pairing_credit:null,supervisor_shortfalls:null,
  own_approved_leave_ids:null,approvedLeaveFor:null,leave_status_unknown:false,
}};
const sSame=JSON.parse(JSON.stringify(sBase));
const mutations=[
  {{...sBase,locked:true}},
  {{...sBase,saving:'saving'}},
  {{...sBase,attributes:{{note:'b'}}}},
  {{...sBase,participants:[{{id:'a1',person_id:'p2',team_lead:false,supervisor_person_id:null}}]}},
  {{...sBase,leave_status_unknown:true}},
  {{...sBase,supervisor_shortfalls:[{{code:'SUP'}}]}},
];
const sameParity=sp.sameShiftRender(sBase,sSame)===(sp.shiftRenderSignature(sBase)===sp.shiftRenderSignature(sSame));
const diffParity=mutations.every(m=>sp.sameShiftRender(sBase,m)===false&&(sp.shiftRenderSignature(sBase)!==sp.shiftRenderSignature(m)));

// 2. Single-pass dryRun -> planOut.commit() and dryRun -> apply (counts participant reads on untouched shifts)
const ctx={{
  me:{{person_id:'p1',organisation:{{timezone:'UTC',week_start:0}},roles:['coordinator']}},
  permits:()=>true,
  catalogues:{{
    people:[
      {{id:'p1',first_name:'Alex',last_name:'Smith',display_name:'Alex Smith',active:true}},
      {{id:'p2',first_name:'Sam',last_name:'Khan',display_name:'Sam Khan',active:true}},
      {{id:'p3',first_name:'Lee',last_name:'Patel',display_name:'Lee Patel',active:true}},
    ],
    locations:[{{id:'l1',name:'Room 1'}}],services:[{{id:'svc1',name:'Clinic 1'}}],
    assignment_types:[{{id:'t1',name:'Duty AM',definition:{{requirements:[{{minimum:1}}]}}}}],
    categories:[],programmes:[],memberships:[],programme_memberships:[],
  }},
}};
const days=['2027-03-08','2027-03-09'];
const period={{days,unit:'week',start:days[0],end:days[1],label:'Mar 2027'}};
const mkS=(id,day,pid)=>({{
  id,assignment_type_id:'t1',location_id:'l1',service_ids:['svc1'],
  start:day+'T08:00:00Z',end:day+'T12:00:00Z',locked:false,cancelled:false,context:false,
  type_snapshot:{{name:'Duty AM',definition:{{requirements:[{{minimum:1}}]}}}},
  participants:[{{id:id+'-a',person_id:pid,team_lead:false,supervisor_person_id:null}}],
}});
const s1=mkS('s1','2027-03-08','p1'),s2=mkS('s2','2027-03-09','p2');
const mkCov=ss=>ss.map(s=>({{shift_id:s.id,status:'covered',required:1,places_needed:1,places_filled:1,places_open:0,scheduled:1,available_eligible:1}}));
const d1={{workspace:{{id:'w1',status:'draft',revision:1,starts_on:'2027-03-01',ends_on:'2027-03-31',validation_current:true,validation:{{findings:[],coverage:mkCov([s1,s2])}}}},shifts:[s1,s2]}};
const hooks={{name:p=>pl.displayName(p),code:p=>p?.first_name||'',details(){{}},view(){{}},dnd:n=>n,proposal:null,editable:true,fresh:true,selected:new Set(),onSelect(){{}},refresh:async()=>{{}}}};

const host=document.createElement('div');body.append(host);
host.append(pw.weekGrid(ctx,d1,d1.shifts,period,()=>{{}},hooks));

let s2Reads=0;
const s2Watched={{...s2}};
const origS2Parts=s2.participants;
Object.defineProperty(s2Watched,'participants',{{enumerable:true,get(){{s2Reads++;return origS2Parts;}}}});
const s1Next=mkS('s1','2027-03-08','p3');
const d2={{workspace:{{...d1.workspace,revision:2,validation:{{findings:[],coverage:mkCov([s1Next,s2Watched])}}}},shifts:[s1Next,s2Watched]}};
const plan={{}};
const dryOk=pw.patchWeekGrid(host,ctx,d2,d2.shifts,hooks,true,plan);
const readsAfterDry=s2Reads;
const committed=plan.commit();
const readsAfterCommit=s2Reads;
// Second commit of the same stale plan must fail closed because `cur` moved forward!
const staleReplay=plan.commit();

// Also verify dryRun=true -> dryRun=false reuses the cached plan without re-diffing untouched shifts!
const s1Third=mkS('s1','2027-03-08','p1');
const d3={{workspace:{{...d1.workspace,revision:3,validation:{{findings:[],coverage:mkCov([s1Third,s2Watched])}}}},shifts:[s1Third,s2Watched]}};
s2Reads=0;
const dry3=pw.patchWeekGrid(host,ctx,d3,d3.shifts,hooks,true);
const reads3Dry=s2Reads;
const app3=pw.patchWeekGrid(host,ctx,d3,d3.shifts,hooks,false);
const reads3Apply=s2Reads;

// 3. Month layout single-pass planOut.commit()
const dims={{keys:()=>['svc1'],groups:ss=>[{{key:'svc1',name:'Clinic 1',hue:'teal',icon:null,sessions:[...ss]}}],name:()=>'Clinic 1',icon:()=>null,hue:()=>'teal',tint:()=>'teal',openOf:()=>0,groupLabel:'Clinic 1'}};
const view={{layout:'month',monthShow:'names',cells:'names',group:'service',then:'none',size:{{density:'cosy',text:0}},shadeWeekends:false,head:{{count:true,trouble:true,away:false,wish:false}},layers:{{leave:false,wishes:false}},props:null}};
const mkM=d=>({{ctx,data:d,sessions:d.shifts,days,paper:false,today:'2027-03-08',zone:'UTC',weekStart:0,view,legend:{{mark:n=>n,tag:()=>null,root:document.createElement('ul')}},name:p=>p?.display_name||'',change(){{}},open(){{}},go(){{}},dims}});
const mHost=document.createElement('div');body.append(mHost);
layouts.drawLayout(mHost,mkM(d1));
const mPlan={{}};
const mDry=layouts.patchLayout(mHost,mkM(d2),true,mPlan);
const mCommit=mPlan.commit();
const mStale=mPlan.commit();

console.log(JSON.stringify({{sameParity,diffParity,dryOk,committed,staleReplay,readsDeltaPlan:readsAfterCommit-readsAfterDry,dry3,app3,readsDeltaCached:reads3Apply-reads3Dry,mDry,mCommit,mStale}}));
"""
    got = _run_node(script)
    assert got['sameParity'] is True
    assert got['diffParity'] is True
    assert got['dryOk'] is True and got['committed'] is True and got['staleReplay'] is False
    # Untouched shift participants are only read for viewName/buildViewName, NOT re-diffed!
    assert got['readsDeltaPlan'] <= 2, got
    assert got['dry3'] is True and got['app3'] is True
    assert got['readsDeltaCached'] <= 2, got
    assert got['mDry'] is True and got['mCommit'] is True and got['mStale'] is False


def test_roving_avoids_get_client_rects_on_week_grid_and_coalesces_mutations(client_modules):
    """On standard grids (.wk-grid), roving() never calls getClientRects() during mount, suspendRoving patches,
    or focusin transitions, while preserving exact single-tab-stop WCAG roving tabindex and still checking
    getClientRects() on .people-grid.uniform where CSS hides chips without [hidden]."""
    script = FAKE_DOM + DOM_EXTRA + f"""
let frames=[];
globalThis.requestAnimationFrame=fn=>{{frames.push(fn);return frames.length;}};
const observers=[];
globalThis.MutationObserver=class{{
  constructor(cb){{this.cb=cb;this.records=[];observers.push(this);}}
  observe(){{}}
  disconnect(){{}}
  takeRecords(){{return this.records.splice(0);}}
}};
let rectCalls=0;
N.prototype.getClientRects=function(){{rectCalls++;return this._cssHidden?[]:[{{left:0,top:0,right:40,bottom:20,width:40,height:20}}];}};
const _m=N.prototype.matches;
N.prototype.matches=function(s){{if(s===':disabled')return !!this.disabled;return _m.call(this,s);}};

const pw=await import({json.dumps((client_modules / 'planner_week.js').as_uri())});

// 1. Standard .wk-grid: 0 getClientRects() calls on initial settle, bulk suspendRoving mutation, and O(1) focusin.
const grid=document.createElement('div');grid.className='wk-grid';grid.setAttribute('role','grid');
const scroller=document.createElement('div');scroller.append(grid);body.append(scroller);
const btns=[];
for(let i=0;i<20;i++){{
  const cell=document.createElement('div');cell.setAttribute('role','gridcell');
  const b=document.createElement('button');b.textContent='Btn '+i;cell.append(b);grid.append(cell);btns.push(b);
}}
pw.roving(grid,scroller);
for(const f of frames.splice(0))f();
const afterMountRects=rectCalls;
const stopsAfterMount=btns.filter(b=>b.getAttribute('tabindex')==='0').length;

// Bulk patch via suspendRoving: add a new cell while keeping current stop connected.
const newCell=document.createElement('div');newCell.setAttribute('role','gridcell');
const newBtn=document.createElement('button');newBtn.textContent='New';newCell.append(newBtn);
pw.suspendRoving(grid,()=>{{
  grid.append(newCell);
  observers.at(-1).records.push({{addedNodes:[newCell],removedNodes:[]}});
}});
for(const f of frames.splice(0))f();
const afterPatchRects=rectCalls;
const newBtnTab=newBtn.getAttribute('tabindex');
const totalStopsAfterPatch=[...btns,newBtn].filter(b=>b.getAttribute('tabindex')==='0').length;

// O(1) focusin transition: moves tabindex="0" from btns[0] to btns[5] with 0 getClientRects() and 0 grid.querySelectorAll!
let qsaCalls=0;
const origQsa=grid.querySelectorAll.bind(grid);
grid.querySelectorAll=(sel)=>{{qsaCalls++;return origQsa(sel);}};
const fe=new Event('focusin',{{bubbles:true}});
Object.defineProperty(fe,'target',{{value:btns[5]}});
grid.dispatchEvent(fe);
const afterFocusRects=rectCalls;
const focusinQsaCalls=qsaCalls;
const btn0Tab=btns[0].getAttribute('tabindex');
const btn5Tab=btns[5].getAttribute('tabindex');

// 2. .people-grid.uniform: CSS-hidden first chip is skipped via getClientRects()!
const uGrid=document.createElement('div');uGrid.className='people-grid uniform';uGrid.setAttribute('role','grid');
const uScroller=document.createElement('div');uScroller.append(uGrid);body.append(uScroller);
const c1=document.createElement('div');c1.setAttribute('role','gridcell');
const hiddenChip=document.createElement('button');hiddenChip.textContent='Folded';hiddenChip._cssHidden=true;c1.append(hiddenChip);
const shownMore=document.createElement('button');shownMore.textContent='+2';c1.append(shownMore);
uGrid.append(c1);
rectCalls=0;
pw.roving(uGrid,uScroller);
for(const f of frames.splice(0))f();
const uniformRects=rectCalls;
const uniformPickedShown=shownMore.getAttribute('tabindex')==='0'&&hiddenChip.getAttribute('tabindex')==='-1';

console.log(JSON.stringify({{
  afterMountRects,stopsAfterMount,afterPatchRects,newBtnTab,totalStopsAfterPatch,
  afterFocusRects,focusinQsaCalls,btn0Tab,btn5Tab,uniformRects,uniformPickedShown,
}}));
"""
    got = _run_node(script)
    assert got['afterMountRects'] == 0, got
    assert got['stopsAfterMount'] == 1, got
    assert got['afterPatchRects'] == 0, got
    assert got['newBtnTab'] == '-1', got
    assert got['totalStopsAfterPatch'] == 1, got
    assert got['afterFocusRects'] == 0, got
    assert got['focusinQsaCalls'] == 0, got
    assert got['btn0Tab'] == '-1' and got['btn5Tab'] == '0', got
    assert got['uniformRects'] > 0, got
    assert got['uniformPickedShown'] is True, got


def test_fit_row_coalescing_size_batching_and_fast_keep_focus(client_modules):
    """fitRow coalesces rapid mutations to 1 rAF and skips unchanged-width refits; observeSize callbacks in one frame
    share a single plannerPutBack.fit batch; keepFocus restores focus by data-focus-key/data-shift without scanning
    unrelated controls across the document."""
    script = FAKE_DOM + DOM_EXTRA + f"""
let frames=[];
globalThis.requestAnimationFrame=fn=>{{frames.push(fn);return frames.length;}};
globalThis.cancelAnimationFrame=()=>{{}};
let resizeCb=null;
globalThis.ResizeObserver=class{{constructor(cb){{resizeCb=cb;}}observe(){{}}unobserve(){{}}disconnect(){{}}}};
const mObservers=[];
globalThis.MutationObserver=class{{constructor(cb){{this.cb=cb;mObservers.push(this);}}observe(){{}}disconnect(){{}}}};

const dom=await import({json.dumps((client_modules / 'dom.js').as_uri())});

// 1. fitRow coalescing & width-unchanged skip
const parent=dom.el('div');
const row=dom.el('div',{{class:'planner-bar'}});
parent.append(row);body.append(parent);
let clippedCalls=0,isClipped=false;
dom.fitRow(row,['tight','tighter'],()=>{{clippedCalls++;return isClipped;}});
// Flush initial ResizeObserver notification
resizeCb([{{target:parent,borderBoxSize:[{{inlineSize:1000,blockSize:40}}],contentRect:{{width:1000,height:40}}}}]);
for(const f of frames.splice(0))f();
const afterFirstFit=clippedCalls;

// Same width resize without mutations -> skipped (0 clipped calls)!
resizeCb([{{target:parent,borderBoxSize:[{{inlineSize:1000,blockSize:40}}],contentRect:{{width:1000,height:40}}}}]);
for(const f of frames.splice(0))f();
const afterSameWidth=clippedCalls;

// Burst of 5 mutations -> 0 synchronous calls, coalesced into 1 rAF call!
const fitObs=mObservers.at(-1);
for(let i=0;i<5;i++)fitObs.cb([]);
const duringBurst=clippedCalls;
for(const f of frames.splice(0))f();
const afterBurstRaf=clippedCalls;

// 2. Single plannerPutBack.fit batch across multiple observeSize callbacks in one frame
let fitBatchCount=0;
const origFit=dom.plannerPutBack.fit;
dom.plannerPutBack.fit=fn=>{{fitBatchCount++;return origFit(fn);}};
const a=dom.el('div'),b=dom.el('div');body.append(a,b);
let ran=0;
const loading=await import({json.dumps((client_modules / 'loading.js').as_uri())});
loading.observeSize(a,()=>{{ran++;}});
loading.observeSize(b,()=>{{ran++;}});
resizeCb([
  {{target:a,borderBoxSize:[{{inlineSize:100,blockSize:20}}],contentRect:{{width:100,height:20}}}},
  {{target:b,borderBoxSize:[{{inlineSize:200,blockSize:30}}],contentRect:{{width:200,height:30}}}},
]);
for(const f of frames.splice(0))f();
dom.plannerPutBack.fit=origFit;

// 3. keepFocus restores focus by data-focus-key without calling full-document FOCUS_CONTROLS scan!
const holder=dom.el('div');
const targetBtn=dom.el('button',{{'data-focus-key':'save-btn'}},'Save');
holder.append(targetBtn);body.append(holder);
// Add 100 unrelated buttons elsewhere in document
for(let i=0;i<100;i++)body.append(dom.el('button',{{}},'Other '+i));
document.activeElement=targetBtn;
let fullDocScans=0;
const origDocQsa=document.querySelectorAll.bind(document);
document.querySelectorAll=(sel)=>{{
  if(sel===dom.FOCUS_CONTROLS)fullDocScans++;
  return origDocQsa(sel);
}};
let focusedEl=null;
const nextBtn=dom.el('button',{{'data-focus-key':'save-btn'}},'Save');
nextBtn.focus=()=>{{focusedEl=nextBtn;document.activeElement=nextBtn;}};
dom.keepFocus(holder,()=>{{holder.replaceChildren(nextBtn);document.activeElement=document.body;}});

console.log(JSON.stringify({{
  afterFirstFit,afterSameWidth,duringBurst,afterBurstRaf,
  ran,fitBatchCount,fullDocScans,restored:focusedEl===nextBtn,
}}));
"""
    got = _run_node(script)
    assert got['afterFirstFit'] == 1, got
    assert got['afterSameWidth'] == 1, got
    assert got['duringBurst'] == 1, got
    assert got['afterBurstRaf'] == 2, got
    assert got['ran'] == 2 and got['fitBatchCount'] == 1, got
    assert got['fullDocScans'] == 0, got
    assert got['restored'] is True, got


def test_read_window_parallelizes_remaining_parts_and_read_ahead_skips_compact_for_people(client_modules):
    """readWindow dispatches all remaining /parts pages (offset=500,1000,1500) in parallel in one wave, assembles items
    in exact offset order even when responses arrive out of order, fails closed on revision mismatch, and readAhead(true)
    starts ?view=schedule directly for People view instead of wasting ?view=compact."""
    script = (
        f"const {{ApiError}}=await import({json.dumps((client_modules / 'api.js').as_uri())});"
        + r"""
const meta={workspace:{id:'w',revision:7,validation:{valid:true}}};
const addDays=()=>'2027-04-01';
const partPath=(id,part,range,offset=0)=>`/api/workspaces/${id}/parts?part=${part}&${range}&offset=${offset}`;
const pending=new Map();
let active=0,peak=0,calls=[];
function get(path){
  calls.push(path);
  const q=new URL('https://example.test'+path).searchParams;
  const part=q.get('part'),offset=Number(q.get('offset'));
  if(offset===0){
    if(part==='shifts')return Promise.resolve({revision:7,limit:500,total:1200,coverage_total:0,has_more:true,coverage_has_more:false,items:[{id:'s0'}],coverage:[],wishes:[{id:'w0'}]});
    return Promise.resolve({revision:7,limit:500,total:1850,coverage_total:1200,has_more:true,coverage_has_more:true,items:[{id:'f0'}],coverage:[{shift_id:'c0'}]});
  }
  active++;peak=Math.max(peak,active);
  return new Promise((resolve,reject)=>{pending.set(`${part}:${offset}`,{resolve,reject});});
}
"""
        + app_function(client_modules, 'readWindow')
        + r"""
const run=readWindow(meta,['2027-03-01','2027-03-31']);
await new Promise(r=>setTimeout(r,5));
const inflightKeys=[...pending.keys()].sort();
// Resolve completely out of order (1500 -> 500 -> 1000) to prove deterministic offset assembly!
pending.get('validation:1500').resolve({revision:7,limit:500,total:1850,coverage_total:1200,has_more:false,coverage_has_more:false,items:[{id:'f1500'}],coverage:[]});
pending.get('shifts:1000').resolve({revision:7,limit:500,total:1200,coverage_total:0,has_more:false,coverage_has_more:false,items:[{id:'s1000'}],coverage:[]});
pending.get('shifts:500').resolve({revision:7,limit:500,total:1200,coverage_total:0,has_more:true,coverage_has_more:false,items:[{id:'s500'}],coverage:[]});
pending.get('validation:500').resolve({revision:7,limit:500,total:1850,coverage_total:1200,has_more:true,coverage_has_more:true,items:[{id:'f500'}],coverage:[{shift_id:'c500'}]});
pending.get('validation:1000').resolve({revision:7,limit:500,total:1850,coverage_total:1200,has_more:true,coverage_has_more:false,items:[{id:'f1000'}],coverage:[{shift_id:'c1000'}]});
const out=await run;
const firstPeak=peak;

// Also test revision mismatch on a parallel page fails closed -> null.
pending.clear();
const runMismatch=readWindow(meta,['2027-03-01','2027-03-31']);
await new Promise(r=>setTimeout(r,5));
for(const [k,d] of pending){
  d.resolve({revision:k==='validation:1000'?8:7,limit:500,total:1850,coverage_total:1200,has_more:false,coverage_has_more:false,items:[],coverage:[]});
}
const mismatchOut=await runMismatch;

console.log(JSON.stringify({
  peak:firstPeak,inflightKeys,
  shiftIds:out.shifts.map(s=>s.id),
  findingIds:out.workspace.validation.findings.map(f=>f.id),
  covIds:out.workspace.validation.coverage.map(c=>c.shift_id),
  wishes:out.wishes,
  mismatchOut,
}));
"""
    )
    got = _run_node(script)
    assert got['peak'] == 5, f"Expected all 5 remaining pages (2 shifts + 3 validation) in flight together: {got}"
    assert got['inflightKeys'] == ['shifts:1000', 'shifts:500', 'validation:1000', 'validation:1500', 'validation:500']
    assert got['shiftIds'] == ['s0', 's500', 's1000']
    assert got['findingIds'] == ['f0', 'f500', 'f1000', 'f1500']
    assert got['covIds'] == ['c0', 'c500', 'c1000']
    assert got['wishes'] == [{'id': 'w0'}]
    assert got['mismatchOut'] is None

    # Verify readAhead(true) for People view starts ?view=schedule directly and never ?view=compact!
    people_script = r"""
const sent=[],read=path=>{sent.push(path);return Promise.resolve({});},get=read,background=read;
const rotaMeta=(id,reader)=>reader('/api/workspaces/'+id+'?view=compact');
const rotaWhole=(id,reader)=>reader('/api/workspaces/'+id+'?view=schedule');
const routeQuery=new URLSearchParams('edit=w'),view='schedule',wholeSeen=new Set(),scheduleEpoch=2,
  workspaceListOffset=0,planDayFromRoute=true,schedView='people',layerMode='edit',sourcePublication='',
  planDay='2027-03-08',me={organisation:{week_start:6}},CAPABILITY={};
let ahead=null;const schedSubPage=()=>false,permits=()=>true,phoneLite=()=>false,
  routeShift='',phoneQuery={matches:false},partPath=(id,part,range)=>`/api/workspaces/${id}/parts?part=${part}&${range}`,
  periodNow=()=>({days:['2027-03-07','2027-03-20']}),addDays=()=>'2027-03-21';
""" + app_function(client_modules, 'readAhead') + r"""
readAhead(true);
console.log(JSON.stringify({sent,hasWhole:!!ahead.whole,hasMeta:!!ahead.meta}));
"""
    got_people = _run_node(people_script)
    assert got_people['hasWhole'] is True and got_people['hasMeta'] is False, got_people
    assert '/api/workspaces/w?view=schedule' in got_people['sent'], got_people
    assert '/api/workspaces/w?view=compact' not in got_people['sent'], got_people


def test_track_status_footer_keeps_live_toolbar_and_guards_missing_take_records(client_modules):
    """trackStatusFooter reads live shell nodes across view swaps (no stale closure zeroing --planner-toolbar-height
    when a kept footer resizes), and watchFooter/fitLater tolerate MutationObserver shims without takeRecords()."""
    script = FAKE_DOM + DOM_EXTRA + f"""
let frames=[];
globalThis.requestAnimationFrame=fn=>{{frames.push(fn);return frames.length;}};
delete globalThis.cancelAnimationFrame;
let resizeCb=null;
globalThis.ResizeObserver=class{{constructor(cb){{resizeCb=cb;}}observe(){{}}unobserve(){{}}disconnect(){{}}}};
globalThis.MutationObserver=class{{constructor(){{}}observe(){{}}disconnect(){{}}}};
globalThis.getComputedStyle=()=>({{position:'static'}});
document.documentElement=new N('html');
const _props=new Map();
document.documentElement.style={{
  getPropertyValue:k=>_props.get(k)||'',
  setProperty:(k,v)=>_props.set(k,String(v)),
  removeProperty:k=>_props.delete(k),
}};

const dom=await import({json.dumps((client_modules / 'dom.js').as_uri())});

// Build shell with .app-footer and a Schedule .page-planner > .planner-main > .planner-toolbar.
const footer=dom.el('footer',{{class:'app-footer'}},dom.el('div',{{class:'page-status'}}));
footer.getBoundingClientRect=()=>({{left:0,top:0,right:390,bottom:36,width:390,height:36}});
const planner=dom.el('div',{{class:'page-planner'}});
const mainCol=dom.el('div',{{class:'planner-main'}});
const bar1=dom.el('div',{{class:'planner-toolbar'}});
bar1.getBoundingClientRect=()=>({{left:0,top:0,right:1440,bottom:44,width:1440,height:44}});
mainCol.append(bar1);planner.append(mainCol);body.append(planner,footer);

// 1. liftFooterStatus must not throw when MutationObserver has no takeRecords and cancelAnimationFrame is absent.
const content=dom.el('div',{{}},dom.footerStatus(dom.el('span',{{class:'muted'}},'3 items')));
dom.liftFooterStatus(content);
for(const f of frames.splice(0))f();

// 2. Track initial shell, then swap .planner-toolbar (simulating Week -> People / 1440 -> 390 redraw).
dom.trackStatusFooter(footer);
resizeCb([
  {{target:footer,borderBoxSize:[{{inlineSize:1440,blockSize:36}}],contentRect:{{width:1440,height:36}}}},
  {{target:bar1,borderBoxSize:[{{inlineSize:1440,blockSize:44}}],contentRect:{{width:1440,height:44}}}},
]);
for(const f of frames.splice(0))f();
await Promise.resolve();
const height1=document.documentElement.style.getPropertyValue('--planner-toolbar-height');

const bar2=dom.el('div',{{class:'planner-toolbar'}});
bar2.getBoundingClientRect=()=>({{left:0,top:0,right:390,bottom:84,width:390,height:84}});
bar1.replaceWith(bar2);
dom.trackStatusFooter(footer);

// Trigger ResizeObserver ONLY on the kept footer (as happens on viewport narrow to 390px): must read bar2 (84px), not detached bar1 (0px)!
resizeCb([{{target:footer,borderBoxSize:[{{inlineSize:390,blockSize:40}}],contentRect:{{width:390,height:40}}}}]);
for(const f of frames.splice(0))f();
await Promise.resolve();
const height2=document.documentElement.style.getPropertyValue('--planner-toolbar-height');

dom.trackStatusFooter(null);
console.log(JSON.stringify({{height1,height2}}));
"""
    got = _run_node(script)
    assert got['height1'] == '44px', got
    assert got['height2'] == '84px', got
