"""Planner draft.move UI: person menu Move to…, open-place drag targets, target filtering,
live preview with findings/refusal, fingerprint-bound atomic submit, single Undo, and reload."""
import json
import subprocess
import uuid
from pathlib import Path

from apps.api import models as m
from apps.api.db import transaction
from tests.test_client_form_answers import FORM_DOM
from tests.test_client_toast_save import CLOCK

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
const unchecked={...data,workspace:{...data.workspace,validation:null}};
console.log(JSON.stringify({
  choices:res.choices,
  drop,
  lockedSourceDrop:pt.canDropMoveTarget(lockedSource,'a1','s-open-1'),
  uncheckedIds:pt.moveTargetOptions(moveCtx,unchecked,'a1').choices.map(c=>c.value),
  failures,
}));process.exit(0);""")
    assert got['failures'] == [], got
    assert [c['value'] for c in got['choices']] == ['s-open-1', 's-open-2']
    assert 'Clinic duty' in got['choices'][0]['label'] and '08:00–12:00' in got['choices'][0]['label']
    assert 'Unit 1' in got['choices'][0]['label']
    assert got['choices'][0]['hint'] == '1 open place'
    assert got['choices'][1]['hint'] == '2 open places'
    assert got['drop'] == {
        'open1': True, 'open2': True, 'same': False, 'locked': False,
        'closed': False, 'context': False, 'duplicate': False, 'full': False, 'roleGap': False,
    }
    assert got['lockedSourceDrop'] is False
    assert got['uncheckedIds'] == ['s-open-1', 's-open-2']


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
    script = FORM_DOM + FAKE_EXT + CLOCK + f"""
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
  catalogues:{{people:[{{id:'p1',display_name:'Person A'}}],locations:[{{id:'l1',name:'Unit 1'}},{{id:'l2',name:'Unit 2'}}],services:[{{id:'sv1',name:'Clinic'}}]}},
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
await new Promise(r=>realSetTimeout(r,40));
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
  previewHasAdvisory:previewText.includes('Could improve')&&previewText.includes('Slightly above weekly average'),
  calls,undoLabel,refreshed,failures,
}}));process.exit(0);
"""
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    assert got['failures'] == [], got
    assert got['refusedHasError'] and got['refusedHasMustFix'] and got['refusedStripsCancel']
    assert got['blockedUnchangedSubmit'] is True
    assert got['previewHasAdvisory'] is True
    assert got['undoLabel'] == 'Undo'
    assert got['refreshed'] == 1
    assert [c['path'] for c in got['calls']] == ['/api/planner/preview', '/api/commands', '/api/commands']
    move_cmd = got['calls'][1]['body']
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
