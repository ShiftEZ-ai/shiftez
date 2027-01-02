"""Location labels stay hierarchical and descendant counts remain safe on malformed trees."""
from .test_client_read_recovery import run
from .test_client_reach_list_repaint import CLONE


def test_location_path_and_descendant_count(client_modules):
    script = r"""
const {locationPath,locationDescendantCount,locationHint}=await mod('location_paths.js');
const rows=[{id:'h',name:'Hospital'},{id:'f',name:'Floor 2',parent_id:'h'},{id:'r',name:'Room 4',parent_id:'f'},{id:'x',name:'Cycle',parent_id:'x'}];
assert.equal(locationPath(rows,'r'),'Hospital → Floor 2 → Room 4');
assert.equal(locationDescendantCount(rows,'h'),2);
assert.equal(locationHint(rows,'h'),'includes 2 child locations');
assert.equal(locationPath(rows,'x'),'Cycle');
"""
    run(client_modules, script)


CATALOGUE = r"""
let visits=0;
const rows=new Proxy([{id:'r',name:'Room',parent_id:'f'},{id:'f',name:'Floor',parent_id:'h',active:false},
  {id:'h',name:'Hospital'},{id:'a',name:'Annex',parent_id:'h'}],{
  get(target,key){if(typeof key==='string'&&/^\d+$/.test(key))visits++;return target[key];}
});
"""


def test_choices_scan_once_per_lookup_and_keep_inactive_relatives(client_modules):
    run(client_modules, CATALOGUE + r"""
const {locationChoices}=await mod('location_paths.js');
assert.deepEqual(locationChoices(rows,false),[
  {value:'h',label:'Hospital',hint:'includes 3 child locations'},
  {value:'a',label:'Hospital → Annex',hint:''},
  {value:'r',label:'Hospital → Floor → Room',hint:''},
]);
assert.ok(visits<=3*rows.length,`filter, parents and children took ${visits} row reads`);
rows[1].parent_id=null;
assert.deepEqual(locationChoices(rows)[0],{value:'f',label:'Floor',hint:'includes 1 child location'});
assert.deepEqual(locationChoices([{id:'x',name:'Old'},{id:'x',display_name:'New',parent_id:'x'}]),
  Array(2).fill({value:'x',label:'New',hint:'includes 1 child location'}));
""")


def test_reach_uses_current_locations_once_per_open_and_skips_them_for_clinics(client_modules):
    run(client_modules, CLONE + CATALOGUE + r"""
const {lineReach}=await mod('rule_line_reach.js'),{closePicker}=await mod('picker.js');
const line={id:'l'},places=[{location_id:'r',count:'each'},{location_id:'h'}];
const linkFor=async (clinics,locations=places)=>{
  const reach=lineReach(ctx,{day:'2026-10-08',line:()=>line,lines:()=>[line],saved:line,
    fromSaved:async()=>({lines:[{line_id:line.id,places:locations,clinics}],counted:false,period:'today'})});
  await until(()=>reach.now());
  const link=reach.link('where');main.append(link);return link;
};
const read=link=>{
  link.click();
  const result=main.querySelectorAll('.picker-row').map(row=>[
    row.querySelector('.picker-label').textContent,row.querySelector('.picker-hint')?.textContent||'']);
  closePicker();return result;
};
ctx.catalogues.locations=rows;
const link=await linkFor([]);
assert.deepEqual(read(link),[['Hospital','includes 3 child locations'],['Hospital → Floor → Room','Counted for each']]);
assert.ok(visits<=2*rows.length,`parents and children took ${visits} row reads`);
rows[0].parent_id=null;
assert.deepEqual(read(link),[['Hospital','includes 2 child locations'],['Room','Counted for each']]);
visits=0;
assert.deepEqual(read(await linkFor([],[places[0]])),[['Room','Counted for each']]);
assert.ok(visits<=rows.length,'counted separately, no need to look up descendants');
ctx.catalogues.locations=[{id:'h',name:'Site'}];
assert.deepEqual(read(link),[['Site',''],['Unavailable record','Counted for each']]);
ctx.catalogues.services=[{id:'s',name:'Clinic'}];
Object.defineProperty(ctx.catalogues,'locations',{get(){assert.fail('clinic list read locations');}});
assert.deepEqual(read(await linkFor([{service_id:'s'}])),[['Clinic','']]);
""")
