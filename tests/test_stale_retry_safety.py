"""Stale-draft 409 retry safety guards (#3968): automatic retry saves again ONLY when
everything the planner saw (session, slot, participant/team-lead role, supervision proposal,
and exact finding multiset / preview impact) is unchanged; otherwise it saves nothing and
explains what changed."""

from tests.test_client_read_recovery import run as run_dom


def test_stale_retry_refuses_when_session_details_or_slot_changed(client_modules):
    run_dom(client_modules, r"""
const p=await mod('planner_week.js');

const baseShift={id:'s1',assignment_type_id:'ty1',location_id:'loc1',service_ids:['sv1'],
  start:'2026-10-04T08:00:00Z',end:'2026-10-04T12:00:00Z',attributes:{},
  cancelled:false,closed:false,locked:false,participants:[]};
const w={id:'w1',revision:4,status:'draft',validation:{findings:[]}};
const candidate={person_id:'p1',display_name:'Dr Alpha',status:'ok',findings:[]};
const baseSlot={start:baseShift.start,end:baseShift.end,participation:'staff',overtime:false,segments:[]};
const initialResult={workspace_revision:4,shift_id:'s1',replace_assignment_id:null,
  source_fingerprint:'fp-4',slot:baseSlot,candidates:[candidate]};

const cases=[
  ['time moved',{...baseShift,start:'2026-10-04T09:00:00Z',end:'2026-10-04T13:00:00Z'},baseSlot],
  ['duty type changed',{...baseShift,assignment_type_id:'ty2'},baseSlot],
  ['location changed',{...baseShift,location_id:'loc2'},baseSlot],
  ['services changed',{...baseShift,service_ids:['sv1','sv2']},baseSlot],
  ['slot times changed',baseShift,{...baseSlot,end:'2026-10-04T11:00:00Z'}],
  ['slot overtime changed',baseShift,{...baseSlot,overtime:true}],
  ['slot participation changed',baseShift,{...baseSlot,participation:'trainee'}],
  ['slot segments changed',baseShift,{...baseSlot,segments:[{start:'2026-10-04T08:00:00Z',end:'2026-10-04T10:00:00Z'}]}],
];

for(const [label,freshShift,freshSlot] of cases){
  const commandCalls=[];
  globalThis.fetch=async(path,opts={})=>{
    const url=String(path);
    if(url.startsWith('/api/workers/status'))return json({available:false});
    if(url==='/api/workspaces/w1?view=compact')return json({workspace:{...w,revision:5}});
    if(url.startsWith('/api/workspaces/w1/parts?part=shifts'))return json({revision:5,items:[freshShift],has_more:false,limit:100});
    if(url.startsWith('/api/planner/fill-options'))
      return json({...initialResult,workspace_revision:5,source_fingerprint:'fp-5',slot:freshSlot,candidates:[candidate]});
    if(url==='/api/commands'){
      commandCalls.push(JSON.parse(opts.body));
      return new Response(JSON.stringify({error:{code:'STALE_REVISION',message:'Draft changed'}}),
        {status:409,headers:{'content-type':'application/json'}});
    }
    throw new Error('Unexpected fetch: '+url);
  };
  await assert.rejects(()=>p.assignCandidate(w,baseShift,candidate,initialResult),
    err=>err instanceof p.ReconcileRefusal&&/changed while you were working/i.test(err.message),
    `must refuse auto-retry when ${label}`);
  assert.equal(commandCalls.length,1,`must not retry save when ${label}`);
}
""")


