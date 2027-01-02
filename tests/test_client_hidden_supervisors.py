"""Exercise the session editor's native supervisor selects through real picker and decision events."""
import json

import pytest

from tests.test_client_read_recovery import run
from tests.test_client_supervisor_options import ACCOUNT, SUPERVISION


EDITOR = SUPERVISION + ACCOUNT + r"""
const {shiftForm}=await mod('forms.js');
ctx.catalogues.assignment_types[0].definition={};
const ids=field=>field.options.map(o=>o.value);
const allIds=['','p1','s1','s2','s3'];
Object.defineProperty(N.prototype,'label',{get(){return this.getAttribute('label')||this.textContent;}});
globalThis.Option=function(label,value){return dom.el('option',{value},label);};
N.prototype.add=function(o){this.append(o);};
let clones=0;
class Fragment extends N {
  constructor(){super('fragment');}
  cloneNode(deep){
    assert.equal(deep,true);
    const copy=new Fragment();
    for(const o of this.children){
      copy.append(dom.el('option',{...o.attrs,value:o.value,disabled:o.disabled},o.textContent));
      clones++;
    }
    return copy;
  }
}
if(fragments){
  document.createDocumentFragment=()=>new Fragment();
  const replace=N.prototype.replaceChildren;
  N.prototype.replaceChildren=function(...nodes){
    replace.call(this,...nodes.flatMap(n=>n instanceof Fragment?n.children:n));
  };
}
const edit=async(seats,typed)=>{
  const shift=session('duty',seats);
  shiftForm(ctx,{workspace,shifts:[shift]},shift,undefined,typed);await settle();
  return document.querySelectorAll('form').at(-1);
};
const fields=(root,name)=>root.querySelectorAll('select').filter(n=>n.getAttribute('name')===name);
const links=form=>fields(form,'Named supervisor'),roles=form=>fields(form,'Participation role');
const moveDay=async(form,day)=>{
  const start=named(form,'Session start');
  picker.setDateValue(start,day+'T08:00');start.dispatchEvent(new Event('change',{bubbles:true}));await settle();
};
"""


@pytest.mark.parametrize('fragments', [True, False])
def test_only_unseen_blank_links_skip_options_and_first_keyboard_pick_reaches_save(client_modules, fragments):
    run(client_modules, f"const fragments={json.dumps(fragments)};" + EDITOR + r"""
// Route the keyboard and assistive click through enhanceSelects' document handlers.
Object.defineProperty(HTMLSelectElement,Symbol.hasInstance,{value:n=>n?.tagName==='SELECT'});
globalThis.HTMLOptionElement=N;
const events=new EventTarget();
document.addEventListener=events.addEventListener.bind(events);
document.removeEventListener=events.removeEventListener.bind(events);
const choose=(field,query,type)=>{
  const event=Object.assign(new Event(type,{cancelable:true}),{key:'ArrowDown'});
  Object.defineProperty(event,'target',{value:field});
  events.dispatchEvent(event);
  const search=field.parentElement.querySelector('.picker-search');
  assert.ok(search);search.value=query;search.dispatchEvent(new Event('input',{bubbles:true}));
  search.dispatchEvent(Object.assign(new Event('keydown',{cancelable:true}),{key:'Enter'}));
};
const form=await edit([seat('p1'),seat('s1','supervisor'),seat('s2','trainee'),{...seat('s3'),supervisor_person_id:'s1'}]);
const [link,other,shown,saved]=links(form);
assert.equal(clones,fragments?24:0,'four participants and two visible supervisor lists');
assert.deepEqual(links(form).map(l=>l.parentElement.hidden),[true,true,false,false]);
assert.deepEqual(links(form).map(ids),[[''],[''],allIds,allIds]);
assert.equal(link.selectedOptions[0].label,'Not specified');
assert.equal(saved.value,'s1');
let changes=0;link.addEventListener('change',()=>changes++);
choose(roles(form)[0],'Trainee','keydown');
assert.equal(links(form)[0],link);assert.ok(!link.parentElement.hidden&&!link.disabled);
assert.deepEqual(ids(link),allIds);assert.equal(changes,0);
assert.equal(clones,fragments?28:0,'only the first reveal needs a list');
choose(link,'Synthetic s2','click');
assert.equal(changes,1);assert.equal(link.value,'s2');assert.equal(link.selectedOptions[0].label,'Synthetic s2');
assert.deepEqual(ids(other),['']);assert.deepEqual(ids(shown),allIds);
submit(form);await issued.promise;
assert.deepEqual(writes[0].payload.participants.map(p=>[p.participation,p.supervisor_person_id]),
  [['trainee','s2'],['supervisor',null],['trainee',null],['staff','s1']]);
assert.deepEqual(options,[]);
""")


