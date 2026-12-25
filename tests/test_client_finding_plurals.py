"""Finding and blocker count summaries use singular phrasing for 1 and plural for 0 and 2+."""
import json
import subprocess

from tests.test_client_form_answers import FORM_DOM


def _run_node(client_modules, body):
    script = (
        FORM_DOM
        + r"""
globalThis.window=Object.assign(new EventTarget(),{
  setTimeout,clearTimeout,innerHeight:900,innerWidth:1440,scrollY:0,
  matchMedia:()=>({matches:false,addEventListener(){}}),
});
globalThis.matchMedia=globalThis.window.matchMedia;
globalThis.Element=N;
globalThis.HTMLAnchorElement=class extends N{};
globalThis.cancelAnimationFrame=clearTimeout;
globalThis.ResizeObserver=class{observe(){}unobserve(){}disconnect(){}};
N.prototype.getClientRects=function(){return this.isConnected?[{}]:[];};
const baseMatches=N.prototype.matches;
N.prototype.matches=function(s){return s.split(',').some(p=>{p=p.trim();
  if(/^h[1-6]$/.test(p))return this.tagName===p.toUpperCase();
  return baseMatches.call(this,p);});};
N.prototype.replaceWith=function(...ns){if(!this.parentElement)return;this.before(...ns);this.remove();};
Object.defineProperty(N.prototype,'placeholder',{get(){return this.attrs.placeholder||'';},set(v){this.attrs.placeholder=String(v);}});
"""
        + body.replace('FINDINGS_URL', json.dumps((client_modules / 'findings.js').as_uri()))
        .replace('DRAFT_IMPACT_URL', json.dumps((client_modules / 'draft_impact.js').as_uri()))
        .replace('PLANNER_TOOLS_URL', json.dumps((client_modules / 'planner_tools.js').as_uri()))
        .replace('STAFFING_URL', json.dumps((client_modules / 'staffing.js').as_uri()))
    )
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def test_mandatory_finding_helpers_singular_and_plural(client_modules):
    got = _run_node(
        client_modules,
        r"""
const {mandatoryFindingsRemain}=await import(FINDINGS_URL);
const {draftImpactSummary}=await import(DRAFT_IMPACT_URL);
const {candidateFindingsHeading}=await import(STAFFING_URL);
const counts={added:0,removed:0,changed:1};
console.log(JSON.stringify({
  remain:[0,1,2].map(n=>mandatoryFindingsRemain(n)),
  draft:[0,1,2].map(n=>draftImpactSummary(counts,n,true)),
  bulk:[0,1,2].map(n=>draftImpactSummary(counts,n,false)),
  candidate:[
    candidateFindingsHeading(0,0),
    candidateFindingsHeading(1,1),
    candidateFindingsHeading(2,2),
    candidateFindingsHeading(1,2),
    candidateFindingsHeading(2,1),
  ],
  failures,
}));
process.exit(0);
""",
    )
    assert got['failures'] == [], got
    assert got['remain'] == [
        '0 mandatory findings remain',
        '1 mandatory finding remains',
        '2 mandatory findings remain',
    ]
    assert got['draft'] == [
        'Not saved yet: review what this changes, then Save. 0 added, 0 removed, 1 changed; 0 mandatory findings remain.',
        'Not saved yet: review what this changes, then Save. 0 added, 0 removed, 1 changed; 1 mandatory finding remains.',
        'Not saved yet: review what this changes, then Save. 0 added, 0 removed, 1 changed; 2 mandatory findings remain.',
    ]
    assert got['bulk'] == [
        'Not saved yet. 0 added, 0 removed, 1 changed. 0 mandatory findings remain.',
        'Not saved yet. 0 added, 0 removed, 1 changed. 1 mandatory finding remains.',
        'Not saved yet. 0 added, 0 removed, 1 changed. 2 mandatory findings remain.',
    ]
    assert got['candidate'] == [
        '0 person-specific blockers · 0 mandatory findings remain with this person',
        '1 person-specific blocker · 1 mandatory finding remains with this person',
        '2 person-specific blockers · 2 mandatory findings remain with this person',
        '1 person-specific blocker · 2 mandatory findings remain with this person',
        '2 person-specific blockers · 1 mandatory finding remains with this person',
    ]


