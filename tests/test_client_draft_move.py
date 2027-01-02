"""Planner draft.move UI: person menu Move to…, open-place drag targets, target filtering,
live preview with findings/refusal, fingerprint-bound atomic submit, single Undo, and reload."""
import json
import subprocess
import uuid
from pathlib import Path

import pytest

from apps.api import models as m
from apps.api.db import transaction
from tests.test_client_form_answers import FORM_DOM
from tests.test_client_read_recovery import run
from tests.test_client_supervisor_options import ACCOUNT, MOVE
from tests.client_clock import RUNNING_CLOCK

SRC = Path(__file__).resolve().parents[1] / 'apps' / 'web' / 'src'
CSS = Path(__file__).resolve().parents[1] / 'apps' / 'web' / 'public' / 'assets' / 'app.css'


FAKE_EXT = r"""
globalThis.Element=N;globalThis.HTMLAnchorElement=class extends N{};
globalThis.cancelAnimationFrame=clearTimeout;
globalThis.ResizeObserver=class{observe(){}unobserve(){}disconnect(){}};
N.prototype.getClientRects=function(){return this.isConnected?[{}]:[];};
const rawSet=N.prototype.setAttribute,rawRem=N.prototype.removeAttribute;
const camel=k=>k.slice(5).replace(/-([a-z])/g,(_,c)=>c.toUpperCase());
N.prototype.setAttribute=function(k,v){rawSet.call(this,k,v);if(k.startsWith('data-'))this.dataset[camel(k)]=String(v);};
N.prototype.removeAttribute=function(k){rawRem.call(this,k);if(k.startsWith('data-'))delete this.dataset[camel(k)];};
const baseMatches=N.prototype.matches;
N.prototype.matches=function(s){return s.split(',').some(part=>{const last=part.trim().replace(/^:scope>/,'').split(/[\s>]+/).at(-1);
  const wants=[...last.matchAll(/\[([\w-]+)(\^?=)"?([^"\]]*)"?\]/g)];
  if(!wants.every(([,k,op,v])=>{const have=this.getAttribute(k);return have!=null&&(op==='='?have===v:have.startsWith(v));}))return false;
  return baseMatches.call(this,last.replace(/\[[\w-]+\^?=[^\]]*\]/g,''));});};
const rawDispatch=EventTarget.prototype.dispatchEvent;
N.prototype.dispatchEvent=function(e){
  if(!e._target){Object.defineProperty(e,'target',{value:this,configurable:true});e._target=this;}
  const r=rawDispatch.call(this,e);
  if(e.bubbles&&this.parentElement&&!e.cancelBubble)this.parentElement.dispatchEvent(e);
  return r;
};
"""


def run_node(client_modules, body):
    script = (
        FORM_DOM
        + FAKE_EXT
        + body
        .replace('PLANNER_TOOLS', json.dumps((client_modules / 'planner_tools.js').as_uri()))
        .replace('PLANNER_WEEK', json.dumps((client_modules / 'planner_week.js').as_uri()))
        .replace('EDIT_DELTA', json.dumps((client_modules / 'edit_delta.js').as_uri()))
    )
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_target_filtering_and_drag_eligibility(client_modules):
    got = run_node(client_modules, r"""
const pt=await import(PLANNER_TOOLS);
const moveCtx={
  me:{organisation:{timezone:'UTC',week_start:6}},
  catalogues:{
    people:[{id:'p1',display_name:'Person A'},{id:'p2',display_name:'Person B'}],
    locations:[{id:'l1',name:'Unit 1'},{id:'l2',name:'Unit 2'}],
    services:[{id:'sv1',name:'Clinic'}],
    assignment_types:[],memberships:[],categories:[],
  },
};
const shift=(id,day,extra={})=>({
  id,workspace_id:'w1',assignment_type_id:'t1',location_id:'l2',service_ids:['sv1'],
  start:`${day}T08:00:00Z`,end:`${day}T12:00:00Z`,locked:false,cancelled:false,closed:false,
  type_snapshot:{name:'Clinic duty',definition:{requirements:[{minimum:1}]}},
  participants:[],...extra,
});
const data={
  workspace:{id:'w1',revision:4,status:'draft',starts_on:'2026-10-04',ends_on:'2026-10-11',validation:{
    findings:[],
    coverage:[
      {shift_id:'s-src',required:1,scheduled:1,available_eligible:1,places_needed:1,places_filled:1,places_open:0,status:'ok'},
      {shift_id:'s-open-2',required:2,scheduled:0,available_eligible:0,places_needed:2,places_filled:0,places_open:2,status:'gap'},
      {shift_id:'s-open-1',required:1,scheduled:0,available_eligible:0,places_needed:1,places_filled:0,places_open:1,status:'gap'},
      {shift_id:'s-locked',required:1,scheduled:0,available_eligible:0,places_needed:1,places_filled:0,places_open:1,status:'gap'},
      {shift_id:'s-closed',required:1,scheduled:0,available_eligible:0,places_needed:1,places_filled:0,places_open:1,status:'gap'},
      {shift_id:'s-dup',required:2,scheduled:1,available_eligible:1,places_needed:2,places_filled:1,places_open:1,status:'gap'},
      {shift_id:'s-full',required:1,scheduled:1,available_eligible:1,places_needed:1,places_filled:1,places_open:0,status:'ok'},
      {shift_id:'s-role-gap',required:1,scheduled:1,available_eligible:1,places_needed:1,places_filled:1,places_open:0,status:'gap'},
    ],
  }},
  shifts:[
    shift('s-src','2026-10-04',{location_id:'l1',participants:[{id:'a1',person_id:'p1'}]}),
    shift('s-open-2','2026-10-06',{location_id:'l2'}),
    shift('s-open-1','2026-10-05',{location_id:'l1'}),
    shift('s-locked','2026-10-05',{locked:true}),
    shift('s-closed','2026-10-05',{cancelled:true}),
    shift('s-ctx','2026-10-05',{context:true}),
    shift('s-dup','2026-10-05',{participants:[{id:'a-dup',person_id:'p1'}]}),
    shift('s-full','2026-10-05',{participants:[{id:'a-other',person_id:'p2'}]}),
    shift('s-role-gap','2026-10-05',{participants:[{id:'a-role',person_id:'p2'}]}),
  ],
};
const res=pt.moveTargetOptions(moveCtx,data,'a1');
const drop={
  open1:pt.canDropMoveTarget(data,'a1','s-open-1'),
  open2:pt.canDropMoveTarget(data,'a1','s-open-2'),
  same:pt.canDropMoveTarget(data,'a1','s-src'),
  locked:pt.canDropMoveTarget(data,'a1','s-locked'),
  closed:pt.canDropMoveTarget(data,'a1','s-closed'),
  context:pt.canDropMoveTarget(data,'a1','s-ctx'),
  duplicate:pt.canDropMoveTarget(data,'a1','s-dup'),
  full:pt.canDropMoveTarget(data,'a1','s-full'),
  roleGap:pt.canDropMoveTarget(data,'a1','s-role-gap'),
};
const lockedSource={...data,shifts:data.shifts.map(s=>s.id==='s-src'?{...s,locked:true}:s)};
const fixed={...data,shifts:data.shifts.map(s=>s.id==='s-src'?{...s,participants:[{...s.participants[0],fixed:true}]}:s)};
const series={...fixed,shifts:fixed.shifts.map(s=>s.id==='s-src'?{...s,series_id:'template',series_modified:false}:s)};
const unchecked={...data,workspace:{...data.workspace,validation:null}};
console.log(JSON.stringify({
  choices:res.choices,
  drop,
  // The client checks the available places. The command decides whether the series can be edited.
  seriesDrop:pt.canDropMoveTarget(series,'a1','s-open-1'),
  seriesTargets:pt.moveTargetOptions(moveCtx,series,'a1').choices.map(c=>c.value),
  seriesDrops:series.shifts.filter(s=>pt.canDropMoveTarget(series,'a1',s.id)).map(s=>s.id).sort(),
  fixedChoices:pt.moveTargetOptions(moveCtx,fixed,'a1').choices,
  fixedDrop:pt.canDropMoveTarget(fixed,'a1','s-open-1'),
  lockedSourceDrop:pt.canDropMoveTarget(lockedSource,'a1','s-open-1'),
  uncheckedIds:pt.moveTargetOptions(moveCtx,unchecked,'a1').choices.map(c=>c.value),
  failures,
}));process.exit(0);""")
    assert got['failures'] == [], got
    assert [c['value'] for c in got['choices']] == ['s-open-1', 's-open-2']
    assert 'Clinic duty' in got['choices'][0]['label'] and '08:00–12:00' in got['choices'][0]['label']
    assert 'Unit 1' in got['choices'][0]['label']
    # Once chosen, the day's heading is out of sight: the choice says its day itself.
    assert got['choices'][0]['label'].startswith(got['choices'][0]['group'] + ' · ')
    assert got['choices'][0]['hint'] == '1 open place'
    assert got['choices'][1]['hint'] == '2 open places'
    assert got['drop'] == {
        'open1': True, 'open2': True, 'same': False, 'locked': False,
        'closed': False, 'context': False, 'duplicate': False, 'full': False, 'roleGap': False,
    }
    assert got['fixedChoices'] == got['choices']
    assert got['fixedDrop'] is True
    assert got['seriesDrop'] is True
    assert got['seriesTargets'] == got['seriesDrops'] == ['s-open-1', 's-open-2']
    assert got['lockedSourceDrop'] is False
    assert got['uncheckedIds'] == ['s-open-1', 's-open-2']