def test_stale_retry_refuses_on_different_or_additional_finding_with_same_code_and_rule_id(client_modules):
    run_dom(client_modules, r"""
const p=await mod('planner_week.js');

const shift={id:'s1',assignment_type_id:'ty1',location_id:'loc1',service_ids:['sv1'],
  start:'2026-10-04T08:00:00Z',end:'2026-10-04T12:00:00Z',attributes:{},
  cancelled:false,closed:false,locked:false,participants:[]};
const w={id:'w1',revision:4,status:'draft',validation:{findings:[]}};
const slot={start:shift.start,end:shift.end,participation:'staff',overtime:false,segments:[]};

const leaveA={code:'UNAVAILABLE',severity:'error',rule_id:null,availability_id:'av1',
  start:'2026-10-04T08:00:00Z',end:'2026-10-04T12:00:00Z',message:'Away',detail:{kind:'leave'}};
const leaveB={code:'UNAVAILABLE',severity:'error',rule_id:null,availability_id:'av2',
  start:'2026-10-04T09:00:00Z',end:'2026-10-04T12:00:00Z',message:'Away',detail:{kind:'protected_time'}};
const warnA={code:'MAX_HOURS',severity:'warning',rule_id:'r-hours',shift_id:'s1',person_id:'p1',
  message:'Weekly hours high',detail:{hours:40,limit:38}};
const warnB={code:'MAX_HOURS',severity:'warning',rule_id:'r-hours',shift_id:'s1',person_id:'p1',
  message:'Weekly hours high',detail:{hours:52,limit:38}};
const overlapA={code:'TIME_OVERLAP',severity:'warning',rule_id:'r-ov',shift_id:'s1',person_id:'p1',
  detail:{other_shift_id:'s2'}};
const overlapB={code:'TIME_OVERLAP',severity:'warning',rule_id:'r-ov',shift_id:'s1',person_id:'p1',
  detail:{other_shift_id:'s3'}};

const cases=[
  ['different UNAVAILABLE with same code and rule_id',
    {person_id:'p1',display_name:'Dr Alpha',status:'blocked',override_allowed:true,findings:[leaveA]},
    {person_id:'p1',display_name:'Dr Alpha',status:'blocked',override_allowed:true,findings:[leaveB]},
    'Reviewed leave cover'],
  ['second additional UNAVAILABLE with same code and rule_id',
    {person_id:'p1',display_name:'Dr Alpha',status:'blocked',override_allowed:true,findings:[leaveA]},
    {person_id:'p1',display_name:'Dr Alpha',status:'blocked',override_allowed:true,findings:[leaveA,leaveB]},
    'Reviewed leave cover'],
  ['duplicate identical UNAVAILABLE count 1 -> 2',
    {person_id:'p1',display_name:'Dr Alpha',status:'blocked',override_allowed:true,findings:[leaveA]},
    {person_id:'p1',display_name:'Dr Alpha',status:'blocked',override_allowed:true,findings:[leaveA,{...leaveA}]},
    'Reviewed leave cover'],
  ['different warning detail with same code and rule_id',
    {person_id:'p1',display_name:'Dr Alpha',status:'warn',findings:[warnA]},
    {person_id:'p1',display_name:'Dr Alpha',status:'warn',findings:[warnB]},
    ''],
  ['additional warning with same code and rule_id',
    {person_id:'p1',display_name:'Dr Alpha',status:'warn',findings:[overlapA]},
    {person_id:'p1',display_name:'Dr Alpha',status:'warn',findings:[overlapA,overlapB]},
    ''],
];

for(const [label,origCand,freshCand,reason] of cases){
  const verdict=p.checkCandidateStillAdmissible(origCand,freshCand,reason);
  assert.equal(verdict.ok,false,`checkCandidateStillAdmissible must refuse ${label}`);

  const initialResult={workspace_revision:4,shift_id:'s1',replace_assignment_id:null,
    source_fingerprint:'fp-4',slot,candidates:[origCand]};
  const commandCalls=[];
  globalThis.fetch=async(path,opts={})=>{
    const url=String(path);
    if(url.startsWith('/api/workers/status'))return json({available:false});
    if(url==='/api/workspaces/w1?view=compact')return json({workspace:{...w,revision:5}});
    if(url.startsWith('/api/workspaces/w1/parts?part=shifts'))return json({revision:5,items:[shift],has_more:false,limit:100});
    if(url.startsWith('/api/planner/fill-options'))
      return json({...initialResult,workspace_revision:5,source_fingerprint:'fp-5',candidates:[freshCand]});
    if(url==='/api/commands'){
      commandCalls.push(JSON.parse(opts.body));
      return new Response(JSON.stringify({error:{code:'STALE_PREVIEW',message:'Inputs changed'}}),
        {status:409,headers:{'content-type':'application/json'}});
    }
    throw new Error('Unexpected fetch: '+url);
  };
  await assert.rejects(()=>p.assignCandidate(w,shift,origCand,initialResult,reason),
    err=>err instanceof p.ReconcileRefusal,
    `assignCandidate must refuse auto-retry on ${label}`);
  assert.equal(commandCalls.length,1,`must not retry save on ${label}`);
}
""")