def test_draft_impact_and_bulk_preview_render_singular_mandatory_finding(client_modules):
    got = _run_node(
        client_modules,
        r"""
const {draftImpact}=await import(DRAFT_IMPACT_URL);
const {bulkImpactDialog}=await import(PLANNER_TOOLS_URL);

let nextErrorCount=0;
globalThis.fetch=path=>{
  if(String(path).includes('/api/planner/preview')){
    return Promise.resolve(json({
      source_fingerprint:'fp-1',
      impact:{counts:{added:0,removed:0,changed:1},changes:[]},
      validation:{valid:nextErrorCount===0,error_count:nextErrorCount,warning_count:0,findings:[]},
    }));
  }
  return Promise.resolve(json({}));
};

const testCtx={
  me:{organisation:{timezone:'UTC',week_start:6}},
  catalogues:{people:[],locations:[],services:[],assignment_types:[],memberships:[],categories:[]},
  refresh:async()=>{},
};
const data={
  workspace:{id:'w-1',revision:3,status:'draft',starts_on:'2026-10-04',ends_on:'2026-10-11'},
  shifts:[],
};

const draftNotes=[];
for(const count of [0,1,2]){
  nextErrorCount=count;
  const form=document.createElement('form');
  body.append(form);
  draftImpact(form,testCtx,()=>({kind:'shift.update',expected_revision:3,payload:{workspace_id:'w-1'}}));
  const calcBtn=form.querySelectorAll('button').find(b=>b.textContent.trim()==='Calculate draft impact');
  calcBtn.click();
  await settle();
  const notes=form.querySelectorAll('.notice').map(n=>n.textContent.trim());
  draftNotes.push(notes.at(-1)||'');
  form.remove();
}

const bulkNotes=[];
const bulkDescriptions=[];
for(const [ids,count] of [[['s-1'],0],[['s-1'],1],[['s-1','s-2'],2]]){
  nextErrorCount=count;
  bulkImpactDialog(testCtx,data,ids,'lock',()=>{});
  const dialog=body.querySelector('dialog');
  bulkDescriptions.push(dialog.querySelector('p')?.textContent?.trim()||'');
  const reason=dialog.querySelector('textarea');
  reason.value='Synthetic bulk change reason';
  const calcBtn=dialog.querySelectorAll('button').find(b=>b.textContent.trim()==='Calculate impact');
  calcBtn.click();
  await settle();
  const notices=dialog.querySelectorAll('.notice').map(n=>n.textContent.trim());
  bulkNotes.push(notices.find(t=>t.startsWith('Not saved yet.'))||'');
  dialog.remove();
}

console.log(JSON.stringify({draftNotes,bulkDescriptions,bulkNotes,failures}));
process.exit(0);
""",
    )
    assert got['failures'] == [], got
    assert got['draftNotes'] == [
        'Not saved yet: review what this changes, then Save. 0 added, 0 removed, 1 changed; 0 mandatory findings remain.',
        'Not saved yet: review what this changes, then Save. 0 added, 0 removed, 1 changed; 1 mandatory finding remains.',
        'Not saved yet: review what this changes, then Save. 0 added, 0 removed, 1 changed; 2 mandatory findings remain.',
    ]
    assert got['bulkDescriptions'] == [
        'Review the complete impact on 1 selected session before saving. This is a draft change, never publication.',
        'Review the complete impact on 1 selected session before saving. This is a draft change, never publication.',
        'Review the complete impact on 2 selected sessions before saving. This is a draft change, never publication.',
    ]
    assert got['bulkNotes'] == [
        'Not saved yet. 0 added, 0 removed, 1 changed. 0 mandatory findings remain.',
        'Not saved yet. 0 added, 0 removed, 1 changed. 1 mandatory finding remains.',
        'Not saved yet. 0 added, 0 removed, 1 changed. 2 mandatory findings remain.',
    ]