def test_drag_reuses_only_hover_coverage_and_rechecks_the_drop(client_modules):
    from tests.test_client_app_fragments import cut

    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    held = cut(source, r'\n(const heldDraft = .*?; \};)\n')
    handlers = cut(source, r'\n(let dragWorkspace = .*?)\nlet selectionUpdate')
    got = run_node(client_modules, r"""
import assert from 'node:assert/strict';
{
const {canDropMoveTarget,dropWords}=await import(PLANNER_TOOLS);
const {setCheckEnded}=await import(new URL('planner_logic.js',PLANNER_WEEK));
const {withSaving}=await import(new URL('saving_shown.js',PLANNER_WEEK));
const scheduleCache={drafts:new Map()},moves=[],swaps=[],notes=[],counts=[],ctx=()=>({}),dropHoverCard=()=>{};
const swapDialog=(data,from,to)=>swaps.push([data,from,to]);
const moveAssignmentDialog=(_,data,from,to)=>moves.push([from,to]),notify=msg=>notes.push(msg);
let reset,detached,afterDispatch;
const onSessionReset=fn=>reset=fn;
globalThis.window=Object.assign(new EventTarget(),{setTimeout(fn){afterDispatch=fn;return 1;},clearTimeout(){afterDispatch=null;}});
document.addEventListener=body.addEventListener.bind(body);
globalThis.MutationObserver=class{constructor(fn){this.fn=fn;} observe(){detached=this.fn;} disconnect(){detached=null;}};
""" + held + '\n' + handlers + r"""
const make=attrs=>{const n=new N('button');for(const [k,v] of Object.entries(attrs))n.setAttribute(k,v);body.append(n);return n;};
const chip=make({class:'draggable','data-assignment':'a'}),move=make({'data-move-target':'','data-shift':'1'});
const week=make({class:'wk-cell','data-session':'2'}),month=make({class:'wl-day','data-drop-sessions':'3'});
const dt={types:[],setData(k,v){this.types=[k];this.value=v;},getData(){return this.value;}};
const fire=(n,type)=>n.dispatchEvent(Object.assign(new Event(type,{bubbles:true,cancelable:true}),{dataTransfer:dt}));
const start=()=>fire(chip,'dragstart'),over=n=>{fire(n,'dragover');return n.classList.contains('drop-target');};
let scans=0;
for(const size of [84,8960]){
  const shifts=Array.from({length:size},(_,i)=>({id:String(i),participants:[]}));
  shifts.at(-1).participants=[{id:'a',person_id:'p'}];
  const coverage=shifts.map(s=>({shift_id:s.id,required:1,status:'gap',places_open:1}));
  coverage[Symbol.iterator]=function(){scans++;return Array.prototype.values.call(this);};
  dragWorkspace={workspace:{id:'w',status:'draft',revision:1,validation:{coverage,findings:[]}},shifts};
  scans=0;start();
  for(let i=0;i<24;i++){
    const n=[move,week,move,month][i%4];
    assert.ok(over(n));fire(n,'dragleave');
  }
  const hovers=scans;
  fire(move,'drop');fire(chip,'dragend');
  counts.push([hovers,scans]);
  assert.deepEqual(moves.pop(),['a','1']);
  start();assert.ok(over(week));assert.equal(scans,hovers+2);shifts[2].locked=true;
  fire(week,'drop');fire(chip,'dragend');
  assert.deepEqual(moves,[]);assert.match(notes.pop(),/locked/);
  if(size===8960){
    // A full day: more hovers still read every candidate's lock but never rescan unrelated sessions.
    let reads=0;
    shifts[0]={get id(){reads++;return '0';},get participants(){reads++;return [];}};
    const day=shifts.slice(-65,-1);
    month.dataset.dropSessions=day.map(s=>s.id).join(' ');day.forEach(s=>s.locked=true);
    start();assert.ok(!over(month));const initial=reads;
    for(let i=0;i<23;i++)assert.ok(!over(month));
    assert.equal(reads,initial);
    shifts[size-2]={...day.at(-1),locked:false};assert.ok(over(month));
    fire(chip,'dragend');continue;
  }

  // Same cell, same revision. Read its current sessions and both ends of the move each time.
  month.dataset.dropSessions='2';start();assert.ok(!over(month));
  month.dataset.dropSessions='2 3 4';assert.ok(over(month));
  shifts.at(-1).locked=true;assert.ok(!over(month));shifts.at(-1).locked=false;
  shifts[1].participants.push({person_id:'p'});assert.ok(!over(move));shifts[1].participants=[];
  shifts[3].locked=true;fire(month,'drop');assert.deepEqual(moves.pop(),['a','4']);month.dataset.dropSessions='3';
  // A real edit replaces one coverage row without changing the length of either list.
  const {applyEditDelta}=await import(EDIT_DELTA);
  const held=applyEditDelta(dragWorkspace,{workspace:{id:'w',revision:2},delta:{base_revision:1,revision:2,
    current_fingerprint:'new',coverage:{shift_ids:['1'],items:[{shift_id:'1',required:1,places_open:0}]}}});
  assert.equal(held.workspace.validation.coverage.length,coverage.length);
  start();assert.ok(over(move));scheduleCache.drafts.set('w',held);assert.ok(!over(move));
  const v=held.workspace.validation;
  v.coverage=coverage;assert.ok(over(move));
  v.coverage=[];assert.ok(!over(move));
  v.findings=[{code:'SCOPED_COVERAGE_GAP',severity:'error',detail:{affected_shift_ids:['1'],required:1}}];
  assert.ok(over(move));
  v.stale_shift_ids=['1'];assert.ok(!over(move));
  setCheckEnded(()=>true);assert.ok(over(move));setCheckEnded(()=>false);
  v.findings=[];v.stale_shift_ids=[];
  v.coverage=[{shift_id:'1',required:1,available_eligible:1}];assert.ok(over(move));
  held.participantsFiltered=true;assert.ok(!over(move));held.participantsFiltered=false;assert.ok(over(move));
  held.shifts=shifts.map(s=>s.id==='1'?{...s,participants:[{person_id:'q'}]}:s);assert.ok(!over(move));
  scheduleCache.drafts.clear();assert.ok(over(move));
  coverage[1].places_open=0;fire(move,'drop');assert.deepEqual(moves,[]);coverage[1].places_open=1;
  // A redraw detaches the source even when no dragend reaches the document.
  start();assert.ok(over(move));chip.remove();detached();assert.ok(!body.classList.contains('is-dragging'));assert.ok(!over(move));
  body.append(chip);start();assert.ok(over(move));fire(chip,'dragend');assert.ok(!over(move));
  // Native dispatch can run a microtask checkpoint before the event reaches a later window listener.
  const cancelled=Object.assign(new Event('dragstart',{bubbles:true,cancelable:true}),{dataTransfer:dt});
  chip.dispatchEvent(cancelled);await Promise.resolve();cancelled.preventDefault();afterDispatch?.();
  assert.ok(!body.classList.contains('is-dragging'));assert.equal(detached,null);
  const other=make({class:'draggable','data-assignment':'b'});
  shifts[5].participants=[{id:'b',person_id:'q'}];
  start();assert.ok(over(other));fire(other,'drop');assert.deepEqual(swaps,[[dragWorkspace,'a','b']]);
  start();chip.dataset.assignment='replacement';detached();fire(other,'drop');assert.equal(swaps.length,1);
  chip.dataset.assignment='a';start();assert.ok(over(move));resetDragWorkspace();fire(move,'drop');
  assert.deepEqual(moves,[]);assert.equal(detached,null);assert.equal(afterDispatch,null);
  dragWorkspace=held;held.shifts=shifts;held.workspace.validation={coverage,findings:[]};
  start();assert.ok(over(move));window.dispatchEvent(new Event('pagehide'));assert.ok(!over(move));
  start();assert.ok(over(move));reset();fire(move,'drop');
  assert.deepEqual(moves,[]);assert.ok(!body.classList.contains('is-dragging'));
}
await new Promise(setImmediate);assert.deepEqual(failures,[]);console.log(JSON.stringify(counts));process.exit(0);
}
""")
    assert got == [[1, 2], [1, 2]]


