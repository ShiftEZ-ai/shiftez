"""Real planner_week and dom modules: what a refusal of a reasoned assign (RUL-E04) does to its reason field."""
import json
import subprocess


def run(client_modules, script):
    source = (f"import assert from 'node:assert/strict';"
              f"const p=await import({json.dumps((client_modules / 'planner_week.js').as_uri())});"
              f"const d=await import({json.dumps((client_modules / 'dom.js').as_uri())});{script}")
    done = subprocess.run(['node', '--input-type=module', '-e', source], capture_output=True, text=True, timeout=15)
    assert done.returncode == 0, done.stderr


def test_only_person_unavailable_and_schema_refusals_keep_the_reason(client_modules):
    run(client_modules, """
for(const code of ['PERSON_UNAVAILABLE','SCHEMA_INVALID'])assert.equal(p.reasonRefusal(code),'retry',code);
for(const code of ['EDIT_INVALID','MOVE_INVALID','SWAP_INVALID'])assert.equal(p.reasonRefusal(code),'final',code);
for(const code of ['STALE_PREVIEW','CHECK_INCOMPLETE'])assert.equal(p.reasonRefusal(code),null,code);
""")


def test_a_reason_of_spaces_is_refused_before_it_is_armed(client_modules):
    run(client_modules, """
assert.equal(d.reasonProblem('',3),'','empty is the required check, not this one');
for(const v of ['   ','  a  ','ab '])assert.equal(d.reasonProblem(v,3),'At least 3 characters',v);
for(const v of ['abc',' a b '])assert.equal(d.reasonProblem(v,3),'',v);
""")



def test_save_without_names_one_two_three_and_more_people(client_modules):
    run(client_modules, """
const w=names=>`Save without ${d.namesWords(names)}`;
assert.equal(w(['Ann']),'Save without Ann');
assert.equal(w(['Ann','Bo']),'Save without Ann and Bo');
assert.equal(w(['Ann','Bo','Cy']),'Save without Ann, Bo and Cy');
assert.equal(w(['Ann','Bo','Cy','Di']),'Save without Ann, Bo, Cy and 1 other');
assert.equal(w(['Ann','Bo','Cy','Di','Ed']),'Save without Ann, Bo, Cy and 2 others');
""")


def test_cover_of_counts_audited_override_without_counting_unoverridden_or_hard_blocked(client_modules):
    run(client_modules, """
const baseShift=(id,participants,conflicts=[],reports=[])=>({
  id,start:'2026-10-04T08:00:00Z',end:'2026-10-04T12:00:00Z',
  participants,double_booking_conflicts:conflicts,absence_reports:reports,
});
const makeData=(shifts,coverage,findings=[])=>({
  workspace:{id:'w1',revision:2,status:'draft',validation:{coverage,findings}},
  shifts,
});
// 1. Audited override on UNAVAILABLE absence keeps places_open = 0 and available = 1.
const overridden=makeData(
  [baseShift('s1',[{id:'a1',person_id:'p1',override_reason:'Reviewed leave cover'}],[{code:'UNAVAILABLE',person_id:'p1'}])],
  [{shift_id:'s1',required:1,scheduled:1,available_eligible:1,places_needed:1,places_filled:1,places_open:0,status:'covered'}],
  [{code:'UNAVAILABLE',severity:'warning',shift_id:'s1',person_id:'p1',detail:{override_applied:true}}],
);
assert.deepEqual(p.coverOf(overridden).get('s1'),{required:1,scheduled:1,available:1,gap:false,open:0,basic:0});

// 2. Un-overridden absence still leaves +1 open place.
const unoverridden=makeData(
  [baseShift('s1',[{id:'a1',person_id:'p1',override_reason:null}],[{code:'UNAVAILABLE',person_id:'p1'}])],
  [{shift_id:'s1',required:1,scheduled:1,available_eligible:1,places_needed:1,places_filled:1,places_open:0,status:'covered'}],
);
assert.deepEqual(p.coverOf(unoverridden).get('s1'),{required:1,scheduled:1,available:0,gap:true,open:1,basic:1});

// 3. Audited override with a TIME_OVERLAP or hard blocking error finding or absence report never fills the place.
const withOverlap=makeData(
  [baseShift('s1',[{id:'a1',person_id:'p1',override_reason:'Reviewed leave cover'}],
    [{code:'UNAVAILABLE',person_id:'p1'},{code:'TIME_OVERLAP',person_id:'p1'}])],
  [{shift_id:'s1',required:1,scheduled:1,available_eligible:1,places_needed:1,places_filled:1,places_open:0,status:'covered'}],
);
assert.equal(p.coverOf(withOverlap).get('s1').open,1);

const withHardError=makeData(
  [baseShift('s1',[{id:'a1',person_id:'p1',override_reason:'Reviewed leave cover'}],[{code:'UNAVAILABLE',person_id:'p1'}])],
  [{shift_id:'s1',required:1,scheduled:1,available_eligible:1,places_needed:1,places_filled:1,places_open:0,status:'covered'}],
  [{code:'UNAVAILABLE',severity:'error',shift_id:'s1',person_id:'p1'}],
);
assert.equal(p.coverOf(withHardError).get('s1').open,1);

const withReport=makeData(
  [baseShift('s1',[{id:'a1',person_id:'p1',override_reason:'Reviewed leave cover'}],
    [{code:'UNAVAILABLE',person_id:'p1'}],[{person_id:'p1'}])],
  [{shift_id:'s1',required:1,scheduled:1,available_eligible:1,places_needed:1,places_filled:1,places_open:0,status:'covered'}],
);
assert.equal(p.coverOf(withReport).get('s1').open,1);
""")


