"""Week People tray patch costs and rendering against the real client modules."""
import json

from .client_clock import RUNNING_CLOCK
from .test_client_schedule_patch import DOM_EXTRA, _run_node
from .test_client_toast_save import FAKE_DOM


def bench(client_modules, scenario):
    return _run_node(FAKE_DOM + DOM_EXTRA + RUNNING_CLOCK + f"""
const {{peopleBench,patchPeopleBench,benchView,choosePlace}}=await import({json.dumps((client_modules / 'wb_bench.js').as_uri())});
""" + r"""
import assert from 'node:assert/strict';
import {getEventListeners} from 'node:events';
N.prototype.scrollTo=function({top}){this.scrollTop=top;};
const setAttr=N.prototype.setAttribute;
N.prototype.setAttribute=function(k,v){setAttr.call(this,k,v);if(k==='data-bench-person')this.dataset.benchPerson=v;};
const view=on=>benchView({on,pos:'bottom',height:40,width:360,sort:'few',group:'none',show:'all',follow:true},
  {leave:false,wishes:false},()=>{});
view('always');
const people=Array.from({length:32},(_,i)=>({id:'p'+i,display_name:'Person '+String(i).padStart(2,'0')}));
const ctx={me:{organisation:{timezone:'UTC'}},permits:()=>false,catalogues:{people,categories:[],memberships:[],services:[]}};
const day='2027-03-01',end='2027-03-02';
const host=(revision,grid=new N('div'))=>{
  const shifts=people.map(({id},i)=>({id:'s'+i,start:day+'T08:00:00Z',end:day+'T12:00:00Z',
    type_snapshot:{name:'Clinic',definition:{}},service_ids:[],assignment_type_id:'t',location_id:'l',
    participants:[{id:'a'+i,person_id:id,participation:'staff'}]}));
  const data={workspace:{id:'w',revision,status:'draft',starts_on:day,ends_on:end,validation_current:true,
    validation:{findings:[],coverage:[],quota_report:{rows:[]}}},shifts,wishes:[]};
  // Count only the bench's rota iterations, separately from resolveQueue's data.shifts and the day lookups in load().
  const rota=shifts.slice(),work={visits:0,days:0};
  rota[Symbol.iterator]=function*(){for(let i=0;i<this.length;i++){work.visits++;yield this[i];}};
  return {ctx,data,days:[day],grid,key:{mark(){}},hooks:{rota,code:p=>p.id,refresh:async()=>{}},work,
    dayOf:s=>{work.days++;return s.start.slice(0,10);},hour:()=>8,time:()=>'08:00'};
};
const mount=h=>{const root=peopleBench(h,0);body.append(root);return root;};
const panel=()=>body.querySelector('.wg-bench'),row=(root,id)=>root.querySelector('[data-bench-person="'+id+'"]');
const snapshot=n=>[n.tagName,n.attrs,n.hidden,n._t,n.kids.map(snapshot)];
const clicks=h=>getEventListeners(h.grid,'click').length;
const reset=h=>{h.work.visits=h.work.days=0;};
""" + scenario)


def test_replacement_before_everyone_draw_and_hidden_auto(client_modules):
    work = bench(client_modules, r"""
const a=host(1),b=host(2),root=peopleBench(a);
body.append(root); // Before the first size observation, there is no Everyone list to patch.
b.data.shifts[0].end=day+'T14:00:00Z';
reset(a);
const fresh=patchPeopleBench(root,b,new Set(['p0']));
const forced=[a.work,b.work].map(w=>({...w}));
assert.notEqual(fresh,root);
assert.equal(panel(),fresh);
reset(b);
assert.deepEqual(snapshot(fresh),snapshot(peopleBench({...b,grid:new N('div')},0)));
const reference={...b.work};
const listeners=[clicks(a),clicks(b)];
fresh.remove();
assert.equal(patchPeopleBench(fresh,a,new Set()),null);
assert.equal(clicks(b),0);

view('auto');
const c=host(3),d=host(4,c.grid),hidden=mount(c);
d.data.shifts[0].end=day+'T15:00:00Z';
reset(c);
assert.equal(hidden.hidden,true);
assert.equal(patchPeopleBench(hidden,d,new Set(['p0'])),hidden);
const auto=[c.work,d.work].map(w=>({...w}));
const find=hidden.querySelector('.wg-find');
find.value='Person 00';find.dispatchEvent(new Event('input'));
assert.equal(row(hidden,'p0').querySelector('.wg-load').textContent,'1 · 7 h');
console.log(JSON.stringify({forced,reference,auto,listeners}));
""")
    assert work['reference']['visits'] == 64
    assert work['forced'] == [{'visits': 0, 'days': 0}, work['reference']]
    assert work['auto'] == [{'visits': 0, 'days': 0}, {'visits': 32, 'days': 0}]
    assert work['listeners'] == [0, 1]


