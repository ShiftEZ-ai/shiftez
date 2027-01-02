"""The Everyone calendar and table resolve people from the current reader's catalogue."""

from tests.test_client_empty_state_actions import run


def test_wish_names_follow_the_catalogue_without_rescanning_it_per_wish(client_modules):
    got = run(client_modules, r"""
const {wishesPanel}=await mod('wishes.js');
const {CAPABILITY}=await import(DOM_URL);
const Real=Date,now=Date.UTC(2026,9,4,12);
globalThis.Date=class extends Real{constructor(...args){super(...(args.length?args:[now]));}static now(){return now;}};
let reads=0;
const people=Array.from({length:24},(_,i)=>({get id(){reads++;return 'p'+i;},display_name:'Test '+i}));
people.push({id:'p23',display_name:'Duplicate'});
const page={...ctx,me:{...ctx.me,person_id:null},permits:(...keys)=>keys.includes(CAPABILITY.AUDITOR),catalogues:{people}};
let day='2026-10-04';
globalThis.fetch=async path=>String(path).startsWith('/api/wishes')?json({
  budget_points:5,period:'month',week_start:0,usage:[],multipliers:{},duty_types:[],
  wishes:['p23','unknown','p22'].map((person_id,i)=>({id:'w'+i,person_id,first_day:day,last_day:day,kind:'prefer_off',points:1})),
}):json({views:[]});
const pane=await wishesPanel(page);
document.body.replaceChildren(pane);
const label=()=>pane.querySelector('.has-wish').getAttribute('aria-label');
const names=()=>pane.querySelectorAll('td').filter(n=>n.attrs['data-col']==='person').map(n=>n.textContent);
const search=word=>{
  const input=pane.querySelector('.dt-search');
  input.value=word;
  input.dispatchEvent(new Event('input'));
  return names();
};
const first=[label(),names()];
// Remove the row from view so its next appearance draws a fresh cell.
search('unavailable');
people[23].display_name='Changed Name';
reads=0;
const renamed=search('changed'),cost=reads;
search('unavailable');
people[23]={id:'p23',name:'New Row'};
const refreshed=search('new row');
search('unavailable');
page.catalogues={people:[{id:'p23',name:'Other Reader'}]};
const replaced=search('other');
search('');
day='2026-11-05';
pane.querySelectorAll('button').find(n=>n.getAttribute('aria-label')==='Next month').click();
await settle();
console.log(JSON.stringify({first,renamed,cost,size:people.length,refreshed,replaced,next:label(),failures}));
""")
    assert got['failures'] == []
    assert got['first'] == [
        '4 Oct 2026 · Test 23: Day off, Unavailable record: Day off, Test 22: Day off',
        ['Test 23', 'Unavailable record', 'Test 22'],
    ]
    assert got['renamed'] == ['Changed Name']
    assert got['refreshed'] == ['New Row']
    assert got['replaced'] == ['Other Reader']
    assert got['next'] == '5 Nov 2026 · Other Reader: Day off, Unavailable record: Day off, Unavailable record: Day off'
    assert got['cost'] <= got['size']  # At most one catalogue pass for the entire search.