def test_non_exact_delta_updates_committed_shift_capacity_immediately(client_modules):
    source = (
        f"import assert from 'node:assert/strict';"
        f"const e=await import({json.dumps((client_modules / 'edit_delta.js').as_uri())});"
        r"""
const s1={id:'s1',start:'2026-10-04T08:00:00Z',end:'2026-10-04T12:00:00Z',cancelled:false,locked:false,
  type_snapshot:{definition:{requirements:[{minimum:1}]}},participants:[]};
const held={
  workspace:{id:'w1',revision:4,content_revision:4,status:'draft',validation_current:true,
    validation:{valid:false,error_count:1,fingerprint:'fp4',evaluated_at:'2026-10-04T08:00:00Z',findings:[],
      coverage:[{shift_id:'s1',start:s1.start,end:s1.end,scheduled:0,available_eligible:0,required:1,
        places_needed:1,places_filled:0,places_open:1,status:'gap'}]}},
  shifts:[s1],current_fingerprint:'fp4',health:{checked:true,valid:false},
};
// Large/windowed draft save with delta: null (non-exact delta) assigning an overridden absent person.
const committedShift={...s1,
  participants:[{id:'a1',person_id:'p1',override_reason:'Reviewed leave cover'}],
  double_booking_conflicts:[{code:'UNAVAILABLE',person_id:'p1'}],
};
const reply={
  workspace:{id:'w1',revision:5,content_revision:5,status:'draft',validation_current:false,
    validation:{scope:'command_changes',checking:true}},
  shifts:[committedShift],removed_shift_ids:[],delta:null,health:{checked:false},
};
const patched=e.applyCommittedShiftRows(held,reply);
assert.ok(patched);
assert.equal(patched.workspace.validation_current,false);
assert.equal(patched.current_fingerprint,'');
assert.equal(patched.workspace.validation.coverage.length,1);
assert.deepEqual(patched.workspace.validation.coverage[0],{
  shift_id:'s1',start:s1.start,end:s1.end,scheduled:1,available_eligible:1,required:1,
  places_needed:1,places_filled:1,places_open:0,status:'covered',
});

// Removing the participant on a subsequent non-exact delta re-opens the place immediately.
const replyRemove={
  workspace:{id:'w1',revision:6,content_revision:6,status:'draft',validation_current:false,
    validation:{scope:'command_changes',checking:true}},
  shifts:[{...s1,participants:[],double_booking_conflicts:[]}],removed_shift_ids:[],delta:null,health:{checked:false},
};
const patchedRemoved=e.applyCommittedShiftRows(patched,replyRemove);
assert.equal(patchedRemoved.workspace.validation.coverage[0].places_open,1);
assert.equal(patchedRemoved.workspace.validation.coverage[0].status,'gap');

// Server-returned coverage alongside committed rows is preferred when present.
const replyWithServerCov={
  ...reply,
  coverage:[{shift_id:'s1',start:s1.start,end:s1.end,scheduled:1,available_eligible:1,required:2,
    places_needed:2,places_filled:1,places_open:1,status:'gap'}],
};
const patchedServer=e.applyCommittedShiftRows(held,replyWithServerCov);
assert.equal(patchedServer.workspace.validation.coverage[0].places_needed,2);
assert.equal(patchedServer.workspace.validation.coverage[0].places_open,1);
"""
    )
    done = subprocess.run(['node', '--input-type=module', '-e', source], capture_output=True, text=True, timeout=15)
    assert done.returncode == 0, done.stderr