def test_everyone_quota_virtual_tail_and_away_changes(client_modules):
    assert bench(client_modules, r"""
const a=host(1),b=host(2,a.grid),root=mount(a),untouched=row(root,'p1'),old=row(root,'p0');
b.data.workspace.validation.quota_report.rows.push({person_id:'p0',metric:'duties',comparison:'maximum',
  starts_on:day,ends_on:end,amount:3,actual:1});
assert.equal(patchPeopleBench(root,b,new Set(['p0'])),root);
assert.equal(row(root,'p1'),untouched);
assert.notEqual(row(root,'p0'),old);
assert.ok(row(root,'p0').querySelector('.pg-bar'));
assert.deepEqual(snapshot(root),snapshot(peopleBench({...b,grid:new N('div')},0)));

// A second duty pushes the first person past the virtual boundary. Re-sort inside the same shell.
const c=host(3,a.grid);
c.data.shifts[1].participants.push({id:'added',person_id:'p0'});
assert.equal(patchPeopleBench(root,c,new Set(['p0'])),root);
assert.equal(row(root,'p0'),null);
assert.ok(row(root,'p24'));
assert.deepEqual(snapshot(root),snapshot(peopleBench({...c,grid:new N('div')},0)));

const scroll=root.querySelector('.wg-pscroll');
scroll.scrollTop=45;scroll.dispatchEvent(new Event('scroll'));
root.querySelector('.wg-grip').focus();
const d=host(4);
d.data.shifts[0].absence_reports=[{person_id:'p0'}];
const changed=patchPeopleBench(root,d,new Set(['p0']));
assert.notEqual(changed,root);
assert.equal(changed.querySelector('.wg-pscroll').scrollTop,45);
assert.equal(document.activeElement,changed.querySelector('.wg-grip'));
assert.match(changed.textContent,/Away but on duty/);
assert.deepEqual(snapshot(changed),snapshot(peopleBench({...d,grid:new N('div')},45)));
const e=host(5,d.grid);
e.data.shifts[0].absence_reports=[{person_id:'p0'}];
reset(d);
const stillAway=patchPeopleBench(changed,e,new Set(['p0']));
assert.notEqual(stillAway,changed);
assert.deepEqual(snapshot(stillAway),snapshot(changed));
assert.deepEqual([d.work.visits,e.work.visits],[32,64]);
console.log(JSON.stringify([clicks(a),clicks(d)]));
""") == [0, 1]


def test_assignment_commit_while_busy_then_done(client_modules):
    work = bench(client_modules, r"""
const initial=host(1),a=host(2,initial.grid),b=host(3,a.grid),c=host(4,a.grid);
for(const h of [initial,a,b,c])h.data.shifts[1].participants=[];
for(const h of [b,c])h.data.shifts[0].participants.push({id:'added',person_id:'p1'});
const reply=data=>new Response(JSON.stringify(data),{headers:{'content-type':'application/json'}});
const requests=[];
globalThis.fetch=async(path,opts)=>{
  if(path.startsWith('/api/workers/status'))return reply({available:false});
  const request=JSON.parse(opts.body);
  if(path.startsWith('/api/planner/fill-options')){
    requests.push(request.expected_revision);
    const id=request.expected_revision===1?'p2':'p1';
    return reply({slot:{participation:'staff'},candidates:[{person_id:id,display_name:'Candidate '+id,status:'ok',fills:true}]});
  }
  if(path==='/api/commands')return reply(b.data);
  throw new Error(path);
};
mount(initial);
assert.ok(choosePlace('w','s0'));
await until('candidate',()=>row(panel(),'p2'));
const chosen=panel();
patchPeopleBench(chosen,a,new Set());
assert.notEqual(panel(),chosen);
await until('fresh candidate',()=>row(panel(),'p1'));
assert.equal(row(panel(),'p2'),null);
let busy;
window.addEventListener('rota-saved',()=>{
  const old=panel();
  reset(a);
  const next=patchPeopleBench(old,b,new Set(['p1']));
  busy={visits:[a.work.visits,b.work.visits],replaced:old!==next,waiting:next.querySelector('.wg-wait')?.textContent};
},{once:true});
panel().querySelector('.wg-put').click();
await until('saved',()=>panel().querySelector('.wg-done'));
const done=panel();
reset(b);
const next=patchPeopleBench(done,c,new Set(['p1'])),visits=[b.work.visits,c.work.visits];
assert.notEqual(next,done);
assert.equal(row(next,'p1').querySelector('.wg-load').textContent,'1 · 4 h');
assert.deepEqual(snapshot(next),snapshot(peopleBench({...c,grid:new N('div')},0)));
console.log(JSON.stringify({busy,visits,requests}));
""")
    assert work == {
        'busy': {'visits': [0, 32], 'replaced': True, 'waiting': 'Saving…'},
        'visits': [0, 64],
        'requests': [1, 2],
    }
