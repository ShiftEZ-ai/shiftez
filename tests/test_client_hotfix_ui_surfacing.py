"""Client unit tests for PR D Web UI surfacing (supervision metrics & tie-break,
solver rationale, closure provenance & policy reconcile trigger, readiness & diagnostic metadata)."""
from pathlib import Path

from tests.test_client_read_recovery import run as run_dom


ROOT = Path(__file__).resolve().parents[1]


def test_session_summary_surfaces_supervision_metrics_and_named_shortfalls(client_modules):
    run_dom(client_modules, r"""
const p=await mod('planner_week.js');
const testCtx={
  me:{organisation:{timezone:'UTC'}},
  catalogues:{people:[],categories:[],locations:[],services:[],assignment_types:[]},
  navigate:()=>{},
};
const names={sup1:'Dr. Dana Supervisor',sup2:'Dr. Omar Lead',tr1:'Dr. Lina Trainee'};
const shift={
  id:'s1',assignment_type_id:'ty1',location_id:'loc1',service_ids:['sv1'],
  start:'2026-10-04T08:00:00Z',end:'2026-10-04T12:00:00Z',
  cancelled:false,closed:false,locked:false,attributes:{},
  type_snapshot:{name:'Morning Clinic',definition:{fields:[]}},
  supervisor_count:2,trainee_count:3,pairing_credit:2,
  supervisor_shortfalls:[{person_id:'sup1',display_name:'Dr. Dana Supervisor',shortfall:1}],
  participants:[{id:'a1',person_id:'sup1',participation:'supervisor'},{id:'a2',person_id:'tr1',participation:'trainee'}],
};
const validation={
  coverage:[{shift_id:'s1',required:2,available_eligible:2,places_open:0,status:'covered',supervisor_count:2,trainee_count:3,pairing_credit:2}],
  findings:[{
    code:'SCOPED_COVERAGE_GAP',severity:'error',shift_id:'s1',message:'Supervisor shortfall',
    detail:{supervisor_shortfalls:{sup2:2}},
  }],
};
const box=p.sessionSummary(testCtx,shift,{validation,name:id=>names[id]||id,refresh:()=>{}});
const row=box.querySelector('.wk-supervision-summary');
assert.ok(row,'expected supervision summary row in sessionSummary');
assert.match(row.textContent,/Supervisors: 2 · Trainees: 3 · Paired: 2/);
assert.match(row.textContent,/Shortfalls:/);
assert.match(row.textContent,/Dr\. Dana Supervisor \(1 short\)/);
assert.match(row.textContent,/Dr\. Omar Lead \(2 short\)/);
const bdis=[...row.querySelectorAll('bdi')].map(n=>n.textContent);
assert.deepEqual(bdis,['Dr. Dana Supervisor','Dr. Omar Lead']);

// Zero supervision counts and no shortfalls -> no supervision summary row rendered.
const plainShift={...shift,supervisor_count:0,trainee_count:0,pairing_credit:0,supervisor_shortfalls:undefined};
const plainBox=p.sessionSummary(testCtx,plainShift,{validation:{coverage:[],findings:[]},name:id=>names[id]||id,refresh:()=>{}});
assert.equal(plainBox.querySelector('.wk-supervision-summary'),null);
""")


def test_supervision_spread_tiebreak_setup_and_wiring(client_modules):
    run_dom(client_modules, r"""
const s=await mod('autoschedule_setup.js');
const mem=new Map();
globalThis.localStorage={getItem:k=>mem.has(k)?mem.get(k):null,setItem:(k,v)=>{mem.set(k,String(v));},removeItem:k=>{mem.delete(k);}};
assert.deepEqual(s.parseSetup({supervisionSpreadTiebreak:false}),{supervisionSpreadTiebreak:false});
assert.deepEqual(s.parseSetup({supervisionSpreadTiebreak:true}),{supervisionSpreadTiebreak:true});
assert.deepEqual(s.parseSetup({supervisionSpreadTiebreak:'yes'}),{});
s.keepSetup('u1','d1','w1',{supervisionSpreadTiebreak:false});
assert.equal(s.storedSetup('u1','d1','w1').supervisionSpreadTiebreak,false);
""")
    app_src = (ROOT / 'apps/web/src/app.ts').read_text(encoding='utf-8')
    assert "check('Balance trainees across supervisors',tiebreakOn())" in app_src
    assert 'defaults.supervision_spread_tiebreak??true' in app_src
    assert 'supervision_spread_tiebreak:tiebreakOn()' in app_src
    assert 'tiebreakOn()!==tiebreakByDefault' in app_src


