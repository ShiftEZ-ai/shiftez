"""Recurring sessions are inputs to new rotas only. Exercise the real dialog and command in Node."""
from tests.test_client_read_recovery import run


ROTA = r"""
const {workspaceForm}=await mod('forms.js');
N.prototype.checked=false; // native default for unchecked boxes
const preset={name:'November',starts_on:'2026-11-01',ends_on:'2026-12-01'};
const publication={...preset,id:'published'};
const earlier={id:'old',name:'October',starts_on:'2026-10-01',ends_on:'2026-10-08',revision:3,status:'published'};
const writes=[],suggestion=hold(),previous=[];
let requested=false;
globalThis.fetch=async(path,opts)=>{
  if(path==='/api/commands'){writes.push(JSON.parse(opts.body));return json({workspace:{id:'created'}});}
  if(path.includes('copy_starts_on')){requested=true;return suggestion.promise;}
  if(path.includes('/overlaps'))return json({publications:[],drafts:[]});
  return json({workspaces:path.includes('limit=100')?previous:[],coverage_gaps:[],has_more:false});
};
const submit=form=>form.dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));
const save=async(form,changes)=>{
  submit(form);await until(()=>writes.length);
  assert.deepEqual(writes.splice(0),[{kind:'workspace.create',payload:{...preset,base_publication_id:null,
    context_draft_id:null,urgency:'routine',urgency_reason:'',baseline:{mode:'department'},source_workspace_id:null,
    source_revision:null,copy_people:false,series_ids:[],generate_assignments:false,...changes}}]);
};
const active=n=>Array.from({length:n},(_,i)=>({id:'s'+i,name:'Session '+i,active:true}));
const formNow=()=>document.querySelectorAll('form').at(-1);
"""


def test_amendment_never_reads_series_and_preserves_review(client_modules):
    run(client_modules, ROTA + r"""
const rows=active(500);
let reads=0;
Object.defineProperty(ctx.catalogues,'recurring_series',{get(){reads++;return rows;}});
for(const urgent of [false,true]){
  await workspaceForm(ctx,publication);
  const form=formNow();
  assert.equal(named(form,'Start from'),undefined);
  assert.ok(named(form,'First day').disabled&&named(form,'Last day').disabled);
  const review=named(form,'Review'),reason=form.querySelector('textarea');
  assert.equal(review.value,'routine');
  if(urgent){change(review,'urgent');assert.ok(reason.required);change(reason,'Cover');}
  await save(form,{base_publication_id:publication.id,...(urgent?{urgency:'urgent',urgency_reason:'Cover'}:{})});
}
assert.equal(reads,0);
""")


def test_new_rota_has_all_active_choices_before_switching_setup(client_modules):
    run(client_modules, ROTA + r"""
let reads=0,catalogue;
const sizes=[0,4,7,8,500];
Object.defineProperty(ctx.catalogues,'recurring_series',{get(){reads++;return catalogue;}});
for(const n of sizes){
  const rows=active(n),ids=rows.map(r=>r.id);
  catalogue=[...rows.slice(0,2),{id:'off',name:'Inactive',active:false},...rows.slice(2)];
  await workspaceForm(ctx,undefined,preset);
  const form=formNow(),setup=named(form,'Start from'),option=setup.options.find(o=>o.value==='patterns');
  assert.equal(setup.value,'empty');
  const copy=setup.options.find(o=>o.value==='previous');
  assert.ok(copy.disabled);
  assert.equal(copy.getAttribute('data-hint'),'no rota to copy yet');
  assert.equal(option.disabled,!n);
  assert.equal(option.getAttribute('data-hint'),n?n+' in use':'None set up yet · Configuration');
  const all=named(form,'Use all active recurring sessions');
  assert.ok(all.checked&&all.closest('[hidden]'));
  const choices=n<=7?form.querySelectorAll('fieldset').find(f=>f.getAttribute('name')==='Recurring sessions')
    :form.querySelector('.pick-field');
  assert.ok(choices.hidden);
  const items=choices.querySelectorAll(n<=7?'input':'option');
  assert.deepEqual(items.map(o=>o.value),ids);
  if(!n){await save(form,{});continue;}
  change(setup,'patterns');
  assert.ok(!all.closest('[hidden]')&&choices.hidden);
  if(n===4){
    all.checked=false;all.dispatchEvent(new Event('change'));
    assert.ok(!choices.hidden);
    submit(form);await until(()=>form.textContent.includes('Choose at least one recurring session.'));
    assert.deepEqual(writes,[]);
    items[1].checked=items[3].checked=true;
    await save(form,{series_ids:['s1','s3']});
  }else{
    named(form,'Run auto-schedule after setup').checked=true;
    await save(form,{series_ids:ids,generate_assignments:true});
  }
}
assert.equal(reads,sizes.length);
""")


def test_switch_to_copy_preserves_manual_source_over_late_suggestion(client_modules):
    run(client_modules, ROTA + r"""
ctx.catalogues.recurring_series=active(8);
previous.push(earlier,{...earlier,id:'other',revision:5,ends_on:'2026-10-15'});
await workspaceForm(ctx,undefined,preset);await until(()=>requested);
const form=formNow(),setup=named(form,'Start from');
change(setup,'patterns');change(setup,'previous');
change(named(form,'Previous rota'),earlier.id);
named(form,'Include assigned people').checked=true;
suggestion.send(json({previous_workspace_id:'other'}));await settle();
await save(form,{ends_on:'2026-11-08',source_workspace_id:earlier.id,source_revision:earlier.revision,copy_people:true});
""")