def test_stale_retry_refuses_when_supervisor_proposal_appears_or_disappears(client_modules):
    run_dom(client_modules, r"""
const p=await mod('planner_week.js');

const shift={id:'s1',assignment_type_id:'ty1',location_id:'loc1',service_ids:['sv1'],
  start:'2026-10-04T08:00:00Z',end:'2026-10-04T12:00:00Z',attributes:{},
  cancelled:false,closed:false,locked:false,participants:[]};
const w={id:'w1',revision:4,status:'draft',validation:{findings:[]}};
const slot={start:shift.start,end:shift.end,participation:'staff',overtime:false,segments:[]};
const proposal={person_id:'p1',supervisor_person_id:'sup1',start:shift.start,end:shift.end,
  participation:'trainee',overtime:false,team_lead:false,fixed:false,segments:[]};
const planWithProposal={required:true,choices:[{person_id:'sup1',display_name:'Dr Sup'}],proposal};

const cases=[
  ['proposal appeared where none existed',
    {person_id:'p1',display_name:'Dr Alpha',status:'ok',findings:[]},
    {person_id:'p1',display_name:'Dr Alpha',status:'ok',findings:[],supervision:planWithProposal}],
  ['proposal disappeared (supervision removed)',
    {person_id:'p1',display_name:'Dr Alpha',status:'ok',findings:[],supervision:planWithProposal},
    {person_id:'p1',display_name:'Dr Alpha',status:'ok',findings:[]}],
  ['proposal disappeared (choices only)',
    {person_id:'p1',display_name:'Dr Alpha',status:'ok',findings:[],supervision:planWithProposal},
    {person_id:'p1',display_name:'Dr Alpha',status:'ok',findings:[],supervision:{required:true,choices:[{person_id:'sup1',display_name:'Dr Sup'}],proposal:null}}],
];

for(const [label,origCand,freshCand] of cases){
  const verdict=p.checkCandidateStillAdmissible(origCand,freshCand);
  assert.equal(verdict.ok,false,`checkCandidateStillAdmissible must refuse when ${label}`);

  const initialResult={workspace_revision:4,shift_id:'s1',replace_assignment_id:null,
    source_fingerprint:'fp-4',slot,candidates:[origCand]};
  const commandCalls=[];
  globalThis.fetch=async(path,opts={})=>{
    const url=String(path);
    if(url.startsWith('/api/workers/status'))return json({available:false});
    if(url==='/api/workspaces/w1?view=compact')return json({workspace:{...w,revision:5}});
    if(url.startsWith('/api/workspaces/w1/parts?part=shifts'))return json({revision:5,items:[shift],has_more:false,limit:100});
    if(url.startsWith('/api/planner/fill-options'))
      return json({...initialResult,workspace_revision:5,source_fingerprint:'fp-5',candidates:[freshCand]});
    if(url==='/api/commands'){
      commandCalls.push(JSON.parse(opts.body));
      return new Response(JSON.stringify({error:{code:'STALE_INPUTS',message:'Inputs changed'}}),
        {status:409,headers:{'content-type':'application/json'}});
    }
    throw new Error('Unexpected fetch: '+url);
  };
  await assert.rejects(()=>p.assignCandidate(w,shift,origCand,initialResult),
    err=>err instanceof p.ReconcileRefusal&&/supervis/i.test(err.message),
    `assignCandidate must refuse when ${label}`);
  assert.equal(commandCalls.length,1,`must not retry save when ${label}`);
}
""")