def test_solver_rationale_renders_priority_lead_and_rotation_decisions(client_modules):
    run_dom(client_modules, r"""
const r=await mod('autoschedule_result.js');
assert.equal(r.solverRationale({result:{summary:{}}}),null);
assert.equal(r.solverRationale({result:{summary:{skipped_priority_services:[],lead_decisions:[],rotation_decisions:[]}}}),null);

const job={
  result:{
    summary:{
      skipped_priority_services:[{
        shift_id:'s1',start:'2026-10-04T08:00:00Z',end:'2026-10-04T12:00:00Z',
        service_names:['Acute Care'],assignment_type_name:'Clinic',priority_tier:1,
        required:1,assigned:0,open:1,
        reasons:[{code:'UNAVAILABLE',category:'leave',message:'All eligible clinicians away',count:2}],
        message:'Priority tier 1 (Acute Care) skipped with 1 of 1 open: All eligible clinicians away (2).',
      }],
      lead_decisions:[{
        shift_id:'s2',start:'2026-10-05T08:00:00Z',end:'2026-10-05T16:00:00Z',
        assignment_type_name:'On-call',
        selected:[{person_id:'p1',display_name:'Dr. Sara Senior',matched_tier_label:'Senior Consultant',reason:'highest_tier',message:'Selected from top seniority tier'}],
        skipped:[{person_id:'p2',display_name:'Dr. Amir Junior',matched_tier_label:'Registrar',reasons:[{code:'LEAD_ORDER',message:'Higher seniority tier present'}]}],
      }],
      rotation_decisions:[{
        shift_id:'s3',day:'2026-10-06',start:'2026-10-06T08:00:00Z',end:'2026-10-06T16:00:00Z',
        rule_name:'Weekend rotation',assignment_type_name:'Ward',
        selected:[{person_id:'p3',display_name:'Dr. Maya Rested',message:'Fewest prior turns (0)'}],
        skipped:[{person_id:'p4',display_name:'Dr. Noah Recent',reasons:[{code:'CONSECUTIVE_REPEAT',message:'Worked immediately preceding turn'}]}],
      }],
    },
  },
};
const el=r.solverRationale(job,{zone:'UTC'});
assert.ok(el,'expected details element for non-empty rationale');
assert.equal(el.tagName,'DETAILS');
assert.equal(el.querySelector('summary').textContent,'Placement & rotation decisions');
const txt=el.textContent;
assert.match(txt,/Higher-priority services skipped/);
assert.match(txt,/Acute Care/);
assert.match(txt,/All eligible clinicians away/);
assert.match(txt,/Lead decisions/);
assert.match(txt,/Dr\. Sara Senior/);
assert.match(txt,/Higher seniority tier present/);
assert.match(txt,/Rotation decisions/);
assert.match(txt,/Weekend rotation/);
assert.match(txt,/Dr\. Maya Rested/);
assert.match(txt,/Worked immediately preceding turn/);
const bdis=[...el.querySelectorAll('bdi')].map(n=>n.textContent);
assert.deepEqual(bdis,['Dr. Sara Senior','Dr. Amir Junior','Dr. Maya Rested','Dr. Noah Recent']);
""")


