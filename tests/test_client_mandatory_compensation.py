"""Only an explicit authorised edit may replace or remove contractual terms."""
from .test_client_read_recovery import run


def test_duty_version_preserves_omissions_and_unrecognised_or_restricted_terms(client_modules):
    run(client_modules, r"""
const {catalogueForm}=await mod('forms.js');
const admin=['admin','coordinator'],stored={date_set_id:'dates',participation:'supervisor',overtime_rate_bps:12345};
ctx.catalogues.date_sets=[{id:'dates',name:'Holidays',active:true,entries:[{}]}];
let posted;
globalThis.fetch=async(path,o)=>{
  if(o?.body&&String(path).startsWith('/api/commands'))posted=JSON.parse(o.body);
  return json({record:{id:'t1',revision:8},impacts:[],views:[],items:[],proposals:[]});
};
for(const [roles,terms,editable] of [
  [['programme_lead'],stored,false], [['coordinator'],stored,false], [['credentialer'],undefined,false],
  [admin,{...stored,future_limit:3},false], [admin,{...stored,date_set_id:'missing'},false],
  [admin,{...stored,participation:'unknown'},false], [admin,stored,true], [admin,undefined,true],
]){
  ctx.me.roles=roles;
  posted=null;
  const {dialog}=catalogueForm(ctx,'assignment_types',{id:'t1',revision:7,name:'Day duty',starts_on:'2026-01-01',active:true,
    definition:{purpose:'staffed',requirements:[],mandatory_compensation:terms}});
  await settle();
  const form=dialog.querySelector('form');
  assert.equal(!!named(form,'Total rate in basis points'),editable);
  if(!editable){
    assert.equal(named(form,'Clear mandatory compensation'),undefined);
    assert.doesNotMatch(dialog.textContent,/123\.45%/);
  }
  if(roles!==admin)assert.doesNotMatch(dialog.textContent,/mandatory compensation/i);
  change(named(form,'Name'),'Renamed duty');
  form.dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));
  await until(()=>posted);
  assert.equal(posted.kind,'catalogue.update');
  assert.equal(posted.expected_revision,7);
  assert.equal(posted.payload.value.name,'Renamed duty');
  assert.equal('mandatory_compensation' in posted.payload.value.definition,false);
}
""")


def test_contract_fields_use_exact_bounded_integers_and_explicit_choices(client_modules):
    run(client_modules, r"""
const {compensationFields,compensationSummary}=await mod('mandatory_compensation.js');
const {COMPENSATION_RATE_BPS_LIMITS:limits}=await mod('generated.js');
ctx.me.roles=['admin','coordinator'];
ctx.catalogues.date_sets=[{id:'a',name:'Holidays',active:true,entries:[{}]},
  {id:'b',name:'Retired',active:false,entries:[{}]},{id:'c',name:'Empty',active:true,entries:[]}];
let eligible=true;
const {wrap,read}=compensationFields(ctx,undefined,()=>eligible);
const toggle=named(wrap,'Set mandatory compensation'),rate=named(wrap,'Total rate in basis points');
const dates=named(wrap,'Date set'),role=named(wrap,'Participation role');
assert.deepEqual(read(),{});
toggle.checked=true;change(toggle,'on');
assert.deepEqual(dates.options.map(o=>o.value),['','a']);
assert.throws(read,/Check/);
change(dates,'a');change(role,'staff');
for(const bad of ['', '0','-1','1.02','1e3','1.00000000000000001',String(limits.max+1)]){
  change(rate,bad);assert.throws(read,/Check/);
}
for(const [bps,percent] of [[1,'0.01'],[10000,'100.00'],[10001,'100.01'],[2147483647,'21474836.47']]){
  change(rate,String(bps));
  const value=read().mandatory_compensation;
  assert.deepEqual(value,{date_set_id:'a',participation:'staff',overtime_rate_bps:bps});
  const unit=bps===1?'basis point':'basis points';
  assert.equal(compensationSummary(value,()=> 'Holidays'),
    'Holidays · Staff member · '+bps+' '+unit+' · '+percent+'% of ordinary pay, including base pay');
}
change(dates,'b');assert.throws(read,/Check/);
change(dates,'a');
eligible=false;assert.throws(read,/Check/);
eligible=true;
const edit=compensationFields(ctx,read().mandatory_compensation,()=>eligible);
change(named(edit.wrap,'Total rate in basis points'),'13707');
assert.equal(edit.read().mandatory_compensation.overtime_rate_bps,13707);
named(edit.wrap,'Clear mandatory compensation').checked=true;
assert.deepEqual(edit.read(),{mandatory_compensation:null});
ctx.me.roles=['coordinator'];
assert.deepEqual(edit.read(),{});
""")