def test_person_menu_and_open_place_drop_target_gating(client_modules):
    got = run_node(client_modules, r"""
globalThis.window=Object.assign(new EventTarget(),{setTimeout,clearTimeout,innerHeight:900,innerWidth:1440,scrollY:0});
const pw=await import(PLANNER_WEEK);
const gridCtx={
  me:{organisation:{timezone:'UTC',week_start:6},person_id:null},
  catalogues:{
    people:[{id:'p1',display_name:'Person A'},{id:'p2',display_name:'Person B'}],
    locations:[{id:'l1',name:'Unit 1'}],
    services:[{id:'sv1',name:'Clinic'}],
    assignment_types:[],memberships:[],categories:[],
  },
};
const mkShift=(id,day,extra={})=>({
  id,workspace_id:'w1',assignment_type_id:'t1',location_id:'l1',service_ids:['sv1'],
  start:`${day}T08:00:00Z`,end:`${day}T12:00:00Z`,locked:false,cancelled:false,closed:false,
  attributes:{},type_snapshot:{name:'Clinic duty',definition:{fields:[],requirements:[{minimum:1}]}},
  participants:[],...extra,
});
const data={
  workspace:{id:'w1',revision:2,status:'draft',starts_on:'2026-10-04',ends_on:'2026-10-11',validation:{
    findings:[],
    coverage:[
      {shift_id:'s-edit',required:1,scheduled:1,available_eligible:1,places_needed:1,places_filled:1,places_open:0,status:'ok'},
      {shift_id:'s-open',required:1,scheduled:0,available_eligible:0,places_needed:1,places_filled:0,places_open:1,status:'gap'},
      {shift_id:'s-locked',required:1,scheduled:1,available_eligible:1,places_needed:1,places_filled:1,places_open:0,status:'ok'},
      {shift_id:'s-locked-open',required:1,scheduled:0,available_eligible:0,places_needed:1,places_filled:0,places_open:1,status:'gap'},
    ],
  }},
  shifts:[
    mkShift('s-edit','2026-10-04',{participants:[{id:'a1',person_id:'p1'}]}),
    mkShift('s-open','2026-10-05'),
    mkShift('s-locked','2026-10-06',{locked:true,participants:[{id:'a2',person_id:'p2'}]}),
    mkShift('s-locked-open','2026-10-07',{locked:true}),
  ],
  wishes:[],
};
const period={days:['2026-10-04','2026-10-05','2026-10-06','2026-10-07'],page:0,has_previous:false,has_next:false,unit:'week'};
const moved=[];
const buildGrid=(opts)=>{
  body.replaceChildren();
  const hooks={
    name:p=>p?.display_name||'',code:()=>'PA',details:()=>{},dnd:n=>n,proposal:null,
    editable:true,fresh:true,selected:new Set(),onSelect:()=>{},refresh:async()=>{},tallies:true,
    live:()=>data,exchange:()=>{},move:a=>moved.push(a),...opts,
  };
  const root=pw.weekGrid(gridCtx,data,data.shifts,period,()=>{},hooks);
  body.append(root);
  return root;
};
const openChipMenu=(root,aid)=>{
  const chip=root.querySelector(`button.pchip[data-assignment="${aid}"]`);
  const more=chip?.querySelector('.pchip-more');
  if(!more)return [];
  more.dispatchEvent(new Event('click',{bubbles:true}));
  const items=[...body.querySelectorAll('[role=menu] [role=menuitem]')];
  return items.map(i=>i.textContent.trim());
};

const editableRoot=buildGrid({});
const editableMenu=openChipMenu(editableRoot,'a1');
const moveBtn=[...body.querySelectorAll('[role=menu] [role=menuitem]')].find(i=>i.textContent.includes('Move to'));
moveBtn?.click();
const openTargetAttr=editableRoot.querySelector('button.pchip.gap[data-shift="s-open"]')?.getAttribute('data-move-target');
const lockedTargetAttr=editableRoot.querySelector('button.pchip.gap[data-shift="s-locked-open"]')?.getAttribute('data-move-target');
const lockedMenu=openChipMenu(editableRoot,'a2');

const readonlyRoot=buildGrid({editable:false,open:()=>{},exchange:undefined,move:undefined});
const readonlyTargetAttr=readonlyRoot.querySelector('button.pchip.gap[data-shift="s-open"]')?.getAttribute('data-move-target');
const readonlyHasMore=!!readonlyRoot.querySelector('button.pchip[data-assignment="a1"] .pchip-more');

const heldFixedData={...data,shifts:data.shifts.map(s=>s.id==='s-edit'?{...s,participants:[{id:'a1',person_id:'p1',fixed:true}]}:s)};
body.replaceChildren();
const heldRoot=pw.weekGrid(gridCtx,heldFixedData,heldFixedData.shifts,period,()=>{},{
  name:p=>p?.display_name||'',code:()=>'PA',details:()=>{},dnd:n=>n,proposal:null,
  editable:true,fixedHeld:true,fresh:true,selected:new Set(),onSelect:()=>{},refresh:async()=>{},tallies:true,
  live:()=>heldFixedData,exchange:()=>{},move:a=>moved.push(a),
});
body.append(heldRoot);
const heldFixedMenu=openChipMenu(heldRoot,'a1');

console.log(JSON.stringify({
  editableMenu,moved,openTargetAttr,lockedTargetAttr,lockedMenu,
  readonlyTargetAttr,readonlyHasMore,heldFixedMenu,failures,
}));process.exit(0);""")
    assert got['failures'] == [], got
    assert got['editableMenu'][:4] == ['Replace…', 'Exchange with…', 'Remove from this session', 'Move to…']
    assert got['moved'] == ['a1']
    assert got['openTargetAttr'] == '1'
    assert got['lockedTargetAttr'] is None
    assert 'Move to…' not in got['lockedMenu']
    assert got['readonlyTargetAttr'] is None
    assert got['readonlyHasMore'] is False
    assert 'Move to…' not in got['heldFixedMenu']