def test_stale_retry_refuses_when_same_supervisor_proposal_fields_change(client_modules):
    run_dom(client_modules, r"""
const p=await mod('planner_week.js');

const shift={id:'s1',assignment_type_id:'ty1',location_id:'loc1',service_ids:['sv1'],
  start:'2026-10-04T08:00:00Z',end:'2026-10-04T12:00:00Z',attributes:{},
  cancelled:false,closed:false,locked:false,participants:[]};
const w={id:'w1',revision:4,status:'draft',validation:{findings:[]}};
const slot={start:shift.start,end:shift.end,participation:'staff',overtime:false,segments:[]};
const baseProposal={person_id:'p1',supervisor_person_id:'sup1',start:shift.start,end:shift.end,
  participation:'trainee',overtime:false,team_lead:false,fixed:false,segments:[]};
const origCand={person_id:'p1',display_name:'Dr Alpha',status:'ok',findings:[],
  supervision:{required:true,choices:[{person_id:'sup1',display_name:'Dr Sup'}],proposal:baseProposal}};
const initialResult={workspace_revision:4,shift_id:'s1',replace_assignment_id:null,
  source_fingerprint:'fp-4',slot,candidates:[origCand]};

const mutations=[
  ['end time changed',{...baseProposal,end:'2026-10-04T11:00:00Z'}],
  ['segments changed',{...baseProposal,segments:[{start:'2026-10-04T08:00:00Z',end:'2026-10-04T10:00:00Z'}]}],
  ['overtime changed',{...baseProposal,overtime:true}],
  ['participation changed',{...baseProposal,participation:'staff'}],
  ['team_lead changed',{...baseProposal,team_lead:true}],
  ['fixed changed',{...baseProposal,fixed:true}],
];

for(const [label,changedProposal] of mutations){
  const freshCand={...origCand,supervision:{...origCand.supervision,proposal:changedProposal}};
  const verdict=p.checkCandidateStillAdmissible(origCand,freshCand);
  assert.equal(verdict.ok,false,`checkCandidateStillAdmissible must refuse when ${label}`);

  const commandCalls=[];
  globalThis.fetch=async(path,opts={})=>{
    const url=String(path);
    if(url.startsWith('/api/workers/status'))return json({available:false});
    if(url==='/api/workspaces/w1?view=compact')return json({workspace:{...w,revision:5}});
    if(url.startsWith('/api/workspaces/w1/parts?part=shifts'))return json({revision:5,items:[shift],has_more:false,limit:100});
    if(url.startsWith('/api/planner/fill-options'))
      return json({...initialResult,workspace_revision:5,source_fingerprint:'fp-5',candidates:[freshCand]});
    if(url==='/api/commands'){
      commandCalls.push(JSON.parse(opts.body));
      return new Response(JSON.stringify({error:{code:'STALE_REVISION',message:'Draft changed'}}),
        {status:409,headers:{'content-type':'application/json'}});
    }
    throw new Error('Unexpected fetch: '+url);
  };
  await assert.rejects(()=>p.assignCandidate(w,shift,origCand,initialResult),
    err=>err instanceof p.ReconcileRefusal&&/supervision proposal/i.test(err.message),
    `assignCandidate must refuse when ${label}`);
  assert.equal(commandCalls.length,1,`must not retry save when ${label}`);
}
""")