def test_stale_draft_reconciliation_retries_once_when_admissible_and_refuses_cleanly_on_material_change(client_modules):
    from tests.test_client_read_recovery import run as run_dom

    run_dom(client_modules, r"""
const p=await mod('planner_week.js');
const {draftImpact}=await mod('draft_impact.js');

const shift={id:'s1',assignment_type_id:'ty1',location_id:'loc1',service_ids:['sv1'],
  start:'2026-10-04T08:00:00Z',end:'2026-10-04T12:00:00Z',attributes:{},
  cancelled:false,closed:false,locked:false,participants:[]};
const w={id:'w1',revision:4,status:'draft',validation:{findings:[]}};
const candidate={person_id:'p1',display_name:'Dr Alpha',status:'blocked',override_allowed:true,
  findings:[{code:'UNAVAILABLE',severity:'error',rule_id:null,message:'Away'}]};
const initialResult={workspace_revision:4,shift_id:'s1',replace_assignment_id:null,
  source_fingerprint:'fp-4',slot:{start:shift.start,end:shift.end,participation:'staff',overtime:false,segments:[]},
  candidates:[candidate]};

const unownedConflicts=[];
window.addEventListener('rota-conflict',e=>{if(!e.detail?.owned)unownedConflicts.push(e.detail);});

// Scenario 1: 409 STALE_REVISION on override save -> fetches latest rev 5 + fresh fill-options -> auto-retries once cleanly!
let commandCalls=[],fillCalls=[];
globalThis.fetch=async(path,opts={})=>{
  const url=String(path);
  if(url.startsWith('/api/workers/status'))return json({available:false});
  if(url==='/api/workspaces/w1?view=compact')return json({workspace:{...w,revision:5}});
  if(url.startsWith('/api/workspaces/w1/parts?part=shifts'))return json({revision:5,items:[shift],has_more:false,limit:100});
  if(url.startsWith('/api/planner/fill-options')){
    const body=JSON.parse(opts.body);fillCalls.push(body);
    return json({...initialResult,workspace_revision:5,source_fingerprint:'fp-5',candidates:[candidate]});
  }
  if(url==='/api/commands'){
    const body=JSON.parse(opts.body);commandCalls.push(body);
    if(body.expected_revision===4){
      return new Response(JSON.stringify({error:{code:'STALE_REVISION',message:'Draft changed'}}),
        {status:409,headers:{'content-type':'application/json'}});
    }
    return json({workspace:{...w,revision:6},validation:{error_count:0,findings:[]},shifts:[shift],removed_shift_ids:[]});
  }
  throw new Error('Unexpected fetch: '+url);
};
const saved=await p.assignCandidate(w,shift,candidate,initialResult,'Reviewed leave cover');
assert.equal(saved.revision,6);
assert.deepEqual(commandCalls.map(c=>[c.expected_revision,c.expected_fingerprint,c.payload.override_reason]),[
  [4,'fp-4','Reviewed leave cover'],
  [5,'fp-5','Reviewed leave cover'],
]);
assert.deepEqual(fillCalls.map(c=>c.expected_revision),[5]);
assert.equal(unownedConflicts.length,0,'owned errors suppress duplicate rota-conflict toasts');

// Scenario 1b: a server without the session page answers 404 -> the retry reads the rota through the shared schedule view.
{
  const byPage=globalThis.fetch,whole=[];commandCalls=[];
  globalThis.fetch=async(path,opts={})=>{
    const url=String(path);
    if(url.startsWith('/api/workspaces/w1/parts?part=shifts'))
      return new Response(JSON.stringify({error:{code:'NOT_FOUND',message:'Not found'}}),{status:404,headers:{'content-type':'application/json'}});
    if(url==='/api/workspaces/w1?view=schedule'){whole.push(url);return json({workspace:{...w,revision:5},shifts:[shift]});}
    return byPage(path,opts);
  };
  assert.equal((await p.assignCandidate(w,shift,candidate,initialResult,'Reviewed leave cover')).revision,6);
  assert.equal(whole.length,1);
  assert.deepEqual(commandCalls.map(c=>c.expected_revision),[4,5]);
}

// Scenario 2: 409 STALE_PREVIEW where fresh fill-options shows a new non-overrideable hard safety block (MIN_REST).
commandCalls=[];
globalThis.fetch=async(path,opts={})=>{
  const url=String(path);
  if(url.startsWith('/api/workers/status'))return json({available:false});
  if(url==='/api/workspaces/w1?view=compact')return json({workspace:{...w,revision:5}});
  if(url.startsWith('/api/workspaces/w1/parts?part=shifts'))return json({revision:5,items:[shift],has_more:false,limit:100});
  if(url.startsWith('/api/planner/fill-options')){
    return json({...initialResult,workspace_revision:5,source_fingerprint:'fp-5',candidates:[
      {...candidate,override_allowed:false,findings:[{code:'MIN_REST',severity:'error',rule_id:'r-rest',message:'Rest breached'}]},
    ]});
  }
  if(url==='/api/commands'){
    commandCalls.push(JSON.parse(opts.body));
    return new Response(JSON.stringify({error:{code:'STALE_PREVIEW',message:'Inputs changed'}}),
      {status:409,headers:{'content-type':'application/json'}});
  }
  throw new Error('Unexpected fetch: '+url);
};
await assert.rejects(()=>p.assignCandidate(w,shift,candidate,initialResult,'Reviewed leave cover'),
  err=>err instanceof p.ReconcileRefusal&&/cannot be overridden/i.test(err.message));
assert.equal(commandCalls.length,1,'must not retry save when a new hard safety block appeared');
assert.equal(unownedConflicts.length,0);

// Scenario 3: 409 STALE_INPUTS where someone else already took the open seat on this session.
commandCalls=[];
globalThis.fetch=async(path,opts={})=>{
  const url=String(path);
  if(url.startsWith('/api/workers/status'))return json({available:false});
  if(url==='/api/workspaces/w1?view=compact')return json({workspace:{...w,revision:5}});
  if(url.startsWith('/api/workspaces/w1/parts?part=shifts'))return json({revision:5,items:[
    {...shift,participants:[{id:'a-other',person_id:'p2'}]},
  ],has_more:false,limit:100});
  if(url==='/api/commands'){
    commandCalls.push(JSON.parse(opts.body));
    return new Response(JSON.stringify({error:{code:'STALE_INPUTS',message:'Inputs changed'}}),
      {status:409,headers:{'content-type':'application/json'}});
  }
  throw new Error('Unexpected fetch: '+url);
};
await assert.rejects(()=>p.assignCandidate(w,shift,candidate,initialResult,'Reviewed leave cover'),
  err=>err instanceof p.ReconcileRefusal&&/Someone else was already assigned/i.test(err.message));
assert.equal(commandCalls.length,1,'must not overwrite or pile onto a taken seat');
assert.equal(unownedConflicts.length,0);

// Scenario 4: draftImpact (non-supervised) reconciles 409 STALE_REVISION once via fresh meta + preview.
const form=document.createElement('form');main.append(form);
form.checkValidity=form.reportValidity=()=>true;
commandCalls=[];
globalThis.fetch=async(path,opts={})=>{
  const url=String(path);
  if(url==='/api/workspaces/w1?view=compact')return json({workspace:{...w,revision:5}});
  if(url==='/api/planner/preview'){
    const body=JSON.parse(opts.body);
    return json({source_fingerprint:'fp-prev-'+body.expected_revision,impact:{counts:{added:0,removed:0,changed:1},changes:[]},
      validation:{valid:true,error_count:0,findings:[]}});
  }
  if(url==='/api/commands'){
    const body=JSON.parse(opts.body);commandCalls.push(body);
    if(body.expected_revision===4){
      return new Response(JSON.stringify({error:{code:'STALE_REVISION',message:'Draft changed'}}),
        {status:409,headers:{'content-type':'application/json'}});
    }
    return json({workspace:{...w,revision:6},shifts:[shift],removed_shift_ids:[]});
  }
  throw new Error('Unexpected fetch: '+url);
};
const {ownErrors}=await mod('api.js');
const save=draftImpact(form,ctx,()=>({kind:'series.expand',expected_revision:4,payload:{workspace_id:'w1',series_ids:['r1']}}));
const retried=await ownErrors(save);
assert.equal(retried.workspace.revision,6);
assert.deepEqual(commandCalls.map(c=>[c.expected_revision,c.expected_fingerprint]),[[4,undefined],[5,'fp-prev-5']]);
assert.equal(unownedConflicts.length,0);

// Scenario 5: Save without removes refused participants (emitting participants-changed) and submits immediately;
// the pre-save participants-changed read must not invalidate or cancel the newer save (RUL-E04 regression).
ctx.catalogues.people=[{id:'p1',display_name:'Dr One'},{id:'p2',display_name:'Dr Two'}];
const editForm=document.createElement('form');main.append(editForm);
editForm.checkValidity=editForm.reportValidity=()=>true;
let people=['p1','p2'],refusedAs='EDIT_INVALID';
commandCalls=[];
globalThis.fetch=async(path,opts={})=>{
  const url=String(path);
  if(url==='/api/planner/preview'){
    return new Response(JSON.stringify({error:{code:refusedAs,message:'On leave',details:{people:['p1','p2']}}}),
      {status:422,headers:{'content-type':'application/json'}});
  }
  if(url==='/api/commands'){
    commandCalls.push(JSON.parse(opts.body));
    return json({workspace:{...w,revision:5},shifts:[shift],removed_shift_ids:[]});
  }
  throw new Error('Unexpected fetch: '+url);
};
const sessionStub={
  mode:'edit',sessionTarget:'session',valid:()=>true,problem:()=>'',canCheckReceipt:()=>false,
  pin:()=>{},requireReopen:m=>m||'reopen',conflict:()=>undefined,
  // The rota does not move here.
  hold:()=>{},asked:()=>{},moved:()=>{},behind:()=>false,twin:()=>'',waiting:()=>'',asking:()=>false,sessions:()=>['s1'],
};
let saveWithoutDone=null,byReason=null;
const saveEdit=draftImpact(editForm,ctx,async()=>{
  await Promise.resolve();
  return {kind:'shift.update',expected_revision:4,payload:{workspace_id:'w1',shift_id:'s1',participants:people.map(id=>({person_id:id}))}};
},false,()=>['s1'],(ids,reason)=>{
  byReason=reason;if(!reason)return;
  people=people.filter(id=>!ids.includes(id));
  editForm.dispatchEvent(new Event('participants-changed'));
  saveWithoutDone=ownErrors(saveEdit);
},undefined,sessionStub);
const calcBtn=[...editForm.querySelectorAll('button')].find(b=>b.textContent==='Calculate draft impact');
const without=()=>[...editForm.querySelectorAll('button')].find(b=>b.textContent.startsWith('Save without '));
// #4765: what no reason can allow offers the same way out, and says that the fill panel is none.
calcBtn.click();
await settle();
assert.ok(without(),'Save without button must appear after a final refusal that names people');
without().click();
assert.equal(byReason,false);
refusedAs='PERSON_UNAVAILABLE';calcBtn.click();
await settle();
assert.ok(without(),'Save without button must appear after PERSON_UNAVAILABLE preview refusal');
without().click();
assert.equal(byReason,true);
assert.ok(saveWithoutDone,'Save without must invoke save');
const savedWithout=await saveWithoutDone;
assert.equal(savedWithout.workspace.revision,5);
assert.equal(commandCalls.length,1);
assert.deepEqual(commandCalls[0].payload.participants,[]);
""")