def test_move_dialog_preview_findings_refusal_submit_and_single_undo(client_modules):
    script = FORM_DOM + FAKE_EXT + RUNNING_CLOCK + f"""
globalThis.window=globalThis;const ev=new EventTarget();
window.addEventListener=ev.addEventListener.bind(ev);window.removeEventListener=ev.removeEventListener.bind(ev);window.dispatchEvent=ev.dispatchEvent.bind(ev);
const calls=[];
let mode='clean';
globalThis.fetch=async(path,options)=>{{
  const body=JSON.parse(options.body);
  calls.push({{path,body}});
  if(path==='/api/planner/preview'){{
    if(mode==='refuse'){{
      return new Response(JSON.stringify({{error:{{code:'MOVE_INVALID',message:'The move introduces a mandatory problem; no assignment was moved',details:{{findings:[
        {{severity:'error',code:'TIME_OVERLAP',shift_id:'s-t1',person_id:'p1',start:'2026-10-05T08:00:00Z',message:'Overlaps another duty; cancel one occurrence'}}
      ]}}}}}}),{{status:422,headers:{{'Content-Type':'application/json'}}}});
    }}
    return json({{
      preview:true,committed:false,source_revision:4,source_fingerprint:'fp-move-123',
      impact:{{counts:{{added:0,removed:0,changed:2}},changes:[
        {{kind:'changed',before_id:'s-src',after_id:'s-src',fields:['participants'],
          before:{{id:'s-src',start:'2026-10-04T08:00:00Z',end:'2026-10-04T12:00:00Z',location_id:'l1',participants:[{{id:'a1',person_id:'p1'}}]}},
          after:{{id:'s-src',start:'2026-10-04T08:00:00Z',end:'2026-10-04T12:00:00Z',location_id:'l1',participants:[]}}}},
        {{kind:'changed',before_id:'s-t1',after_id:'s-t1',fields:['participants'],
          before:{{id:'s-t1',start:'2026-10-05T08:00:00Z',end:'2026-10-05T12:00:00Z',location_id:'l2',participants:[]}},
          after:{{id:'s-t1',start:'2026-10-05T08:00:00Z',end:'2026-10-05T12:00:00Z',location_id:'l2',participants:[{{id:'a1',person_id:'p1'}}]}}}},
      ]}},
      validation:{{valid:true,error_count:0,warning_count:1,findings:[
        {{severity:'warning',code:'FAIRNESS',shift_id:'s-t1',person_id:'p1',start:'2026-10-05T08:00:00Z',message:'Slightly above weekly average'}}
      ]}},
    }});
  }}
  if(body.kind==='draft.move'){{
    return json({{workspace:{{id:'w1',revision:5,content_revision:2,undo_change_id:'chg-move-1'}},shifts:[]}});
  }}
  if(body.kind==='workspace.undo'){{
    return json({{workspace:{{id:'w1',revision:6,content_revision:1}},shifts:[]}});
  }}
  return json({{}});
}};
const pt=await import({json.dumps((client_modules / 'planner_tools.js').as_uri())});
let refreshed=0;
const dlgCtx={{
  me:{{organisation:{{timezone:'UTC',week_start:6}},department:{{name:'Dept'}}}},
  catalogues:{{assignment_types:[{{id:'t1',definition:{{}}}}],people:[{{id:'p1',display_name:'Person A'}}],locations:[{{id:'l1',name:'Unit 1'}},{{id:'l2',name:'Unit 2'}}],services:[{{id:'sv1',name:'Clinic'}}]}},
  refresh:async()=>{{refreshed++;}},navigate(){{}},setWorkspace(){{}},permits:()=>true,
}};
const data={{
  workspace:{{id:'w1',revision:4,status:'draft',starts_on:'2026-10-04',ends_on:'2026-10-11',validation:{{
    findings:[],coverage:[
      {{shift_id:'s-src',required:1,scheduled:1,available_eligible:1,places_needed:1,places_filled:1,places_open:0,status:'ok'}},
      {{shift_id:'s-t1',required:1,scheduled:0,available_eligible:0,places_needed:1,places_filled:0,places_open:1,status:'gap'}},
    ],
  }}}},
  shifts:[
    {{id:'s-src',workspace_id:'w1',assignment_type_id:'t1',location_id:'l1',service_ids:['sv1'],start:'2026-10-04T08:00:00Z',end:'2026-10-04T12:00:00Z',type_snapshot:{{name:'Clinic duty',definition:{{}}}},participants:[{{id:'a1',person_id:'p1'}}]}},
    {{id:'s-t1',workspace_id:'w1',assignment_type_id:'t1',location_id:'l2',service_ids:['sv1'],start:'2026-10-05T08:00:00Z',end:'2026-10-05T12:00:00Z',type_snapshot:{{name:'Clinic duty',definition:{{}}}},participants:[]}},
  ],
}};

// 1. Refused preview renders mandatory finding without "; cancel one occurrence" and blocks unchanged submit.
mode='refuse';
pt.moveAssignmentDialog(dlgCtx,data,'a1','s-t1');
await until('refused preview',()=>body.querySelector('dialog')?.textContent.includes('Not moved.'));
const dlg1=body.querySelector('dialog');
const refusedText=dlg1.textContent;
const callsBeforeResubmit=calls.length;
dlg1.querySelector('form').dispatchEvent(new Event('submit',{{bubbles:true,cancelable:true}}));
await new Promise(r=>setTimeout(r,1000));  // a second passes on the virtual clock: nothing is sent
const callsAfterResubmit=calls.length;
dlg1.remove();

// 2. Clean preview, fingerprint-bound atomic submit, and single-click Undo toast.
mode='clean';
calls.length=0;
pt.moveAssignmentDialog(dlgCtx,data,'a1','s-t1');
await until('clean preview',()=>body.querySelector('dialog')?.textContent.includes('Not saved yet'));
const dlg2=body.querySelector('dialog');
const previewText=dlg2.textContent;
dlg2.querySelector('form').dispatchEvent(new Event('submit',{{bubbles:true,cancelable:true}}));
await until('move submitted',()=>refreshed===1);
const toast=body.querySelector('.toast');
const undoBtn=toast?.querySelector('.toast-action');
const undoLabel=undoBtn?.textContent;
undoBtn.click();
await until('undo sent',()=>calls.some(c=>c.body.kind==='workspace.undo'));
console.log(JSON.stringify({{
  refusedHasError:refusedText.includes('Not moved.')&&refusedText.includes('Already working another duty'),
  refusedHasMustFix:refusedText.includes('Must fix'),
  refusedStripsCancel:!refusedText.includes('cancel one occurrence'),
  blockedUnchangedSubmit:callsAfterResubmit===callsBeforeResubmit,
  moveLine:dlg2.querySelectorAll('.fx-move').map(n=>n.textContent),
  fromParts:dlg2.querySelectorAll('strong').find(n=>n.textContent.startsWith('Person A · ')).querySelectorAll('bdi').map(n=>n.textContent),
  ordinaryName:previewText.includes('Person A')&&!/[\u2068\u2069]/.test(previewText),
  previewHasAdvisory:previewText.includes('Could improve')&&previewText.includes('Slightly above weekly average'),
  calls,undoLabel,refreshed,failures,
}}));process.exit(0);
"""
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    assert got['fromParts'] == ['Person A', 'Clinic duty', 'Unit 1']  # each name apart, so none turns the time beside it round
    assert got['failures'] == [], got
    assert got['refusedHasError'] and got['refusedHasMustFix'] and got['refusedStripsCancel']
    assert got['blockedUnchangedSubmit'] is True
    assert got['ordinaryName'] is True
    # Who, from and to stand in one line, not in a row for each of the two sessions.
    assert len(got['moveLine']) == 1
    assert all(word in got['moveLine'][0] for word in ('Person A', 'Sun 4 Oct', 'Unit 1', 'Mon 5 Oct', 'Unit 2'))
    assert got['previewHasAdvisory'] is True
    assert got['undoLabel'] == 'Undo'
    assert got['refreshed'] == 1
    assert [c['path'] for c in got['calls']] == ['/api/planner/preview', '/api/commands', '/api/commands']
    move_cmd = got['calls'][1]['body']
    assert got['calls'][0]['body']['payload'] == move_cmd['payload']
    assert move_cmd['kind'] == 'draft.move'
    assert move_cmd['expected_revision'] == 4
    assert move_cmd['expected_fingerprint'] == 'fp-move-123'
    assert move_cmd['payload'] == {
        'workspace_id': 'w1', 'assignment_id': 'a1', 'target_shift_id': 's-t1', 'reason': 'Routine update',
    }
    undo_cmd = got['calls'][2]['body']
    assert undo_cmd['kind'] == 'workspace.undo'
    assert undo_cmd['target_id'] == 'w1'
    assert undo_cmd['expected_revision'] == 5
    assert undo_cmd['payload'] == {'reason': 'Undo', 'undo_of': 'chg-move-1'}


REVISION_SETUP = MOVE + ACCOUNT + r"""
const {shiftForm}=await mod('forms.js');
const serve=globalThis.fetch,undoSent=hold(),undoReply=hold(),clock=hold();
const moving=kind==='draft.move',adding=kind==='shift.create';
const stale=()=>new Response(JSON.stringify({error:{code:'STALE_REVISION',message:'Reload',
  details:{recoverable:true}}}),{status:409,headers:{'content-type':'application/json'}});
if(!moving&&mode!=='answer')ctx.catalogues.assignment_types[0].definition={};
const snapshot=JSON.stringify(shifts);
// The rota as the server has it once it moved on (`version`): the session of the form as it was, or changed by somebody.
// A new session has none of its own: there the rota has left the draft stage.
let version=5;
const changedWords=adding?/no longer a draft/:!moving?/This session changed\. Nothing of yours is saved yet\..*Location.*Continue/:/changed: the location\. Nothing of yours is saved yet\. Reopen/;
const rotaNow=path=>{
  const now=structuredClone(shifts);if(changed)now[0].location_id='elsewhere';
  const head={...workspace,revision:version,status:changed&&adding?'submitted':'draft'};
  return json(path.includes('/parts?')?{revision:version,items:now,has_more:false,limit:100}:path.includes('view=compact')?{workspace:head}:{workspace:head,shifts:now});
};
globalThis.fetch=async(path,opts)=>{
  if(path.startsWith('/api/workspaces/w1')&&!path.endsWith('/lead-context'))return rotaNow(path);
  if(mode==='clock'&&path.startsWith('/api/time/resolve?'))await clock.promise;
  if(path.endsWith('supervisor-options')){
    const q=JSON.parse(opts.body);options.push(q);
    return json(answer(q,{is_trainee:false,eligible_ids:[],decisions:[]}));
  }
  if(path.endsWith('preview')&&mode==='preview-stale'&&!previews.length){previews.push(JSON.parse(opts.body));return stale();}
  if(path!=='/api/commands')return serve(path,opts);
  const q=JSON.parse(opts.body);
  if(q.kind==='workspace.undo'){undoSent.send(q);return undoReply.promise;}
  writes.push(q);issued.send();
  if(mode==='stale'&&writes.length===1)return stale();
  return json({workspace:{...workspace,revision:q.expected_revision+1},shifts:[],removed_shift_ids:[]});
};
"""

OPEN_REVISION = r"""
if(moving)moveAssignmentDialog(ctx,{workspace,shifts},'seat-p1','new');
else shiftForm(ctx,{workspace,shifts},adding?undefined:shifts[0],{shift:shifts[0]});
await settle();
const form=document.querySelectorAll('form').at(-1);
const field=moving?form.querySelector('textarea'):named(form,'Session start');
if(moving){
  assert.equal(options.length,1);assert.ok(named(form,'Named supervisor').parentElement.hidden);
  change(field,'Keep this reason');
}else{
  picker.setDateValue(field,'2026-10-06T08:00');field.dispatchEvent(new Event('change',{bubbles:true}));
}
await settle();
const typed=()=>moving?field.value:picker.dateValue(field);
const before=typed();assert.ok(before);
const undo=async()=>{
  const done=api.undoLatestDraft(workspace.id,{id:'previous',revision:4,own:true});
  const request=await undoSent.promise;assert.equal(request.expected_revision,4);
  assert.equal(request.payload.undo_of,'previous');
  return {finish:async()=>{
    undoReply.send(json({workspace:{...workspace,revision:5},shifts:[],removed_shift_ids:[]}));
    await done;await settle();
    // A queued save may have gone through by now, unless the form had to stop.
    if(changed)assert.equal(api.knownRevision('w1'),5);else assert.ok(api.knownRevision('w1')>=5);
  }};
};
"""