def test_solver_rationale_renders_supervision_spread_explanations_truthfully_under_strict_csp(client_modules):
    run_dom(client_modules, r"""
const r=await mod('autoschedule_result.js');
assert.equal(r.solverRationale({result:{summary:{},supervision_spread_explanations:[]}}),null);

const names={supA:'Dr. Dana Supervisor',supB:'Dr. Omar Supervisor'};
const job={
  result:{
    summary:{},
    supervision_spread_explanations:[
      {
        shift_id:'s1',assignment_type_name:'Morning Clinic',
        start:'2026-10-04T08:00:00Z',end:'2026-10-04T12:00:00Z',
        scope:'session',session_mode:'multi_supervisor',
        status:'unavailable',reason_code:'eligibility_mismatch',proven:true,
        actual:{supA:2,supB:0},
        blockers:[{code:'SUPERVISION_RANK_LIMIT',category:'eligibility',person_id:'supB',
                   message:'Supervisor eligibility rules restrict which trainees this supervisor may take.'}],
        message:'A more even supervision pairing was unavailable under the proven priorities because supervisor eligibility limits restricted which trainees could be paired.',
      },
      {
        shift_id:'s2',start:'2026-10-05T08:00:00Z',scope:'calendar_week',session_mode:'mixed',
        status:'search_ended_early',reason_code:'search_plateau',proven:false,
        actual:{supA:3,supB:1},blockers:[],
        message:'Search stopped on a plateau before proving whether a more even supervision pairing was available.',
      },
      {
        shift_id:'s3',assignment_type_name:'Afternoon Clinic',start:'2026-10-06T13:00:00Z',
        scope:'session',status:'not_configured',reason_code:'tiebreak_not_configured',proven:false,
        actual:{supA:2,supB:0},blockers:[],message:'',
      },
    ],
  },
};
const el=r.solverRationale(job,{zone:'UTC',name:(kind,id)=>kind==='people'?(names[id]||id):''});
assert.ok(el,'expected details element for supervision spread explanations');
const section=[...el.querySelectorAll('section')].find(s=>s.getAttribute('aria-label')==='Supervision pairing explanations');
assert.ok(section,'expected Supervision pairing explanations section');
const txt=section.textContent;
assert.match(txt,/Morning Clinic/);
assert.match(txt,/supervisor eligibility limits restricted/);
assert.match(txt,/Pairings:/);
assert.match(txt,/Dr\. Dana Supervisor: 2/);
assert.match(txt,/Dr\. Omar Supervisor: 0/);
assert.match(txt,/Blockers:/);
assert.match(txt,/Search stopped on a plateau before proving/);
assert.match(txt,/The supervision spread tie-break was not run\./);
assert.doesNotMatch(txt,/proven optimal/i);
// Strict CSP: zero inline styles anywhere in rendered DOM.
const walk=node=>[node,...(node.children||[]).flatMap(walk)];
assert.equal(walk(section).filter(n=>n.getAttribute?.('style')).length,0);
const bdis=[...section.querySelectorAll('bdi')].map(n=>n.textContent);
assert.ok(bdis.includes('Dr. Dana Supervisor')&&bdis.includes('Dr. Omar Supervisor'));

// Omitted count renders cleanly when capped at MAX_SUPERVISION_SPREAD_EXPLANATIONS.
const capped=r.solverRationale({
  result:{
    summary:{},
    supervision_spread_explanations:job.result.supervision_spread_explanations,
    supervision_spread_explanations_omitted:750,
  },
},{zone:'UTC',name:(kind,id)=>kind==='people'?(names[id]||id):''});
const cappedSec=[...capped.querySelectorAll('section')].find(s=>s.getAttribute('aria-label')==='Supervision pairing explanations');
assert.match(cappedSec.textContent,/Showing 3 most uneven; 750 more not shown\./);
assert.equal(walk(cappedSec).filter(n=>n.getAttribute?.('style')).length,0);

// Unavailable notice renders cleanly under strict CSP even when list is empty.
const unavail=r.solverRationale({
  result:{
    summary:{},
    supervision_spread_explanations:[],
    supervision_spread_explanations_unavailable:true,
  },
},{zone:'UTC'});
assert.ok(unavail,'expected details element when supervision spread explanations are unavailable');
const unavailSec=[...unavail.querySelectorAll('section')].find(s=>s.getAttribute('aria-label')==='Supervision pairing explanations');
assert.ok(unavailSec,'expected unavailable Supervision pairing explanations section');
assert.match(unavailSec.textContent,/Supervision pairing explanations are unavailable for this run\./);
assert.equal(walk(unavailSec).filter(n=>n.getAttribute?.('style')).length,0);
""")


