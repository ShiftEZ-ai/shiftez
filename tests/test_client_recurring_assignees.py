"""Recurring session assignees across calendar redraws and catalogue refreshes."""
from tests.test_client_empty_state_actions import run


def test_recurring_assignees_resolve_once_per_view_and_keep_current_names(client_modules):
    got = run(client_modules, r"""
const {recurringSessions}=await mod('recurring_sessions.js');
const {useNames}=await mod('person_label.js');
globalThis.fetch=async()=>json({views:[]});
let reads=0;
const first={id:'a',display_name:'First Person'};
const people=[{get id(){reads++;return 'unrelated';}},first,{id:'a',display_name:'Other Person'}];
const days=[0,1,2,3,4].map(weekday=>({weekday,start_time:'09:00',end_time:'13:00'}));
ctx.catalogues={people,recurring_series:[{id:'s',starts_on:'2026-01-01',active:true,
  definition:{days,default_person_ids:['a','missing']}}]};
const open=()=>{
  document.body.replaceChildren();
  const names=new Map(ctx.catalogues.people.map(p=>[p.id,p]));
  useNames({person:id=>names.get(id),label:()=>({parts:['short']}),facts:()=>({})});
  reads=0;
  return recurringSessions(document.body,{ctx,today:'2026-01-02',editable:false});
};
const list=open(),entries=()=>document.querySelectorAll('.sw-entry');
const entry=entries()[0],label=entry.getAttribute('aria-label'),tip=entry.querySelector('.person').getAttribute('data-tip');
const count=entries().length;
list.setFilter('people',['Other Person']);
const duplicate=list.ids().length;
first.display_name='Updated Person';
list.setFilter('people',['Updated Person']);
const updated=entries().length,lookups=reads;
list.setFilter('people',[]);
ctx.catalogues.people=[{id:'a',display_name:'Replacement Person'}];
open();
console.log(JSON.stringify({count,tip,label,duplicate,updated,lookups,after:entries()[0].getAttribute('aria-label')}));
process.exit(0);""")
    assert got['count'] == got['updated'] == 5
    assert got['duplicate'] == 0
    assert got['tip'] == 'Other Person'  # The shared chip label uses the app's current name source.
    assert 'Unknown person' in got['label']
    assert 'First Person, Unavailable record' in got['label']
    assert 'Replacement Person, Unavailable record' in got['after']
    # An unrelated ID is read only to index the catalogue, never per chip, accessible name or filter.
    assert got['lookups'] <= 2, got
