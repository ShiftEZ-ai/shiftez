"""Classic review of whole duties, with the compiled review windows and synthetic change lists."""
from tests.test_client_review_windows import run

REVIEW = r"""
const {choose,press,type,settle}=P;
const at={start:'2026-10-04T22:00:00Z',end:'2026-10-05T06:00:00Z',type_snapshot:{name:'Night'},location_id:'Ward'};
const seat=id=>({id:'issued-'+id,person_id:id});
const correction=(id,old,actual)=>({id,kind:'replace',correction_kind:'worked_duty',assignment_id:'issued-'+old,
  person_id:actual,records_absence:false});
const row=(changes,before=['A'],after=['B'])=>({before:{...at,participants:before.map(seat)},
  after:{...at,participants:after.map(person_id=>({id:'copy-'+person_id,person_id}))},changes});
const review=async(sessions,items=[])=>{
  const s=W.now({status:'submitted',gaps:[],items});
  s.w.base_publication_id='pub';
  s.data.change_diff={sessions};
  let summary;
  W.governance.approvalDialog(W.ctx,s.data,form=>(summary=W.app.rotaReviewSummary(form,s.data,s.read,'approve')));
  await settle();
  const d=document.querySelector('dialog[open]');
  return {d,approve:W.primary(d),payload:summary.payload,checks:()=>d.querySelectorAll('input[type=checkbox]')};
};
"""


def test_each_actual_worker_is_paired_to_the_issued_seat_and_explicitly_confirmed(client_modules):
    run(client_modules, REVIEW + r"""
const history=row([correction('c1','A','D'),correction('c2','B','C')],['B','A'],['D','C']);
const ordinary={...row([{kind:'replace',assignment_id:'issued-E',records_absence:true,absence_reason:'sick'}],['E'],['F']),worked:true};
const {d,approve,payload,checks}=await review([ordinary,history]);
const past=d.querySelector('[aria-label="What happened"]'),other=d.querySelector('[aria-label="What changes"]');
assert.match(other.textContent,/people E → people F · Absence will be recorded · sick.*Already worked/);
assert.doesNotMatch(other.textContent,/people [ABCD]/);
assert.match(past.textContent,/No absence, pay change or new consent is recorded/);
assert.doesNotMatch(past.textContent,/Already worked|sick/);
const lines=past.querySelectorAll('label');
assert.equal(lines.length,2);
assert.match(lines[0].textContent,/people D covered for people A.*4 Oct 2026 22:00.*5 Oct 2026 06:00.*Night.*Ward/);
assert.match(lines[1].textContent,/people C covered for people B/);
assert.equal(approve.disabled,true);
assert.equal(approve.getAttribute('aria-describedby'),d.querySelector('.decide-count').id);
assert.throws(payload,/Confirm worked duties/);
const [first,second]=checks();
choose(second);
assert.match(d.textContent,/1 of 2/);
assert.equal(approve.disabled,true);
choose(first);
assert.equal(approve.disabled,false);
assert.deepEqual(payload(),{worked_duty_ids:['c1','c2']});
choose(second,false);
assert.equal(approve.disabled,true);
assert.throws(payload,/Confirm worked duties/);
W.closeAll();
const plain=await review([ordinary]);
assert.deepEqual(plain.payload(),{});
assert.equal(plain.approve.disabled,false);
assert.equal(plain.checks().length,0);
""")


def test_unseen_rows_and_incomplete_corrections_cannot_be_approved(client_modules):
    run(client_modules, REVIEW + r"""
const rows=Array.from({length:21},(_,i)=>row([correction('c'+i,'A','B')]));
const {d,approve,payload,checks}=await review(rows);
assert.equal(checks().length,20);
for(const box of checks())choose(box);
assert.equal(approve.disabled,true);
assert.throws(payload,/20 of 21/);
press(W.button(d,'Show all 21'));await settle();
assert.equal(checks().length,21);
assert.equal(checks()[20].checked,false);
choose(checks()[20]);
assert.equal(approve.disabled,false);
assert.deepEqual(payload().worked_duty_ids,rows.map(r=>r.changes[0].id));
W.closeAll();
for(const bad of [correction(null,'A','B'),correction('c','stale','B'),correction('c','A','missing')]){
  const unavailable=await review([row([bad])]);
  assert.match(unavailable.d.textContent,/Reload the rota/);
  assert.equal(unavailable.checks().length,0);
  assert.equal(unavailable.approve.disabled,true);
  assert.throws(unavailable.payload);
  W.closeAll();
}
const repeated=await review([rows[0],rows[0]]);
for(const box of repeated.checks())choose(box);
assert.equal(repeated.approve.disabled,true);
assert.throws(repeated.payload,/Reload the rota/);
""")