def test_stale_retry_refuses_when_team_lead_role_changes(client_modules):
    run_dom(client_modules, r"""
const p=await mod('planner_week.js');

const shift={id:'s1',assignment_type_id:'ty1',location_id:'loc1',service_ids:['sv1'],
  start:'2026-10-04T08:00:00Z',end:'2026-10-04T12:00:00Z',attributes:{},
  cancelled:false,closed:false,locked:false,participants:[]};
const slot={start:shift.start,end:shift.end,participation:'staff',overtime:false,segments:[]};
const leader={person_id:'p1',display_name:'Dr Lead',can_lead:true,status:'ok',findings:[]};
const leadGap={code:'LEAD_GAP',shift_id:'s1',detail:{required:1,available:0}};
const initialResult={workspace_revision:4,shift_id:'s1',replace_assignment_id:null,
  source_fingerprint:'fp-4',slot,candidates:[leader]};

// Case A: initially joins as team_lead:true (LEAD_GAP present), fresh compact workspace has NO LEAD_GAP -> team_lead would flip to false.
{
  const wWithGap={id:'w1',revision:4,status:'draft',validation:{findings:[leadGap]}};
  const commandCalls=[];
  globalThis.fetch=async(path,opts={})=>{
    const url=String(path);
    if(url.startsWith('/api/workers/status'))return json({available:false});
    // Realistic compact response (CHECK_SUMMARY omits validation.findings)
    if(url==='/api/workspaces/w1?view=compact')return json({workspace:{id:'w1',revision:5,status:'draft',validation:{valid:true,error_count:0}}});
    if(url.startsWith('/api/workspaces/w1/parts?part=shifts'))return json({revision:5,items:[shift],has_more:false,limit:100});
    if(url.startsWith('/api/workspaces/w1/parts?part=validation'))return json({revision:5,items:[],has_more:false,limit:100});
    if(url.startsWith('/api/planner/fill-options'))
      return json({...initialResult,workspace_revision:5,source_fingerprint:'fp-5',candidates:[leader]});
    if(url==='/api/commands'){
      commandCalls.push(JSON.parse(opts.body));
      return new Response(JSON.stringify({error:{code:'STALE_REVISION',message:'Draft changed'}}),
        {status:409,headers:{'content-type':'application/json'}});
    }
    throw new Error('Unexpected fetch: '+url);
  };
  await assert.rejects(()=>p.assignCandidate(wWithGap,shift,leader,initialResult),
    err=>err instanceof p.ReconcileRefusal&&/team lead role/i.test(err.message));
  assert.equal(commandCalls.length,1,'must not retry when team_lead would flip true -> false');
}

// Case B: initially joins as team_lead:false (no LEAD_GAP), fresh validation now has LEAD_GAP -> team_lead would flip to true.
{
  const wNoGap={id:'w1',revision:4,status:'draft',validation:{findings:[]}};
  const commandCalls=[];
  globalThis.fetch=async(path,opts={})=>{
    const url=String(path);
    if(url.startsWith('/api/workers/status'))return json({available:false});
    if(url==='/api/workspaces/w1?view=compact')return json({workspace:{id:'w1',revision:5,status:'draft',validation:{valid:false,error_count:1}}});
    if(url.startsWith('/api/workspaces/w1/parts?part=shifts'))return json({revision:5,items:[shift],has_more:false,limit:100});
    if(url.startsWith('/api/workspaces/w1/parts?part=validation'))return json({revision:5,items:[leadGap],has_more:false,limit:100});
    if(url.startsWith('/api/planner/fill-options'))
      return json({...initialResult,workspace_revision:5,source_fingerprint:'fp-5',candidates:[leader]});
    if(url==='/api/commands'){
      commandCalls.push(JSON.parse(opts.body));
      return new Response(JSON.stringify({error:{code:'STALE_REVISION',message:'Draft changed'}}),
        {status:409,headers:{'content-type':'application/json'}});
    }
    throw new Error('Unexpected fetch: '+url);
  };
  await assert.rejects(()=>p.assignCandidate(wNoGap,shift,leader,initialResult),
    err=>err instanceof p.ReconcileRefusal&&/team lead role/i.test(err.message));
  assert.equal(commandCalls.length,1,'must not retry when team_lead would flip false -> true');
}

// Case C (positive control): LEAD_GAP still present via compact + parts?part=validation -> retries once keeping team_lead:true.
{
  const wWithGap={id:'w1',revision:4,status:'draft',validation:{findings:[leadGap]}};
  const commandCalls=[];
  globalThis.fetch=async(path,opts={})=>{
    const url=String(path);
    if(url.startsWith('/api/workers/status'))return json({available:false});
    if(url==='/api/workspaces/w1?view=compact')return json({workspace:{id:'w1',revision:5,status:'draft',validation:{valid:false,error_count:1}}});
    if(url.startsWith('/api/workspaces/w1/parts?part=shifts'))return json({revision:5,items:[shift],has_more:false,limit:100});
    if(url.startsWith('/api/workspaces/w1/parts?part=validation'))return json({revision:5,items:[leadGap],has_more:false,limit:100});
    if(url.startsWith('/api/planner/fill-options'))
      return json({...initialResult,workspace_revision:5,source_fingerprint:'fp-5',candidates:[leader]});
    if(url==='/api/commands'){
      const body=JSON.parse(opts.body);commandCalls.push(body);
      if(body.expected_revision===4){
        return new Response(JSON.stringify({error:{code:'STALE_REVISION',message:'Draft changed'}}),
          {status:409,headers:{'content-type':'application/json'}});
      }
      return json({workspace:{id:'w1',revision:6,status:'draft'},validation:{error_count:0,findings:[]},shifts:[shift],removed_shift_ids:[]});
    }
    throw new Error('Unexpected fetch: '+url);
  };
  const saved=await p.assignCandidate(wWithGap,shift,leader,initialResult);
  assert.equal(saved.revision,6);
  assert.equal(commandCalls.length,2);
  assert.equal(commandCalls[1].payload.participants[0].team_lead,true);
}
""")