REVISION = REVISION_SETUP + OPEN_REVISION


@pytest.mark.parametrize('kind', ['shift.update', 'draft.move', 'shift.create'])
@pytest.mark.parametrize('mode', ['queued', 'stale', 'unchanged', 'preview-stale'])
@pytest.mark.parametrize('changed', [False, True])
def test_open_form_pins_queued_edits_and_stops_only_when_its_session_changed(client_modules, kind, mode, changed):
    run(client_modules, f"const kind='{kind}',mode='{mode}',changed={json.dumps(changed)};" + REVISION + r"""
if(mode==='queued'){
  const pending=await undo(),reported=hold();
  // The queued command checks its body asynchronously after Undo. Wait for the form or a stray write.
  N.prototype.scrollIntoView=function(){if(form.contains(this)&&changedWords.test(this.textContent))reported.send();};
  submit(form);await settle();assert.deepEqual(writes,[]);
  await pending.finish();await Promise.race([reported.promise,issued.promise,until(()=>changedWords.test(form.textContent))]);
}else if(mode==='preview-stale'){calculate(form);await settle();}
else{submit(form);await issued.promise;await settle();}
if(mode==='unchanged'){
  await until(()=>!form.isConnected);
  assert.deepEqual(writes.map(w=>[w.kind,w.expected_revision]),[[kind,4]]);
  assert.equal(writes[0].expected_fingerprint,undefined);
  if(moving)assert.equal(writes[0].payload.supervisor_person_id,undefined);
}else if(!changed){
  await settle();
  if(mode==='preview-stale'){
    assert.deepEqual(previews.map(q=>q.expected_revision),[4,5]);assert.match(form.textContent,/Not saved yet/);
    assert.equal(typed(),before);assert.deepEqual(writes,[]);submit(form);
  }
  await until(()=>!form.isConnected);
  assert.equal(form.isConnected,false);
  assert.deepEqual(writes.map(w=>w.expected_revision),mode==='stale'?[4,5]:[5]);
  assert.deepEqual(previews.at(-1),{kind,expected_revision:5,payload:writes.at(-1).payload},'checked at the version it is saved at');
  assert.equal(JSON.stringify(shifts),snapshot);
}else{
  const check=()=>{
    assert.equal(form.isConnected,true);assert.equal(typed(),before);
    assert.match(form.textContent,changedWords);
    assert.doesNotMatch(form.textContent,/Retry|Not saved yet/);
    assert.deepEqual(writes.map(w=>[w.kind,w.expected_revision]),mode==='stale'?[[kind,4]]:[]);
    assert.equal(previews.length,mode==='preview-stale'?1:0);
    assert.equal(JSON.stringify(shifts),snapshot);
  };
  await until(()=>changedWords.test(form.textContent));
  check();submit(form);await settle();calculate(form);await settle();await tick(50);await tick(900);check();
}
""")


@pytest.mark.parametrize('kind', ['shift.update', 'draft.move'])
@pytest.mark.parametrize('changed', [False, True])
def test_an_open_form_never_takes_the_revision_of_another_planners_change(client_modules, kind, changed):
    """The page reads the rota as another planner left it while the form still shows the sessions from before. Sent with
    that revision, the server would take the form for an answer to the change and replace it. Only when the change was to
    another session is it taken."""
    run(client_modules, f"const kind='{kind}',mode='read',changed={json.dumps(changed)};" + REVISION + r"""
await api.get('/api/workspaces/w1',{fresh:true});assert.equal(api.knownRevision('w1'),5);
submit(form);await until(()=>changed?changedWords.test(form.textContent):!form.isConnected);await settle();
if(changed){
  assert.deepEqual(writes,[]);
  assert.equal(form.isConnected,true);assert.equal(typed(),before);
  assert.match(form.textContent,changedWords);
}else assert.deepEqual(writes.map(w=>w.expected_revision),[5]);
""")


@pytest.mark.parametrize('kind', ['shift.update', 'draft.move'])
@pytest.mark.parametrize('late,changed', [(False, False), (False, True), (True, False)])
def test_fingerprint_refusal_checks_again_or_stops_only_the_current_proposal(client_modules, kind, late, changed):
    run(client_modules, f"const kind='{kind}',late={json.dumps(late)},changed={json.dumps(changed)};" + MOVE + ACCOUNT + r"""
const {shiftForm}=await mod('forms.js');
const moving=kind==='draft.move',serve=globalThis.fetch,reply=hold(),saved=hold();
ctx.me.roles.push('credentialer');
if(!moving)shifts[0].participants=[seat('p1','trainee'),seat('s1'),seat('s2')];
const snapshot=JSON.stringify(shifts);
const stamp=revision=>(moving?'':'assign:')+String(revision).repeat(64);
let opened,receiptReads=0;
const footer=[];
window.addEventListener('rota-save-failed',e=>footer.push(e.detail.message));
globalThis.fetch=async(path,opts)=>{
  if(path.startsWith('/api/workspaces/w1')&&!path.endsWith('/lead-context')){
    const now=structuredClone(shifts);if(changed)now[0].location_id='elsewhere';
    return json(path.includes('/parts?')?{revision:6,items:now,has_more:false,limit:100}:{workspace:{...workspace,revision:6}});
  }
  if(path.startsWith('/api/commands/')){receiptReads++;return fail(404);}
  if(path.endsWith('/lead-context'))return json({workspace_revision:opened,input_revision:1,context_hash:'current',segments:[],people:[]});
  if(path.endsWith('supervisor-options')){
    const q=JSON.parse(opts.body);options.push(q);
    return json(answer(q,q.expected_revision===4?{}:{eligible_ids:['s2'],decisions:[decision('s2',true)]}));
  }
  if(path.endsWith('preview')){
    const q=JSON.parse(opts.body);previews.push(q);
    return json({...preview,source_fingerprint:stamp(q.expected_revision)});
  }
  if(path==='/api/commands'){
    const q=JSON.parse(opts.body);writes.push(q);
    if(q.expected_revision===4){issued.send();return reply.promise;}
    saved.send();return json({workspace:{...workspace,revision:7},shifts:[],removed_shift_ids:[]});
  }
  return serve(path,opts);
};
const open=async revision=>{
  opened=revision;
  const data={workspace:{...workspace,revision},shifts};
  if(moving)moveAssignmentDialog(ctx,data,'seat-p1','new');
  else shiftForm(ctx,data,shifts[0]);
  await settle();
  const form=document.querySelectorAll('form').at(-1),link=named(form,'Named supervisor');
  assert.equal(options.at(-1).expected_revision,revision);
  assert.equal(link.value,'');
  return {form,link};
};
const previewWith=async({form,link},id,revision)=>{
  change(link,id);await settle();calculate(form);await settle();
  assert.match(form.textContent,/Not saved yet/);
  const q=previews.at(-1);
  assert.equal(q.kind,kind);assert.equal(q.expected_revision,revision);
  assert.equal((moving?q.payload:q.payload.participants[0]).supervisor_person_id,id);
  return {...q,expected_fingerprint:stamp(revision)};
};
const first=await open(4),{form,link}=first;
const field=moving?form.querySelector('textarea'):named(form,'Participation role');
change(field,moving?'Keep this reason':'staff');await settle();
const proposed=await previewWith(first,'s1',4);
assert.match(link.parentElement.textContent,/Grant skill to Synthetic s2/);
submit(form);await issued.promise;
assert.deepEqual(writes,[proposed]);
if(late){change(field,moving?'New reason':'trainee');await settle();}
const reads=options.length,answerShown=link.parentElement.querySelector('details');
// No local revision event. Only the fingerprint-bound command learns that inputs changed.
const message=moving?'Inputs changed since the impact preview. Refresh the preview before applying this change.'
  :'The rota or scheduling inputs changed. Check who can work the session again.';
reply.send(new Response(JSON.stringify({error:{code:'STALE_PREVIEW',message,details:null}}),
  {status:409,headers:{'content-type':'application/json'}}));await settle();
assert.equal(form.isConnected,true);assert.equal(link.value,'s1');
// The answer to who may lead names the version it was given at; it is the one the form opened with.
assert.equal(api.knownRevision(workspace.id),!late?6:moving?undefined:4);
assert.deepEqual(footer,['Scheduling inputs changed.']);
assert.equal(receiptReads,0);
assert.equal(JSON.stringify(shifts),snapshot);
if(late){
  assert.ok(answerShown.isConnected);assert.equal(link.disabled,false);
  assert.doesNotMatch(form.textContent,/Reopen|Refresh the preview|Check who can work/i);
  await previewWith(first,'s1',4);assert.deepEqual(writes,[proposed]);
}else if(!changed){
  // The sessions are as they were, but the chosen supervisor is no longer eligible: said, and nothing is saved past it.
  await until(()=>/Choose an eligible named supervisor/.test(form.textContent));
  assert.deepEqual(writes,[proposed]);assert.equal(options.at(-1).expected_revision,6);assert.ok(options.length>reads);
  assert.match(form.textContent,/Choose an eligible named supervisor/);assert.doesNotMatch(form.textContent,/reopen/i);
  assert.equal(field.value,moving?'Keep this reason':'staff');
  const current=await previewWith(first,'s2',6);
  submit(form);await saved.promise;await settle();
  assert.equal(form.isConnected,false);assert.deepEqual(writes,[proposed,current]);
}else{
  const blocked=()=>{
    assert.match(form.textContent,moving?/changed: the location.*reopen Move/i:/This session changed\..*Location.*Continue/i);
    assert.doesNotMatch(form.textContent,/Not saved yet|Retry|Grant skill|Skill ends early|Refresh the preview|Check who can work/);
    assert.equal(link.disabled,true);assert.equal(link.value,'s1');
    assert.doesNotMatch(link.parentElement.textContent,/Synthetic s[12]/);
    assert.equal(field.value,moving?'Keep this reason':'staff');
    assert.equal(options.length,reads);assert.equal(previews.length,1);assert.deepEqual(writes,[proposed]);
    assert.equal(receiptReads,0);assert.doesNotMatch(form.textContent,/Check save/);
  };
  blocked();submit(form);await settle();calculate(form);await settle();await tick(50);await tick(900);blocked();
  if(moving)form.closest('dialog').remove();
  else (await mod('side_panel.js')).closeDock();
  assert.equal(form.isConnected,false);
  const fresh=await open(6);
  assert.deepEqual(fresh.link.options.map(o=>o.value),['','s2']);
  const current=await previewWith(fresh,'s2',6);
  submit(fresh.form);await saved.promise;await settle();
  assert.equal(fresh.form.isConnected,false);assert.deepEqual(writes,[proposed,current]);
}
""")