def test_closure_provenance_and_reconcile_policy_button(client_modules):
    run_dom(client_modules, r"""
const logic=await mod('planner_logic.js');
const closedShift={
  cancelled:true,
  cancellation_reason:'Closed by absence policy',
  auto_closed:true,
  closure_source_absences:[
    {person_id:'p1',source_kind:'availability',codes:['UNAVAILABLE'],starts_at:'2026-10-04T00:00:00Z',ends_at:'2026-10-05T00:00:00Z',private_reason:'SECRET MEDICAL NOTE'},
    {person_id:'p2',source_kind:'availability',codes:['UNAVAILABLE'],starts_at:'2026-10-04T00:00:00Z',ends_at:'2026-10-05T00:00:00Z',note:'PRIVATE DETAIL'},
    {person_id:'p3',source_kind:'rotation',codes:['EXTERNAL_ROTATION'],starts_at:'2026-10-04T00:00:00Z',ends_at:'2026-10-05T00:00:00Z'},
  ],
};
const txt=logic.closureText(closedShift,id=>id);
assert.match(txt,/Closed automatically by absence policy/);
assert.match(txt,/2 absences, 1 rotation/);
assert.doesNotMatch(txt,/SECRET MEDICAL NOTE/);
assert.doesNotMatch(txt,/PRIVATE DETAIL/);

// Closure proposal panel shows Apply policy closures only for draft + auto_close_eligible and POSTs reconcile-closures.
const cp=await mod('closure_proposal.js');
const posts=[];
let refreshed=0;
globalThis.fetch=async(path,opts={})=>{
  const url=String(path);
  if(url.startsWith('/api/workspaces/w1/closure-proposal')){
    return json({
      ends_on:'2026-10-10',
      sessions:[{
        shift_id:'s1',start:'2026-10-04T08:00:00Z',end:'2026-10-04T12:00:00Z',
        service_ids:['sv1'],assignment_type_id:'ty1',location_id:'loc1',
        away:[{person_id:'p1',code:'UNAVAILABLE',fully_unavailable:true}],
        required_by:[],selected:true,closure_allowed:true,auto_close_eligible:true,
        closure_policy_name:'Clinic auto-closure',
      }],
    });
  }
  if(url.startsWith('/api/workspaces/w1/reconcile-closures')){
    posts.push({url,method:opts.method||'GET'});
    return json({ok:true,closed_count:1});
  }
  throw new Error('Unexpected fetch: '+url);
};
const testCtx={
  me:{organisation:{timezone:'UTC'}},
  catalogues:{people:[{id:'p1',display_name:'Dr. Alex'}],services:[{id:'sv1',name:'Clinic A'}],assignment_types:[{id:'ty1',name:'Session'}],locations:[{id:'loc1',name:'Room 1'}]},
  refresh:async()=>{refreshed++;},
};
cp.closureProposalPanel(testCtx,{id:'w1',revision:7,status:'draft',starts_on:'2026-10-04',ends_on:'2026-10-10'},()=>null);
await settle();
const panel=document.body;
const reconcileBtn=[...panel.querySelectorAll('button')].find(b=>b.textContent==='Apply policy closures');
assert.ok(reconcileBtn,'expected Apply policy closures button on draft with auto_close_eligible session');
reconcileBtn.click();
await settle();
assert.equal(posts.length,1);
assert.equal(posts[0].method,'POST');
assert.match(posts[0].url,/\/api\/workspaces\/w1\/reconcile-closures\?/);
assert.match(posts[0].url,/expected_revision=7/);
assert.equal(refreshed,1);

// Published workspace must NOT show Apply policy closures even if rows include auto_close_eligible.
document.body.replaceChildren();
cp.closureProposalPanel(testCtx,{id:'w1',revision:7,status:'published',starts_on:'2026-10-04',ends_on:'2026-10-10'},()=>null);
await settle();
assert.equal([...document.body.querySelectorAll('button')].find(b=>b.textContent==='Apply policy closures'),undefined);
""")