def test_staffing_options_render_singular_and_plural_finding_counts(client_modules):
    got = _run_node(
        client_modules,
        r"""
const {staffingDialog}=await import(STAFFING_URL);

let responsePayload=null;
globalThis.fetch=path=>{
  if(String(path).includes('/api/planner/staffing-suggestions'))return Promise.resolve(json(responsePayload));
  if(String(path).includes('/api/time/resolve'))return Promise.resolve(json({utc:'2026-10-04T08:00:00Z'}));
  return Promise.resolve(json({}));
};

const testCtx={
  me:{organisation:{timezone:'UTC',week_start:6}},
  catalogues:{
    people:[
      {id:'p-1',display_name:'Staff A'},
      {id:'p-2',display_name:'Staff B'},
      {id:'p-3',display_name:'Staff C'},
    ],
    locations:[{id:'l-1',name:'Unit 1'}],
    services:[{id:'sv-1',name:'Clinic'}],
    assignment_types:[],memberships:[],categories:[],
  },
  refresh:async()=>{},
};
const shift={
  id:'s-1',workspace_id:'w-1',assignment_type_id:'t-1',location_id:'l-1',service_ids:['sv-1'],
  start:'2026-10-04T08:00:00Z',end:'2026-10-04T12:00:00Z',
  type_snapshot:{name:'Clinic duty',definition:{requirements:[{minimum:1}]}},
  participants:[],
};
const data={
  workspace:{id:'w-1',revision:2,status:'draft',starts_on:'2026-10-04',ends_on:'2026-10-11'},
  shifts:[shift],
};

document.getElementById||=()=>null;  // what announce() asks the page for
const runs=[];
for(const baseline of [0,1,2]){
  responsePayload={
    total:3,
    has_more:false,
    baseline_mandatory_findings:baseline,
    basis:'Checked against current validator.',
    slot:{start:'2026-10-04T08:00:00Z',end:'2026-10-04T12:00:00Z',participation:'staff',overtime:false,segments:[]},
    candidates:[
      {person_id:'p-1',display_name:'Staff A',person_blockers:0,mandatory_findings_remaining:0,findings:[],findings_partial:false,findings_total:0},
      {person_id:'p-2',display_name:'Staff B',person_blockers:1,mandatory_findings_remaining:1,findings:[{severity:'error',person_id:'p-2',message:'Rest conflict'}],findings_partial:false,findings_total:1},
      {person_id:'p-3',display_name:'Staff C',person_blockers:2,mandatory_findings_remaining:2,findings:[{severity:'error',person_id:'p-3',message:'Limit reached'}],findings_partial:false,findings_total:2},
    ],
  };
  staffingDialog(testCtx,data,shift);
  const panel=document.querySelector('.dock-panel');
  const calcBtn=panel.querySelectorAll('button').find(b=>b.textContent.trim()==='Calculate staffing options');
  calcBtn.click();
  await settle();
  const notes=panel.querySelectorAll('.notice').map(n=>n.textContent.trim());
  const headings=panel.querySelectorAll('.candidate-details').map(s=>s.querySelector('h4')?.textContent?.trim()||'');
  runs.push({summaryNote:notes[0]||'',headings});
  panel.remove();
}

console.log(JSON.stringify({runs,failures}));
process.exit(0);
""",
    )
    assert got['failures'] == [], got
    assert [r['summaryNote'] for r in got['runs']] == [
        '3 of 3 matching people checked. The original draft has 0 mandatory findings. No changes saved.',
        '3 of 3 matching people checked. The original draft has 1 mandatory finding. No changes saved.',
        '3 of 3 matching people checked. The original draft has 2 mandatory findings. No changes saved.',
    ]
    assert got['runs'][0]['headings'] == [
        '0 person-specific blockers · 0 mandatory findings remain with this person',
        '1 person-specific blocker · 1 mandatory finding remains with this person',
        '2 person-specific blockers · 2 mandatory findings remain with this person',
    ]