UNCERTAIN_SETUP = MOVE + ACCOUNT + r"""
const {shiftForm}=await mod('forms.js');
const moving=kind==='draft.move',serve=globalThis.fetch,receipts=[],confirmed=[],second=hold(),undone=hold();
const result={workspace:{...workspace,revision:5,undo_change_id:'original-change'},shifts:[],removed_shift_ids:[],message:'Private result'};
const committed=()=>json({status:'committed',result});
const missing=()=>new Response(JSON.stringify({error:{code:'RECEIPT_NOT_FOUND',message:'No receipt'}}),
  {status:404,headers:{'content-type':'application/json'}});
let answerRead=hold(),refreshed=0;
ctx.refresh=async()=>{refreshed++;};
window.addEventListener('rota-saved',e=>confirmed.push(e.detail));
// Move the synthetic clock past the confirmation window on the first lost response.
window.addEventListener('rota-save-checking',()=>{
  const end=Date.now()+api.CONFIRM_WINDOW_MS;Date.now=()=>end;
},{once:true});
globalThis.fetch=async(path,opts)=>{
  if(path==='/api/workspaces/w1')return json({workspace:{...workspace,revision:5}});
  if(path.endsWith('/lead-context'))return json({workspace_revision:4,input_revision:1,context_hash:'current',segments:[],people:[]});
  if(path.startsWith('/api/commands/')){
    assert.equal(opts.method||'GET','GET');assert.equal(opts.body,undefined);
    receipts.push(path.split('/').at(-1));return answerRead.promise;
  }
  if(path!=='/api/commands')return serve(path,opts);
  const body=JSON.parse(opts.body),key=opts.headers.get('Idempotency-Key');
  writes.push({body,key});
  if(body.kind==='workspace.undo'){undone.send();return json({workspace:{...workspace,revision:6}});}
  if(writes.length===1){issued.send();return fail(502);}
  second.send();return json(result);
};
"""

SUBMIT_SESSION = r"""
if(moving)moveAssignmentDialog(ctx,{workspace,shifts},'seat-p1','new');
else{
  ctx.catalogues.assignment_types[0].definition={};
  shiftForm(ctx,{workspace,shifts},kind==='shift.create'?undefined:shifts[0],{shift:shifts[0]});
}
await settle();
const form=document.querySelectorAll('form').at(-1);
form.requestSubmit=()=>submit(form);
const field=moving?form.querySelector('textarea'):named(form,'Session start');
if(moving){change(field,'Keep this reason');change(named(form,'Named supervisor'),'s1');}
else{picker.setDateValue(field,'2026-10-06T08:00');field.dispatchEvent(new Event('change',{bubbles:true}));}
const typed=()=>moving?field.value:picker.dateValue(field),before=typed();
await settle();calculate(form);await settle();
assert.match(form.textContent,/Not saved yet/);
submit(form);await issued.promise;await settle();
"""

LOST_RESPONSE = r"""
assert.match(form.textContent,/confirm whether it saved/i);
const original=writes[0];assert.ok(original.key);
assert.equal(original.body.kind,kind);assert.equal(original.body.expected_revision,4);
assert.deepEqual(original.body,{...previews[0],expected_fingerprint:'seen'});
const advance=async()=>{
  await api.request('/api/workspaces/w1');await settle();
  assert.equal(api.knownRevision(workspace.id),5);
};
"""


UNCERTAIN = UNCERTAIN_SETUP + SUBMIT_SESSION + LOST_RESPONSE


@pytest.mark.parametrize(('kind', 'when'), [
    ('shift.create', 'before-revision'),
    ('shift.update', 'after-revision'),
    ('shift.create', 'retry'),
    ('shift.update', 'saving'),
    ('shift.create', 'checking'),
])
def test_empty_session_keeps_its_receipt_when_the_people_list_settles(client_modules, kind, when):
    run(client_modules, f"const kind='{kind}',when='{when}';" + UNCERTAIN_SETUP + r"""
shifts[0].participants=[];
const respond=globalThis.fetch,listing=hold(),lost=hold(),codes=[];
let loads=0;
window.addEventListener('rota-save-failed',e=>codes.push(e.detail.code));
globalThis.fetch=async(path,opts)=>{
  if(path.startsWith('/api/people-picker?')&&path.includes('day=2026-10-06')){
    loads++;
    if(when==='retry'&&loads===1)return fail(422);
    await listing.promise;
  }
  const response=await respond(path,opts);
  if(path==='/api/commands'&&when==='saving')await lost.promise;
  return response;
};
const finishList=async()=>{
  assert.match(form.textContent,/Loading people/);
  listing.send();await settle();
  assert.doesNotMatch(form.textContent,/Loading people|Retry loading the people list/);
};
""" + SUBMIT_SESSION + r"""
assert.equal(loads,1);assert.deepEqual(writes[0].body.payload.participants,[]);
if(when==='saving'){
  assert.deepEqual(codes,[]);await finishList();lost.send();await settle();
}
""" + LOST_RESPONSE + r"""
assert.deepEqual(codes,['SAVE_UNCONFIRMED']);
const check=()=>form.querySelectorAll('button').find(b=>b.textContent==='Check save');
if(when==='before-revision')await finishList();
await advance();
if(when==='retry'){await retry(form,'the people list');assert.equal(loads,2);}
if(when==='after-revision'||when==='retry')await finishList();
await tick(50);await tick(900);
assert.equal(previews.length,1);assert.deepEqual(receipts,[]);assert.deepEqual(writes,[original]);
assert.ok(check(),form.textContent);check().click();await settle();
assert.deepEqual(receipts,[original.key]);
if(when==='checking')await finishList();
answerRead.send(committed());await settle();
assert.deepEqual(receipts,[original.key]);assert.deepEqual(writes,[original]);
assert.deepEqual(confirmed.map(d=>[d.kind,d.payload,d.replayed]),[[kind,original.body.payload,true]]);
assert.equal(refreshed,1);assert.equal(form.isConnected,false);
""")


@pytest.mark.parametrize('edit', ['add', 'remove', 'input', 'revoke', 'selection'])
def test_session_receipt_requires_unchanged_participants_inputs_and_access(client_modules, edit):
    run(client_modules, f"const kind='shift.update',edit='{edit}';" + UNCERTAIN + r"""
const click=label=>form.querySelectorAll('button').find(b=>b.textContent===label).click();
if(edit==='add')click('Add participant');
if(edit==='remove')click('Remove participant');
if(edit==='input'){picker.setDateValue(field,'2026-10-07T08:00');field.dispatchEvent(new Event('input',{bubbles:true}));}
if(edit==='revoke')ctx.me.roles=['staff'];
if(edit==='selection'){
  const person=named(form,'Participant');assert.equal(person.value,'p1');
  change(person,'s3');assert.equal(person.value,'s3');
}
await advance();submit(form);await settle();
assert.doesNotMatch(form.textContent,/Check save/);
assert.deepEqual(receipts,[]);assert.deepEqual(writes,[original]);
assert.deepEqual(confirmed,[]);assert.equal(refreshed,0);assert.ok(form.isConnected);
""")