def test_adjustments_are_separate_and_rejecting_returns_without_confirming_history(client_modules):
    run(client_modules, REVIEW + r"""
const {d,approve,payload,checks}=await review([row([correction('worked','A','B')])],
  [{id:'adj',kind:'adjustment',reason:'Because',source:{}}]);
press(W.button(d,'Accept all'));
assert.equal(approve.disabled,true);
assert.throws(payload,/Confirm worked duties/);
choose(checks()[0]);
assert.deepEqual(payload(),{worked_duty_ids:['worked'],decisions:[{item_id:'adj',kind:'adjustment',accept:true}]});
press(W.field(d,'reject:adj'));
assert.equal(approve.disabled,true);
type(W.field(d,'why:adj'),'Review the hours');
assert.equal(approve.disabled,false);
assert.equal(approve.textContent,'Return to coordinator');
const returned={decisions:[{item_id:'adj',kind:'adjustment',accept:false,reason:'Review the hours'}]};
assert.deepEqual(payload(),returned);
choose(checks()[0],false);
assert.deepEqual(payload(),returned);
assert.equal(approve.disabled,false);
press(W.field(d,'accept:adj'));
assert.equal(approve.disabled,true);
""")


def test_read_only_history_and_out_of_view_list_use_their_own_duty_evidence(client_modules):
    run(client_modules, REVIEW + r"""
const pc=await W.mod('published_changes.js'),change=correction('c','A','B');
const hooks={zone:'UTC',name:id=>id,place:()=> 'Ward'};
document.documentElement.lang='ar';document.documentElement.dir='rtl';
const diff=pc.changedSessions({sessions:[row([change])]},hooks);
assert.equal(diff.getAttribute('aria-label'),'ما الذي حدث؟');
assert.deepEqual(diff.querySelectorAll('strong bdi').map(b=>b.textContent),['B','A']);
assert.match(diff.querySelector('small bdi[dir=ltr]').textContent,/4 Oct 2026 22:00.*5 Oct 2026 06:00/);
assert.equal(diff.querySelectorAll('input').length,0);
document.documentElement.lang='en';
const staged={...change,shift_id:'shift',status:'draft',sessions:[{...at,before_person_ids:['A','Z'],after_person_ids:['B','Z']}]};
globalThis.fetch=async()=>new Response(JSON.stringify({changes:[staged],workspace:{id:'draft',revision:1}}),
  {headers:{'content-type':'application/json'}});
pc.openChanges('pub',{...hooks,sessions:()=>[],sources:()=>[],redraw:()=>{}});
await settle();
const panel=document.querySelector('.pc-panel');
assert.match(panel.textContent,/What happened.*B covered for A.*4 Oct 2026.*5 Oct 2026.*Ward/);
assert.doesNotMatch(panel.textContent,/outside this view|Not absent/);
assert.ok(panel.querySelector('[aria-label="Undo this change: B covered for A"]'));
""")


def test_stale_confirmation_reloads_without_replaying_the_decision(client_modules):
    run(client_modules, REVIEW + r"""
const {d,checks}=await review([row([correction('worked','A','B')])]);
let refreshed=0;
W.ctx.refresh=async()=>{refreshed++;};
const commands=[];
globalThis.fetch=async(url,init)=>{
  commands.push(JSON.parse(init.body));
  return new Response(JSON.stringify({error:{code:'WORKED_DUTY_REVIEW_REQUIRED',message:'Check who worked again.'}}),
    {status:409,headers:{'content-type':'application/json'}});
};
choose(checks()[0]);
const form=d.querySelector('form'),refused=new Promise(resolve=>form.addEventListener('rota-form-refused',resolve,{once:true}));
form.dispatchEvent(new Event('submit',{cancelable:true}));
await refused;
assert.equal(commands[0].kind,'workspace.approve');
assert.deepEqual(commands[0].payload,{worked_duty_ids:['worked'],note:null,delegation_id:null});
assert.match(d.textContent,/Check who worked again/);
press(W.button(d,'Reload rota'));await settle();
assert.equal(refreshed,1);
assert.equal(commands.length,1);
assert.equal(d.isConnected,false);
const next=await review([row([correction('other','A','B')])]);
assert.equal(next.checks()[0].checked,false);
assert.equal(next.approve.disabled,true);
""")