def test_stale_draft_impact_refuses_when_preview_finding_changes_with_same_error_count(client_modules):
    run_dom(client_modules, r"""
const {draftImpact}=await mod('draft_impact.js');
const {ownErrors}=await mod('api.js');

const shift={id:'s1',assignment_type_id:'ty1',location_id:'loc1',service_ids:['sv1'],
  start:'2026-10-04T08:00:00Z',end:'2026-10-04T12:00:00Z',attributes:{},
  cancelled:false,closed:false,locked:false,participants:[]};
const w={id:'w1',revision:4,status:'draft',validation:{findings:[]}};
ctx.catalogues.locations=[{id:'loc1',name:'Clinic A'}];
ctx.catalogues.people=[{id:'p1',display_name:'Dr Alpha'}];

const findingOverlapA={severity:'error',code:'TIME_OVERLAP',rule_id:'r1',shift_id:'s1',person_id:'p1',
  start:'2026-10-04T08:00:00Z',end:'2026-10-04T12:00:00Z',message:'Overlaps morning session',detail:{other_shift_id:'s2'}};
const findingMinRest={severity:'error',code:'MIN_REST',rule_id:'r2',shift_id:'s1',person_id:'p1',
  start:'2026-10-04T08:00:00Z',end:'2026-10-04T12:00:00Z',message:'Rest gap too short',detail:{gap_hours:4}};
const findingOverlapB={severity:'error',code:'TIME_OVERLAP',rule_id:'r1',shift_id:'s1',person_id:'p1',
  start:'2026-10-04T08:00:00Z',end:'2026-10-04T12:00:00Z',message:'Overlaps afternoon session',detail:{other_shift_id:'s9'}};
const findingWarn={severity:'warning',code:'MAX_HOURS',rule_id:'r-h',shift_id:'s1',person_id:'p1',
  message:'Weekly hours above target',detail:{hours:44}};

async function runPreviewThenSave(cmd,firstPreview,secondPreview){
  let refreshed=0;
  const localCtx={...ctx,refresh:async()=>{refreshed++;}};
  const form=document.createElement('form');main.append(form);
  form.checkValidity=form.reportValidity=()=>true;
  let previewCalls=0;
  const commandCalls=[];
  globalThis.fetch=async(path,opts={})=>{
    const url=String(path);
    if(url==='/api/workspaces/w1?view=compact')return json({workspace:{...w,revision:5}});
    if(url==='/api/planner/preview'){
      previewCalls++;
      return json(previewCalls===1?firstPreview:secondPreview);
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
  const save=draftImpact(form,localCtx,()=>cmd);
  // Click "Calculate draft impact" so the planner sees the initial preview.
  const calcBtn=[...form.querySelectorAll('button')].find(b=>/Calculate draft impact/i.test(b.textContent||''));
  assert.ok(calcBtn);
  const calculated=new Promise(resolve=>form.addEventListener('impact-calculated',()=>resolve(true),{once:true}));
  calcBtn.click();
  await calculated;
  let err=null,reply=null;
  try{reply=await ownErrors(save);}catch(e){err=e;}
  await settle();
  return {err,reply,commandCalls,refreshed,noticeText:form.textContent||''};
}

// 1. Exchange (draft.swap): error_count stayed 1 -> 1, but error changed from TIME_OVERLAP to MIN_REST.
{
  const swapCmd={kind:'draft.swap',expected_revision:4,payload:{workspace_id:'w1',from_shift_id:'s1',to_shift_id:'s2',reason:'Swap'}};
  const res=await runPreviewThenSave(
    swapCmd,
    {source_fingerprint:'fp-4',impact:{counts:{added:0,removed:0,changed:2},changes:[]},validation:{valid:false,error_count:1,findings:[findingOverlapA]}},
    {source_fingerprint:'fp-5',impact:{counts:{added:0,removed:0,changed:2},changes:[]},validation:{valid:false,error_count:1,findings:[findingMinRest]}},
  );
  assert.ok(res.err instanceof Error,'must refuse auto-retry when error changed with same error_count');
  assert.equal(res.commandCalls.length,1,'must not retry save');
  assert.equal(res.refreshed,1,'must refresh draft state');
  assert.match(res.noticeText,/no longer matches what you reviewed/i);
}

// 2. Copy (shift.copy): error_count stayed 1 -> 1, same code and rule_id, different detail/other_shift_id.
{
  const copyCmd={kind:'shift.copy',expected_revision:4,payload:{workspace_id:'w1',shift_ids:['s1'],offset_days:7,reason:'Copy'}};
  const res=await runPreviewThenSave(
    copyCmd,
    {source_fingerprint:'fp-4',impact:{counts:{added:1,removed:0,changed:0},changes:[]},validation:{valid:false,error_count:1,findings:[findingOverlapA]}},
    {source_fingerprint:'fp-5',impact:{counts:{added:1,removed:0,changed:0},changes:[]},validation:{valid:false,error_count:1,findings:[findingOverlapB]}},
  );
  assert.ok(res.err instanceof Error,'must refuse when same code/rule_id finding points to another clash');
  assert.equal(res.commandCalls.length,1);
}

// 3. Recurring-session (shift.create): error_count stayed 0 -> 0, but a new warning appeared.
{
  const createCmd={kind:'shift.create',expected_revision:4,payload:{workspace_id:'w1',reason:'Series'}};
  const res=await runPreviewThenSave(
    createCmd,
    {source_fingerprint:'fp-4',impact:{counts:{added:2,removed:0,changed:0},changes:[]},validation:{valid:true,error_count:0,findings:[]}},
    {source_fingerprint:'fp-5',impact:{counts:{added:2,removed:0,changed:0},changes:[]},validation:{valid:true,error_count:0,findings:[findingWarn]}},
  );
  assert.ok(res.err instanceof Error,'must refuse when a new warning appeared');
  assert.equal(res.commandCalls.length,1);
}

// 4. Recurring-session (shift.create): impact counts changed even with 0 errors.
{
  const createCmd={kind:'shift.create',expected_revision:4,payload:{workspace_id:'w1',reason:'Series'}};
  const res=await runPreviewThenSave(
    createCmd,
    {source_fingerprint:'fp-4',impact:{counts:{added:2,removed:0,changed:0},changes:[]},validation:{valid:true,error_count:0,findings:[]}},
    {source_fingerprint:'fp-5',impact:{counts:{added:3,removed:0,changed:0},changes:[]},validation:{valid:true,error_count:0,findings:[]}},
  );
  assert.ok(res.err instanceof Error,'must refuse when preview impact counts changed');
  assert.equal(res.commandCalls.length,1);
}

// 5. Direct save without preview (seen=false): fresh preview has a warning -> refuses auto-retry.
{
  const form=document.createElement('form');main.append(form);
  form.checkValidity=form.reportValidity=()=>true;
  const commandCalls=[];
  globalThis.fetch=async(path,opts={})=>{
    const url=String(path);
    if(url==='/api/workspaces/w1?view=compact')return json({workspace:{...w,revision:5}});
    if(url==='/api/planner/preview')
      return json({source_fingerprint:'fp-5',impact:{counts:{added:1,removed:0,changed:0},changes:[]},validation:{valid:true,error_count:0,findings:[findingWarn]}});
    if(url==='/api/commands'){
      commandCalls.push(JSON.parse(opts.body));
      return new Response(JSON.stringify({error:{code:'STALE_REVISION',message:'Draft changed'}}),
        {status:409,headers:{'content-type':'application/json'}});
    }
    throw new Error('Unexpected fetch: '+url);
  };
  const save=draftImpact(form,ctx,()=>({kind:'shift.copy',expected_revision:4,payload:{workspace_id:'w1',shift_ids:['s1'],offset_days:7,reason:'Copy'}}));
  await assert.rejects(()=>ownErrors(save));
  assert.equal(commandCalls.length,1,'must not retry direct save when fresh preview has warnings');
}

// 6. Positive control: identical finding and impact on fresh revision 5 retries cleanly once.
{
  const swapCmd={kind:'draft.swap',expected_revision:4,payload:{workspace_id:'w1',from_shift_id:'s1',to_shift_id:'s2',reason:'Swap'}};
  const res=await runPreviewThenSave(
    swapCmd,
    {source_fingerprint:'fp-4',impact:{counts:{added:0,removed:0,changed:2},changes:[]},validation:{valid:false,error_count:1,findings:[findingOverlapA]}},
    {source_fingerprint:'fp-5',impact:{counts:{added:0,removed:0,changed:2},changes:[]},validation:{valid:false,error_count:1,findings:[findingOverlapA]}},
  );
  assert.equal(res.err,null);
  assert.equal(res.reply.workspace.revision,6);
  assert.deepEqual(res.commandCalls.map(c=>[c.expected_revision,c.expected_fingerprint]),[[4,'fp-4'],[5,'fp-5']]);
}
""")