@pytest.mark.parametrize('kind', ['shift.update', 'shift.create', 'draft.move'])
@pytest.mark.parametrize('outcome', ['committed', 'absent', 'unavailable', 'unchanged', 'reread'])
def test_unconfirmed_session_save_checks_only_the_original_receipt_after_revision_change(client_modules, kind, outcome):
    run(client_modules, f"const kind='{kind}',outcome='{outcome}';" + UNCERTAIN + r"""
if(outcome==='unchanged'){
  await tick(50);await tick(900);
  assert.doesNotMatch(form.textContent,/Not saved yet/);assert.match(form.textContent,/confirm whether it saved/i);
  submit(form);await second.promise;await settle();
  assert.deepEqual(writes,[original,original]);assert.deepEqual(receipts,[]);
  assert.doesNotMatch(form.textContent,/Reopen/);
}else{
  await advance();await tick(50);await tick(900);
  assert.deepEqual(receipts,[]);assert.deepEqual(writes,[original]);
  const check=form.querySelectorAll('button').find(b=>b.textContent==='Check save');
  assert.ok(check,form.textContent);
  check.click();submit(form);await settle();
  assert.deepEqual(receipts,[original.key]);
  if(outcome==='reread'){
    Object.assign(result,{workspace:{id:'w1',revision:5,undo_change_id:'original-change'},workspace_reread_required:true,delta:null});
  }else if(outcome!=='committed'){
    answerRead.send(outcome==='absent'?missing():fail(503));await settle();
    assert.match(form.textContent,/confirm whether it saved/i);
    const target=moving?'Move':kind==='shift.create'?'Add session':'the session';
    assert.ok(form.textContent.includes('Check the rota for your change before reopening '+target+'.'),form.textContent);
    if(kind==='shift.create')assert.doesNotMatch(form.textContent,/reopen(ing)? the session/i);
    assert.ok(check.isConnected&&!check.disabled);
    assert.doesNotMatch(form.textContent,/Not saved yet|not saved\.|Private result|No receipt/i);
    assert.ok(form.isConnected);assert.equal(typed(),before);
    assert.deepEqual(confirmed,[]);assert.equal(refreshed,0);assert.deepEqual(writes,[original]);
    answerRead=hold();submit(form);await settle();assert.deepEqual(receipts,[original.key,original.key]);
  }
  answerRead.send(committed());await settle();
  assert.deepEqual(writes,[original]);
}
assert.equal(form.isConnected,false);assert.equal(refreshed,1);
if(outcome==='reread'){
  assert.equal(confirmed[0].result.workspace_reread_required,true);
  assert.equal(api.savingNow(),false);assert.deepEqual(receipts,[original.key]);
}
assert.deepEqual(confirmed.map(d=>[d.kind,d.payload,d.replayed]),[[kind,original.body.payload,outcome!=='unchanged']]);
assert.doesNotMatch(body.textContent,/Private result/);
await tick(0); // The session editor leaves its confirmation to the unclaimed Undo timer.
const undo=body.querySelectorAll('.toast-action').filter(b=>b.textContent==='Undo');
assert.equal(undo.length,1);undo[0].click();await undone.promise;
assert.equal(writes.at(-1).body.kind,'workspace.undo');
assert.equal(writes.at(-1).body.payload.undo_of,'original-change');
assert.equal(writes.at(-1).body.expected_revision,5);
""")


@pytest.mark.parametrize('outcome', ['changed', 'revoked', 'account', 'closed', 'reset', 'late-edit', 'late-revoke'])
def test_unconfirmed_receipt_never_confirms_a_different_edit_or_discloses_after_access_loss(client_modules, outcome):
    run(client_modules, f"const kind='draft.move',outcome='{outcome}';" + UNCERTAIN + r"""
await advance();
if(outcome==='changed')change(field,'Keep the new reason');
if(outcome==='revoked')ctx.me.roles=['staff'];
if(outcome==='account')ctx.me={...ctx.me,identity_id:'other'};
if(outcome==='closed')form.closest('dialog').remove();
if(outcome==='reset')api.clearSessionState();
submit(form);await settle();
assert.deepEqual(receipts,outcome.startsWith('late-')?[original.key]:[]);
if(outcome==='late-edit')change(field,'Keep the new reason');
if(outcome==='late-revoke')ctx.me.roles=['staff'];
answerRead.send(committed());await settle();
if(outcome!=='closed')assert.ok(form.isConnected);
if(outcome==='changed'||outcome==='late-edit')assert.equal(typed(),'Keep the new reason');
assert.deepEqual(confirmed,[]);assert.equal(refreshed,0);assert.deepEqual(writes,[original]);
assert.doesNotMatch(body.textContent,/Private result|moved to the selected session|Grant skill|Skill ends early|Undo/);
""")


# A clean add rests on nothing yet, so it has no stop to test before anything of it was checked.
@pytest.mark.parametrize('kind,mode,changed', [
    *((kind, mode, False) for kind in ('shift.update', 'shift.create') for mode in ('clock', 'previewed', 'live', 'before')),
    *(('shift.update', mode, True) for mode in ('clock', 'previewed', 'live', 'before')),
    ('shift.create', 'previewed', True), ('shift.create', 'live', True),
])
def test_undo_during_time_resolution_or_before_submit_advances_unless_the_session_changed(client_modules, kind, mode, changed):
    run(client_modules, f"const kind='{kind}',mode='{mode}',changed={json.dumps(changed)};" + REVISION + r"""
if(mode==='previewed'){calculate(form);await settle();assert.match(form.textContent,/Not saved yet/);}
if(mode==='live'){await tick(50);await tick(900);assert.equal(previews.length,1);assert.match(form.textContent,/Not saved yet/);}
if(mode==='clock'){submit(form);await settle();assert.deepEqual(writes,[]);}
await (await undo()).finish();
if(mode==='clock')clock.send();else submit(form);
await settle();
if(adding&&mode!=='previewed'&&mode!=='live'){
  await issued.promise;await settle();
  assert.equal(form.isConnected,false);
  assert.deepEqual(writes.map(w=>[w.kind,w.expected_revision,w.expected_fingerprint]),[[kind,5,undefined]]);
}else if(!changed){
  await until(()=>!form.isConnected);
  assert.equal(form.isConnected,false);
  // What was checked before the Undo is checked again after it.
  assert.deepEqual(writes.map(w=>[w.kind,w.expected_revision,w.expected_fingerprint]),[[kind,5,'seen']]);
  assert.equal(previews.at(-1).expected_revision,5);
}else{
  await until(()=>changedWords.test(form.textContent));
  assert.equal(form.isConnected,true);assert.equal(typed(),before);
  assert.match(form.textContent,changedWords);
  assert.doesNotMatch(form.textContent,/Not saved yet/);
  assert.deepEqual(writes,[]);
}
""")


@pytest.mark.parametrize('mode', ['choice', 'answer'])
@pytest.mark.parametrize('changed', [False, True])
def test_add_session_checks_a_supervisor_choice_or_negative_answer_again_after_undo(client_modules, mode, changed):
    run(client_modules, f"const kind='shift.create',mode='{mode}',changed={json.dumps(changed)};" + REVISION + r"""
form.querySelectorAll('button').find(b=>b.textContent==='Add participant').click();await settle();
change(named(form,'Participant'),'p1');await settle();
change(named(form,'Participation role'),'trainee');await settle();
const link=named(form,'Named supervisor');
if(mode==='choice'){
  change(link,'s1');await settle();assert.equal(link.value,'s1');assert.deepEqual(options,[]);
}else{
  assert.deepEqual(options.map(q=>[q.shift.participants[0].participation,q.expected_revision]),[['staff',4],['trainee',4]]);
  assert.ok(link.parentElement.hidden);
}
const asked=options.length;
await (await undo()).finish();
if(changed){
  submit(form);await until(()=>changedWords.test(form.textContent));calculate(form);await settle();
  assert.match(form.textContent,changedWords);
  assert.equal(typed(),before);assert.equal(link.value,mode==='choice'?'s1':'');
  assert.deepEqual([writes,previews],[[],[]]);
}else{
  submit(form);await issued.promise;await settle();
  if(mode==='answer'){assert.ok(options.length>asked);assert.ok(options.slice(asked).every(q=>q.expected_revision===5));}
  assert.deepEqual([previews,writes].map(all=>all.map(q=>q.expected_revision)),[[5],[5]],'its check comes before the save');
  assert.equal(writes[0].payload.participants[0].supervisor_person_id,mode==='choice'?'s1':null);
}
""")


