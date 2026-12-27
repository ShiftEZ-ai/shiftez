"""New times never shorten somebody's part of a session without a word, whatever the check of the times answers."""
import pytest

from tests.test_client_read_recovery import run

FORM = r"""
const baseMatches=N.prototype.matches;
N.prototype.matches=function(s){return s.split(',').some(p=>{p=p.trim();
  if(/^h[1-6]$/.test(p))return this.tagName===p.toUpperCase();
  return baseMatches.call(this,p);});};
const textVal=Object.getOwnPropertyDescriptor(N.prototype,'value');
Object.defineProperty(N.prototype,'value',{configurable:true,
  get(){if(this.tagName!=='SELECT')return textVal.get.call(this);
    const o=this.querySelectorAll('option');return this._v!==undefined?this._v:(o.find(x=>x.selected)||o[0])?.value??'';},
  set(v){if(this.tagName!=='SELECT')return textVal.set.call(this,v);
    this._v=this.querySelectorAll('option').some(x=>x.value===String(v))?String(v):'';}});
Object.defineProperty(N.prototype,'selectedOptions',{configurable:true,get(){return this.querySelectorAll('option').filter(x=>x.value===this.value).slice(0,1);}});
const {shiftForm}=await mod('forms.js');
const at={start:'2026-10-04T06:00:00Z',end:'2026-10-04T10:00:00Z'},part=(a,b)=>({start:`2026-10-04T${a}:00Z`,end:`2026-10-04T${b}:00Z`});
const parts=[part('06:00','07:00'),part('07:30','08:30'),part('09:00','10:00')];
const seat=(id,person_id,segments)=>({id,revision:1,person_id,participation:'staff',supervisor_person_id:null,fixed:false,overtime:false,team_lead:false,segments,...at});
const shift={id:'s1',assignment_type_id:'ty',location_id:'lo',service_ids:['sv'],attributes:{},cancelled:false,locked:false,...at,participants:[seat('a1','p1',parts),seat('a2','p2',[])]};
const w={id:'w1',revision:4,status:'draft',starts_on:'2026-10-01',ends_on:'2026-11-01'};
ctx.catalogues={people:['p1','p2'].map(id=>({id,display_name:'Synthetic '+id})),assignment_types:[{id:'ty',name:'Synthetic clinic',definition:{}}],
  locations:[{id:'lo',name:'Room 1'}],services:[{id:'sv',name:'Clinic A'}]};
ctx.refresh=async()=>{};
let timesFail=false,wait=null;const saves=[];
globalThis.fetch=async(path,opts={})=>{const url=String(path);
  if(url.startsWith('/api/time/resolve?')){if(wait)await wait.promise;return timesFail?fail():json({instant:new URLSearchParams(url.split('?')[1]).get('local')+':00Z'});}
  if(url.startsWith('/api/people-picker?'))return json({people:ctx.catalogues.people.map(({id,display_name})=>({id,name:display_name,ambiguous:false})),sharing:false,has_more:false});
  if(url.includes('/api/planner/preview'))return fail(503);
  if(url.includes('/api/commands')){const sent=JSON.parse(opts.body);saves.push(sent.payload);
    return json({workspace:{...w,revision:5,validation_current:false,validation:{scope:'command_changes',checking:true}},shifts:[],removed_shift_ids:[],shift_id:'s1'});}
  return json({});};
shiftForm(ctx,{workspace:w,shifts:[shift]},shift);await settle();
const form=document.querySelectorAll('form').at(-1),start=named(form,'Session start');
const moveStart=async v=>{picker.setDateValue(start,v);start.dispatchEvent(new Event('change',{bubbles:true}));await settle();};
const notice=()=>form.querySelectorAll('p').filter(p=>!p.hidden).map(p=>p.textContent).find(t=>/partial attendance/.test(t))||'';
const cut=s=>s.participants.map(p=>[p.person_id,p.segments.length]);
const errors=()=>form.querySelectorAll('.notice').map(n=>n.textContent).join(' ');
const submit=form.querySelectorAll('button').find(b=>b.getAttribute('type')==='submit');
// Every wait is for the answer itself, never for a number of turns: a slower machine needs more of them.
const press=async()=>{await until(()=>!submit.disabled&&form.querySelectorAll('select').every(s=>!s.disabled));form.dispatchEvent(new Event('submit'));};
const saved=n=>until(()=>saves.length===n&&!form.isConnected);
const said=words=>until(()=>words.test(notice()));
"""


def test_a_cut_is_named_before_the_save_that_makes_it(client_modules):
    run(client_modules, FORM + r"""
await moveStart('2026-10-04T07:15');await said(/cut the partial attendance of Synthetic p1:/);
await press();await saved(1);  // said before: one press saves
assert.deepEqual(saves.map(cut),[[['p1',2],['p2',0]]]);
""")


@pytest.mark.parametrize('missed', ['failed', 'not yet answered'])
def test_a_save_stops_once_when_the_cut_was_not_said_before(client_modules, missed):
    run(client_modules, FORM + f"const missed='{missed}';" + r"""
if(missed==='failed'){timesFail=true;await moveStart('2026-10-04T07:15');
  await said(/Couldn’t check whether the new times cut somebody’s partial attendance/);timesFail=false;await press();}
else{wait=hold();await moveStart('2026-10-04T07:15');assert.equal(notice(),'');form.dispatchEvent(new Event('submit'));await settle();wait.send();wait=null;}
await until(()=>/Synthetic p1.*Press Save again/.test(errors()));
assert.match(notice(),/cut the partial attendance of Synthetic p1:/);
assert.deepEqual(saves,[]);assert.ok(form.isConnected);
await press();await saved(1);
assert.deepEqual(saves.map(cut),[[['p1',2],['p2',0]]]);
""")


def test_times_that_still_cannot_be_checked_save_nothing(client_modules):
    run(client_modules, FORM + r"""
timesFail=true;await moveStart('2026-10-04T07:15');await said(/Couldn’t check/);
await press();await until(()=>errors()&&!submit.disabled);
assert.deepEqual(saves,[]);assert.ok(form.isConnected);
""")


def test_new_times_that_cut_nobody_save_with_one_press(client_modules):
    run(client_modules, FORM + r"""
timesFail=true;await moveStart('2026-10-04T05:30');await said(/Couldn’t check/);timesFail=false;
await press();await saved(1);
assert.equal(notice(),'');assert.deepEqual(saves.map(cut),[[['p1',3],['p2',0]]]);
""")