def test_added_removed_and_reshown_fields_follow_current_day_after_dropped_and_late_reads(client_modules):
    run(client_modules, 'const fragments=true;' + EDITOR + r"""
const serve=globalThis.fetch,late=hold(),calls=[];
let dropped=true;
globalThis.fetch=async(path,opts)=>{
  if(!path.startsWith('/api/people-picker?'))return serve(path,opts);
  const day=new URLSearchParams(path.split('?')[1]).get('day');calls.push(day);
  if(day==='2026-10-05')return late.promise;
  if(day==='2026-10-06'){
    if(dropped){dropped=false;throw new TypeError('offline');}
    return json({people:[{id:'p1',name:'Synthetic p1'},{id:'new',name:'New member'}],sharing:false,has_more:false});
  }
  return serve(path,opts);
};
const form=await edit([seat('p1')]);
const add=()=>form.querySelectorAll('button').find(b=>b.textContent==='Add participant').click();
add();add();
const [one,two,removed]=links(form),[first,second,third]=roles(form);
assert.equal(clones,12);assert.deepEqual(ids(two),['']);
change(first,'trainee');change(first,'staff');assert.ok(one.parentElement.hidden);
assert.deepEqual(ids(one),allIds);assert.equal(clones,16);
await moveDay(form,'2026-10-05');
form.querySelectorAll('button').filter(b=>b.textContent==='Remove participant').at(-1).click();
assert.ok(!removed.isConnected);
await moveDay(form,'2026-10-06');
assert.ok(one.disabled&&two.disabled);assert.deepEqual(ids(two),['']);
await retry(form,'the people list');
late.send(json({people:[{id:'old',name:'Old member'}],sharing:false,has_more:false}));await settle();
assert.deepEqual(calls,['2026-10-04','2026-10-05','2026-10-06','2026-10-06']);
assert.deepEqual(ids(one),['','new','p1']);assert.deepEqual(ids(two),['']);
assert.equal(clones,22,'two participants plus the previously exposed supervisor');
change(third,'trainee');assert.deepEqual(ids(removed),['']);
change(first,'trainee');assert.equal(clones,22);
change(second,'trainee');assert.deepEqual(ids(two),ids(one));assert.equal(clones,24);
change(named(two.closest('.nested-card'),'Participant'),'new');change(two,'p1');
assert.equal(two.value,'p1');assert.ok(!two.disabled&&!two.parentElement.hidden);
""")


def test_control_masks_hidden_fields_and_never_defers_a_released_decision(client_modules):
    run(client_modules, 'const fragments=true;' + EDITOR + r"""
ctx.catalogues.assignment_types.push({id:'managed',name:'Managed',definition:{supervision:{require_pairing:true}}});
const form=await edit([seat('p1'),seat('s1')]);
const [link,other]=links(form),type=named(form,'Duty type');
assert.deepEqual(ids(link),['']);assert.equal(clones,8);
change(type,'managed');change(roles(form)[0],'trainee');await settle();
assert.deepEqual(ids(link),['','s1']);assert.deepEqual(ids(other),['']);
assert.equal(options.at(-1).trainee_person_id,'p1');assert.ok(!link.disabled);
change(link,'s1');await settle();
change(type,'type');await settle();
assert.equal(link.value,'s1');assert.deepEqual(ids(link),allIds);
assert.ok(other.parentElement.hidden);assert.deepEqual(ids(other),allIds);
account={...ctx.me,roles:['staff']};await adopt();
assert.ok(link.disabled&&other.disabled);
assert.deepEqual(ids(link),['s1']);assert.equal(link.selectedOptions[0].label,'Supervisor selected');
change(roles(form)[1],'trainee');assert.deepEqual(ids(other),['']);
assert.doesNotMatch(link.parentElement.textContent,/Synthetic/);
submit(form);await settle();assert.deepEqual(writes,[]);
""")


def test_restore_keeps_saved_nonmembers_typed_links_and_shared_choices(client_modules):
    run(client_modules, 'const fragments=true;' + EDITOR + r"""
const serve=globalThis.fetch,listing=hold();
let waiting=true;
globalThis.fetch=async(path,opts)=>{
  if(!path.startsWith('/api/people-picker?'))return serve(path,opts);
  if(waiting)await listing.promise;
  const q=new URLSearchParams(path.split('?')[1]).get('q');
  return json({sharing:true,has_more:false,saved_people:{former:'Synthetic former'},
    people:q?[{id:'remote',name:'Synthetic remote',ambiguous:false},{id:'twin',name:'Synthetic remote',ambiguous:true}]
      :people.map(({id,display_name:name})=>({id,name}))});
};
const kept={...seat('p1'),supervisor_person_id:'former'};
const form=await edit([kept,seat('s1')],session('duty',[kept,seat('s1'),{...seat('s2'),id:undefined,supervisor_person_id:'s3'},seat('s3')]));
const [saved,link,typed,hidden]=links(form);
change(roles(form)[1],'trainee');assert.ok(link.disabled&&!link.parentElement.hidden);
waiting=false;listing.send();await settle();
assert.equal(clones,28);
assert.equal(saved.value,'former');assert.equal(saved.selectedOptions[0].label,'Synthetic former');
assert.equal(typed.value,'s3');assert.ok(!typed.parentElement.hidden);
assert.deepEqual(ids(hidden),['']);assert.deepEqual(ids(link),allIds);assert.ok(!link.disabled);
const {lookupFor}=await mod('picker.js');
const result=await lookupFor(link)('Synthetic remote');
assert.deepEqual(result.choices.map(o=>[o.value,o.disabled]),[['remote',false],['twin',true]]);
const remote=new Option(result.choices[0].label,'remote');remote.dataset.searchOnly='';link.add(remote);
link.value='remote';link.dispatchEvent(new Event('input',{bubbles:true}));change(link,'remote');
form.dispatchEvent(new Event('rota-form-restored'));await settle();
await moveDay(form,'2026-10-06');
assert.equal(link.value,'remote');assert.equal(link.selectedOptions[0].label,'Synthetic remote');
assert.equal(saved.value,'former');assert.equal(typed.value,'s3');assert.deepEqual(ids(hidden),['']);
""")