def test_api_move_preview_stale_lock_edit_delta_undo_and_reload(h, client_modules):
    created = h.shift(h.workspace(), '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00')
    target_res = h.shift(created['workspace'], '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', people=[])
    locked_res = h.shift(target_res['workspace'], '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00', people=[])
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Shift, locked_res['shift_id']).locked = True
    held = h.detail(locked_res['workspace'])
    rows = {s['id']: s for s in held['shifts']}
    source, target, locked = rows[created['shift_id']], rows[target_res['shift_id']], rows[locked_res['shift_id']]
    aid = source['participants'][0]['id']
    pid = source['participants'][0]['person_id']

    cmd = {
        'kind': 'draft.move',
        'expected_revision': held['workspace']['revision'],
        'payload': {
            'workspace_id': held['workspace']['id'],
            'assignment_id': aid,
            'target_shift_id': target['id'],
            'reason': 'Move placement to open session',
        },
    }
    preview = h.client('coordinator').post('/api/planner/preview', json=cmd)
    assert preview.status_code == 200, preview.text
    fp = preview.json()['source_fingerprint']

    # Stale revision, stale fingerprint, and locked target are refused cleanly without mutating state.
    for bad, expected_code in (
        ({**cmd, 'expected_revision': held['workspace']['revision'] - 1}, 'STALE_REVISION'),
        ({**cmd, 'expected_fingerprint': '0' * 64}, 'STALE_PREVIEW'),
        ({**cmd, 'payload': {**cmd['payload'], 'target_shift_id': locked['id']}}, 'ASSIGNMENT_LOCKED'),
    ):
        resp = h.client('coordinator').post('/api/commands', headers={'idempotency-key': str(uuid.uuid4())}, json=bad)
        assert resp.status_code == 409 and resp.json()['error']['code'] == expected_code

    # Fingerprint-bound atomic move succeeds and patches the held draft via edit_delta.applyEditDelta.
    move_resp = h.client('coordinator').post(
        '/api/commands',
        headers={'idempotency-key': str(uuid.uuid4())},
        json={**cmd, 'expected_fingerprint': fp},
    )
    assert move_resp.status_code == 200, move_resp.text
    move_reply = move_resp.json()

    reloaded = h.detail(move_reply['workspace'])
    reloaded_rows = {s['id']: s for s in reloaded['shifts']}
    assert not reloaded_rows[source['id']]['participants']
    assert [p['person_id'] for p in reloaded_rows[target['id']]['participants']] == [pid]

    # Single Undo restores the original placement and persists across reload.
    undo_resp = h.client('coordinator').post(
        '/api/commands',
        headers={'idempotency-key': str(uuid.uuid4())},
        json={
            'kind': 'workspace.undo',
            'target_id': held['workspace']['id'],
            'expected_revision': move_reply['workspace']['revision'],
            'payload': {'reason': 'Undo', 'undo_of': move_reply['workspace']['undo_change_id']},
        },
    )
    assert undo_resp.status_code == 200, undo_resp.text
    undo_reply = undo_resp.json()

    restored = h.detail(undo_reply['workspace'])
    restored_rows = {s['id']: s for s in restored['shifts']}
    assert [p['person_id'] for p in restored_rows[source['id']]['participants']] == [pid]
    assert not restored_rows[target['id']]['participants']

    # Verify edit_delta.applyEditDelta applies both move and undo replies cleanly in-place.
    patched = run_node(client_modules, f"""
const ed=await import(EDIT_DELTA);
const held={json.dumps(held)};
const moveReply={json.dumps(move_reply)};
const undoReply={json.dumps(undo_reply)};
const afterMove=ed.applyEditDelta(held,moveReply);
const afterUndo=afterMove?ed.applyEditDelta(afterMove,undoReply):null;
const byId=d=>Object.fromEntries((d?.shifts||[]).map(s=>[s.id,s.participants.map(p=>p.person_id)]));
console.log(JSON.stringify({{
  moved:afterMove?byId(afterMove):null,
  undone:afterUndo?byId(afterUndo):null,
  revMove:afterMove?.workspace?.revision,
  revUndo:afterUndo?.workspace?.revision,
}}));process.exit(0);""")
    assert patched['moved'][source['id']] == []
    assert patched['moved'][target['id']] == [pid]
    assert patched['undone'][source['id']] == [pid]
    assert patched['undone'][target['id']] == []
    assert patched['revMove'] == move_reply['workspace']['revision']
    assert patched['revUndo'] == undo_reply['workspace']['revision']


def test_app_and_api_wire_draft_move_undo_proposal_guard_and_drag_drop():
    api = (SRC / 'api.ts').read_text(encoding='utf-8')
    app = (SRC / 'app.ts').read_text(encoding='utf-8')
    css = CSS.read_text(encoding='utf-8')
    assert "'draft.move'" in api[api.index('const DRAFT_EDITS'):api.index('let draftGuard')]
    assert "'draft.move':draftEdit('Assignment moved')" in api
    assert "moveAssignmentDialog" in app and "canDropMoveTarget" in app
    assert "[data-move-target][data-shift]" in app
    assert ".is-dragging .pchip.gap[data-move-target]" in css
    assert "effectAllowed='link'" in app


def test_move_target_options_large_rota_memoizes_and_defers_select_population(
    client_modules,
):
    got = run_node(client_modules, r"""
let frames=[],timers=[];
globalThis.requestAnimationFrame=fn=>{frames.push(fn);return frames.length;};
globalThis.cancelAnimationFrame=id=>{frames[id-1]=null;};
globalThis.window=Object.assign(new EventTarget(),{
  setTimeout:fn=>{timers.push(fn);return timers.length;},
  clearTimeout:id=>{timers[id-1]=null;},
  requestAnimationFrame:globalThis.requestAnimationFrame,
  cancelAnimationFrame:globalThis.cancelAnimationFrame,
  innerHeight:900,innerWidth:1440,scrollY:0,
});
const pt=await import(PLANNER_TOOLS);
const total=1200,shifts=[],coverage=[];
for(let i=0;i<total;i++){
  const day=String((i%30)+1).padStart(2,'0');
  const h=String(8+(i%4)*2).padStart(2,'0');
  const eh=String(Number(h)+4).padStart(2,'0');
  shifts.push({
    id:`s-${String(i).padStart(4,'0')}`,workspace_id:'w1',assignment_type_id:'t1',
    location_id:'l'+(i%6),service_ids:['sv1'],
    start:`2026-10-${day}T${h}:00:00Z`,end:`2026-10-${day}T${eh}:00:00Z`,
    locked:false,cancelled:false,closed:false,
    type_snapshot:{name:'Clinic duty',definition:{requirements:[{minimum:2}]}},
    participants:i===0?[{id:'a1',person_id:'p1'}]:[],
  });
  coverage.push({
    shift_id:`s-${String(i).padStart(4,'0')}`,required:2,
    scheduled:i===0?1:0,available_eligible:i===0?1:0,
    places_needed:2,places_filled:i===0?1:0,places_open:i===0?1:2,status:'gap',
  });
}
const moveCtx={
  me:{organisation:{timezone:'UTC',week_start:6}},
  catalogues:{
    people:[{id:'p1',display_name:'Person A'}],
    locations:Array.from({length:6},(_,i)=>({id:'l'+i,name:'Clinic '+i})),
    services:[{id:'sv1',name:'Service 1'}],
    assignment_types:[],memberships:[],categories:[],
  },
};
const data={
  workspace:{id:'w1',revision:1,status:'draft',starts_on:'2026-10-01',
    ends_on:'2026-10-31',validation:{findings:[],coverage}},
  shifts,
};
const t0=performance.now();
const res=pt.moveTargetOptions(moveCtx,data,'a1');
const elapsedMs=performance.now()-t0;
pt.moveAssignmentDialog(moveCtx,data,'a1','s-0010');
const sel=body.querySelector('dialog').querySelector('select');
const beforeCount=sel.querySelectorAll('option').length;
const beforeValue=sel.value;
for(const fn of frames.splice(0))if(fn)fn();
for(const fn of timers.splice(0))if(fn)fn();
const afterCount=sel.querySelectorAll('option').length;
const afterGroups=sel.querySelectorAll('optgroup').length;
const afterValue=sel.value;
// Also verify synchronous hydration when interacted before rAF fires.
body.replaceChildren();
frames=[];timers=[];
pt.moveAssignmentDialog(moveCtx,data,'a1','');
const sel2=body.querySelector('dialog').querySelector('select');
const earlyBefore=sel2.querySelectorAll('option').length;
const ev=new Event('mousedown');
Object.defineProperty(ev,'target',{value:sel2});
window.dispatchEvent(ev);
const earlyAfter=sel2.querySelectorAll('option').length;
console.log(JSON.stringify({
  count:res.choices.length,
  first:res.choices[0],
  last:res.choices.at(-1),
  elapsedMs:Math.round(elapsedMs),
  beforeCount,beforeValue,afterCount,afterGroups,afterValue,
  earlyBefore,earlyAfter,
  failures,
}));process.exit(0);""")
    assert got['failures'] == [], got
    assert got['count'] == 1199
    assert got['first']['group'] == 'Thu 1 Oct'
    assert got['first']['label'].startswith('Thu 1 Oct · ')
    assert got['last']['group'] == 'Fri 30 Oct'
    assert got['beforeCount'] == 1
    assert got['beforeValue'] == 's-0010'
    assert got['afterCount'] == 1199
    assert got['afterGroups'] == 30
    assert got['afterValue'] == 's-0010'
    assert got['earlyBefore'] == 1
    assert got['earlyAfter'] == 1200  # placeholder + 1199 targets