def test_readiness_fix_list_and_candidate_diagnostics_metadata(client_modules):
    run_dom(client_modules, r"""
// 1. Readiness region surfaces failure_class badge, roleLabel-formatted owner_roles, and remediation_path
//    for both candidate_pool_issues and assigned groups.
const pc=await mod('planning_context.js');
globalThis.fetch=async(path)=>{
  if(String(path).endsWith('/readiness')){
    return json({
      checked:true,sessions:4,shortfalls:[],
      candidate_pool_issues:[{
        code:'ELIGIBILITY_MISSING',people:2,service_id:'sv1',assignment_type_id:'ty1',
        failure_class:'data',evidence_state:'unknown',owner_roles:['credentialer','admin'],
        remediation_path:'Grant clinic eligibility in People',
      }],
      groups:[{
        code:'RANK_NOT_ALLOWED',people:1,service_id:'sv1',assignment_type_id:'ty1',
        start:'2026-10-04T08:00:00Z',end:'2026-10-04T12:00:00Z',
        failure_class:'configuration',evidence_state:'confirmed_ineligible',owner_roles:['coordinator','programme_lead'],
        remediation_path:'Review permitted ranks on the duty type',
      }],
    });
  }
  throw new Error('Unexpected fetch: '+path);
};
const names={services:{sv1:'Cardiology'},assignment_types:{ty1:'Morning'}};
const reg=pc.readinessRegion({
  workspace:'w1',
  input:()=>({expected_fingerprint:'fp1',session_ids:['s1']}),
  name:(k,id)=>names[k]?.[id]||id,
  zone:'UTC',
});
reg.root.querySelector('button').click();
await settle();
const badges=[...reg.root.querySelectorAll('.readiness-failure-class')].map(b=>b.textContent);
assert.deepEqual(badges,['Data','Configuration']);
const rtxt=reg.root.textContent;
assert.match(rtxt,/Clinical eligibility missing · Not recorded/);
assert.match(rtxt,/Rank not permitted · Ruled out/);
assert.match(rtxt,/Owner: Credentialer, Admin/);
assert.match(rtxt,/Grant clinic eligibility in People/);
assert.match(rtxt,/Owner: Coordinator, Programme lead/);
assert.match(rtxt,/Review permitted ranks on the duty type/);

// 2. Fix list evidence surfaces rule_version and remediation_type tags inside .fix-detail without altering heading.
const fl=await mod('fix_list.js');
const cause={
  id:'c1',level:'must',kind:'max_hours',sentence:'Weekly hours above limit',detail_line:'1 session affected',
  safety:false,new:false,action:{kind:'open_line',scope:{}},rule_lines:[],who:[],
  evidence:[{
    code:'MAX_HOURS',person_name:'Dr. Lee',rule_name:'Max weekly hours',
    rule_version:3,remediation_type:'configuration',explanation:'Exceeded weekly cap',
  }],
};
const row=fl.fixRow(cause,{});
const meta=[...row.querySelectorAll('.fix-evidence-meta .tag')].map(t=>t.textContent);
assert.deepEqual(meta,['v3','Configuration']);

// 3. Planner candidateList surfaces rule_version and remediation_type tags on warn and blocked findings.
const pw=await mod('planner_week.js');
const list=document.createElement('div');
const search=document.createElement('input');
pw.candidateList({
  result:{
    candidates:[
      {
        person_id:'p1',display_name:'Dr. Warned',status:'warn',override_allowed:true,
        findings:[{kind:'RULE',code:'MAX_HOURS',message:'Near weekly cap',rule_version:2,remediation_type:'override'}],
      },
      {
        person_id:'p2',display_name:'Dr. Blocked',status:'blocked',override_allowed:true,
        findings:[{kind:'UNAVAILABLE',code:'UNAVAILABLE',message:'On leave',rule_version:5,remediation_type:'data'}],
      },
    ],
  },
  list,search,code:id=>id,replace:false,assign:()=>{},
});
const candMeta=[...list.querySelectorAll('.wk-finding-meta')].map(t=>t.textContent);
assert.deepEqual(candMeta,['v2','Override','v5','Data']);
assert.equal(list.querySelector('.wk-blocked-cause').textContent,'Recorded leave or unavailability at this time.');
""")
