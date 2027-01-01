"""Exercise both swap duty selects and their commands against synthetic replies in Node."""
from tests.test_client_read_recovery import run


def test_swap_duty_lists_resolve_the_viewer_once_per_opening(client_modules):
    run(client_modules, r"""
const {offerFields,counterofferForm}=await mod('governance.js');
const {assignmentLabel}=await mod('swap_actions.js');
ctx.me.organisation={timezone:'America/New_York'};
const recipients=[{id:'other',display_name:'Other'}],sent=[];
globalThis.fetch=async (path,o)=>{
  if(path.startsWith('/api/swaps/options?'))return json({recipients});
  if(path.startsWith('/api/time/resolve?'))return json({instant:'2026-10-10T10:00Z'});
  if(path==='/api/commands'){sent.push(JSON.parse(o.body));return json({});}
  throw Error(path);
};
let viewer='US/Eastern',reads=0,comparisons=0;
// Change the device zone between openings. Keep real ICU for aliases, dates and DST.
Intl.DateTimeFormat=new Proxy(Intl.DateTimeFormat,{
  apply(target,self,args){
    if(args.length)return Reflect.apply(target,self,args);
    reads++;return {resolvedOptions:()=>({timeZone:viewer})};
  },
  construct(target,args){if(Object.keys(args[1]||{}).join()==='timeZone')comparisons++;return Reflect.construct(target,args);}
});
const duty={publication_id:'pub',assignment_id:'one',type:'Clinic',location:'East',start:'2026-11-01T05:30Z',end:'2026-11-01T06:30Z'};
const split={...duty,assignment_id:'two',start:'2026-11-01T03:00Z',end:'2026-11-01T08:00Z',segments:[
  {start:'2026-11-01T03:00Z',end:'2026-11-01T04:00Z'},{start:'2026-11-01T05:30Z',end:'2026-11-01T08:00Z'}]};
function offer(assignments,chosen){
  const form=document.createElement('form');
  reads=comparisons=0;
  const save=offerFields(ctx,form,{assignments,recipients},chosen);
  return {form,save,input:named(form,'Your duty to swap'),counts:[reads,comparisons]};
}
const row={publication_id:'pub',expires_at:'2026-10-15T00:00Z',id:'swap',revision:4};
function counter(assignments){
  reads=comparisons=0;
  counterofferForm(ctx,row,assignments);
  const dialog=document.querySelectorAll('dialog').at(-1);
  return {dialog,input:named(dialog,'Your duty in return'),counts:[reads,comparisons]};
}
const options=input=>input.querySelectorAll('option').map(o=>[o.value,o.textContent,o.disabled]);
const plain='1 Nov 2026 01:30–01:30';
const full=(suffix,location)=>'31 Oct 2026 23:00 – 1 Nov 2026 03:00'+suffix+' · Clinic · '+location+
  ' · presence 31 Oct 2026 23:00 – 1 Nov 2026 00:00'+suffix+'; 1 Nov 2026 01:30–03:00'+suffix+' (gaps remain reserved)';
const empty=offer([]);
assert.equal(empty.input,undefined);
const none=counter([{...duty,publication_id:'other'},{...split,start:'2026-10-14T00:00Z'}]);
assert.deepEqual(options(none.input),[['','Choose…',true]]);
none.dialog.close();

const one=offer([duty]);
assert.equal(one.input.value,'one');
assert.deepEqual(options(one.input),[['one',plain+' · Clinic · East',false]]);
const single=counter([split]);
assert.deepEqual(options(single.input),[['two',full('','East'),false]]);
single.dialog.close();

viewer='UTC';
const suffix=' (America/New_York)';
const many=Array.from({length:200},(_,i)=>({...split,assignment_id:'a'+i,location:'Room '+i}));
const expected=many.map(a=>[a.assignment_id,full(suffix,a.location),false]);
const offered=offer(many,'a199');
assert.equal(offered.input.value,'a199');
assert.deepEqual(options(offered.input),expected);
const returned=counter(many);
assert.equal(returned.input.value,'a0');
assert.deepEqual(options(returned.input),[['','Choose…',true],...expected]);
returned.dialog.close();
reads=comparisons=0;
assert.equal(assignmentLabel(ctx,split),full(suffix,'East'));
viewer='US/Eastern';
assert.equal(assignmentLabel(ctx,split),full('','East'));
const standalone=[reads,comparisons];
const two=counter([{...duty,eligible:false,message:'Unavailable'},split,
  {...duty,assignment_id:'three',eligible:false,start:'2026-12-01T10:00Z',end:'2026-12-01T11:00Z'}]);
assert.equal(two.input.value,'two');
assert.deepEqual(options(two.input),[['one',plain+' · Clinic · East — Unavailable',true],
  ['two',full('','East'),false],['three','1 Dec 2026 05:00–06:00 · Clinic · East',true]]);
ctx.refresh=async()=>{};
const recipient=named(offered.form,'Swap with');
await until(()=>!recipient.disabled);
change(recipient,'other');
await offered.save();
two.dialog.querySelector('form').dispatchEvent(new Event('submit',{cancelable:true}));
await until(()=>sent.length===2);
assert.deepEqual(sent,[
  {kind:'swap.offer',payload:{assignment_id:'a199',publication_id:'pub',kind:'exchange',recipient_person_id:'other',
    expires_at:'2026-10-10T10:00Z',reason:''}},
  {kind:'swap.counteroffer',payload:{assignment_id:'two',reason:''},target_id:'swap',expected_revision:4}
]);
// Each nonempty list reads the viewer once and canonicalizes two zone names, even with 600 spans.
assert.deepEqual({
  emptyOffer:empty.counts,emptyReturn:none.counts,singleOffer:one.counts,singleReturn:single.counts,
  largeOffer:offered.counts,largeReturn:returned.counts,mixedReturn:two.counts,standalone
},{
  emptyOffer:[0,0],emptyReturn:[0,0],singleOffer:[1,2],singleReturn:[1,2],
  largeOffer:[1,2],largeReturn:[1,2],mixedReturn:[1,2],standalone:[2,4]
});
""")