def test_the_one_retry_never_saves_a_changed_choice_twice_or_after_a_refusal(client_modules):
    # #3816 with #3953: a candidate is saved again once, after a reread. Every other refusal ends the attempt.
    from tests.test_client_read_recovery import run as run_dom

    run_dom(client_modules, r"""
const p=await mod('planner_week.js');
const session={id:'s1',assignment_type_id:'ty1',location_id:'loc1',service_ids:['sv1'],
  start:'2026-10-04T08:00:00Z',end:'2026-10-04T12:00:00Z',attributes:{},cancelled:false,closed:false,locked:false,participants:[]};
const w={id:'w1',revision:4,status:'draft',validation:{findings:[]}};
const slot={start:session.start,end:session.end,participation:'staff',overtime:false,segments:[]};
const free={person_id:'p1',display_name:'Dr Alpha',status:'ok',findings:[]};
const on=(id,person_id)=>({id,person_id,start:session.start,end:session.end});
const refusal=([status,code])=>new Response(JSON.stringify({error:{code,message:'PRIVATE '+code,details:{private:'PRIVATE'}}}),
  {status,headers:{'content-type':'application/json'}});
async function attempt({shift=session,fresh=session,cand=free,next=free,replace=null,reason='',status='draft',first=[409,'STALE_REVISION'],asked,second}={}){
  const sent=[];
  globalThis.fetch=async(path,opts={})=>{
    const url=String(path);
    if(url.startsWith('/health'))return new Response('',{status:503});
    if(url==='/api/workspaces/w1?view=compact')return json({workspace:{...w,revision:5,status}});
    if(url.startsWith('/api/workspaces/w1/parts'))return json({revision:5,items:fresh?[fresh]:[],has_more:false,limit:100});
    if(url.startsWith('/api/planner/fill-options'))return asked?refusal(asked)
      :json({workspace_revision:5,shift_id:'s1',replace_assignment_id:replace,source_fingerprint:'fp-5',slot,candidates:next?[next]:[]});
    if(url!=='/api/commands')throw new Error('Unexpected fetch: '+url);
    sent.push(JSON.parse(opts.body));
    const bad=sent.length===1?first:second;
    return bad?refusal(bad):json({workspace:{...w,revision:6},validation:{error_count:0,findings:[]},shifts:[],removed_shift_ids:[]});
  };
  const error=await p.assignCandidate(w,shift,cand,{workspace_revision:4,source_fingerprint:'fp-4',replace_assignment_id:replace,slot,candidates:[cand]},reason)
    .then(()=>null,e=>e);
  return {error,sent};
}
const blocked=(...codes)=>({...free,status:'blocked',override_allowed:true,findings:codes.map(code=>({code,severity:'error',rule_id:null,message:'x'}))});
const trainee=id=>({...free,assignment_stamp:'st',supervision:{choices:[],proposal:{...slot,person_id:'p1',participation:'trainee',fixed:false,team_lead:false,supervisor_person_id:id}}});

// Nothing changed that matters: exactly one more save, bound to the new check.
for(const code of ['STALE_REVISION','STALE_PREVIEW','STALE_INPUTS']){
  const {error,sent}=await attempt({first:[409,code]});
  assert.equal(error,null,code);
  assert.deepEqual(sent.map(c=>[c.expected_revision,c.expected_fingerprint]),[[4,'fp-4'],[5,'fp-5']],code);
}
// Never sent a second time.
const once={
  permission:{first:[403,'FORBIDDEN']},
  'missing record':{first:[404,'NOT_FOUND']},
  'unavailable supervisor':{first:[409,'SUPERVISOR_UNAVAILABLE']},
  'a permission lost before the reread':{asked:[403,'FORBIDDEN']},
  'a record lost before the reread':{asked:[404,'NOT_FOUND']},
  'a supervisor lost before the reread':{cand:trainee('s1'),asked:[409,'SUPERVISOR_UNAVAILABLE']},
  'a new Must fix problem':{next:blocked('MIN_REST')},
  'another Must fix problem under a reason':{cand:blocked('UNAVAILABLE'),next:blocked('UNAVAILABLE','MIN_REST'),reason:'Leave cover'},
  'a Must fix problem no reason admits':{cand:blocked('UNAVAILABLE'),next:{...blocked('UNAVAILABLE'),override_allowed:false},reason:'Leave cover'},
  'a person who no longer qualifies':{next:null},
  'a removed session':{fresh:null},
  'a closed session':{fresh:{...session,closed:true}},
  'a locked session':{fresh:{...session,locked:true}},
  'a submitted rota':{status:'submitted'},
  'a place someone took':{fresh:{...session,participants:[on('a9','p9')]}},
  'the person already there':{fresh:{...session,participants:[on('a1','p1')]}},
  'a changed replacement':{shift:{...session,participants:[on('a2','p2')]},fresh:{...session,participants:[on('a3','p2')]},replace:'a2'},
  'another supervisor':{cand:trainee('s1'),next:trainee('s2')},
  'no supervisor any more':{cand:trainee('s1'),next:free},
};
for(const [name,options] of Object.entries(once)){
  const {error,sent}=await attempt(options);
  assert.ok(error?.message,name);assert.equal(sent.length,1,name);
  if(!name.includes('permission')){
    assert.doesNotMatch(error.message,/PRIVATE/,name);
    assert.doesNotMatch(JSON.stringify(error.details??null),/PRIVATE/,name);
  }
}
// The second save is the last, whatever it answers.
for(const second of [[409,'STALE_REVISION'],[409,'STALE_INPUTS'],[404,'NOT_FOUND'],[409,'SUPERVISOR_UNAVAILABLE']]){
  const {error,sent}=await attempt({second});
  assert.equal(sent.length,2,second[1]);assert.doesNotMatch(error.message+JSON.stringify(error.details??null),/PRIVATE/,second[1]);
}
assert.equal((await attempt({second:[403,'FORBIDDEN']})).sent.length,2);
""")
