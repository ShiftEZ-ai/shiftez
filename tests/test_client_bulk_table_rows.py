"""Universal Change… on a client-paged People table, from selection through the server preview."""
from .test_client_bulk_change_form import FORM
from .test_client_read_recovery import run

PEOPLE = FORM + r"""
const person=(id,revision,name)=>({id,revision,display_name:name,title:'Before'});
"""

TABLE = r"""
const {dataTable}=await mod('table_view.js');
let reads=0;
const spec={id:'people',collection:'people',noun:['person','people'],rows:people,
  rowId:r=>{reads++;return r.id;},rowLabel:r=>'Label '+r.display_name,
  columns:[{key:'name',label:'Person',text:r=>r.display_name,cell:r=>r.display_name}]};
const view=dataTable(spec);main.append(view.root);await settle();
const press=async(root,name)=>{
  const b=root.querySelectorAll('button').find(b=>b.textContent.startsWith(name));
  assert.ok(b,name);b.click();await settle();};
const all=main.querySelector('.dt-check-head').querySelector('input');
all.checked=true;all.dispatchEvent(new Event('change',{bubbles:true}));await settle();
if(view.selected().length<people.length)await press(main.querySelector('.dt-select-banner'),'Select all');
assert.deepEqual(view.selected(),people.map(r=>r.id));
await press(main,'Change…');form=document.querySelector('.bulk-form');
reads=0;
await choose('Title');fill('Title','After');
const reply=ids=>json({items:ids.map((target_id,index)=>({index,target_id,result:'ready',
  record:{display_name:'Server '+target_id},before:{title:'Before'},after:{title:'After'}})),
  counts:{ready:ids.length},groups:[],source_fingerprint:'f'});
const stage=()=>document.querySelector('.bulk-stage');
"""


def test_change_scans_the_source_at_most_once_per_pass(client_modules):
    run(client_modules, PEOPLE + r"""
const people=Array.from({length:2500},(_,i)=>person('p'+i,i+1,'Person '+i));
""" + TABLE + r"""
const summaryReads=reads;reads=0;
const ids=people.map(r=>r.id).reverse();
let requestReads;
answer=()=>{requestReads=reads;reads=0;return reply(ids);};
await preview();
assert.deepEqual(sent[0],{item_kind:'catalogue.update',common:{catalogue:'people'},
  items:people.map(r=>({target_id:r.id,expected_revision:r.revision})),
  changes:[{field:'title',how:'set',value:'After'}],reason:'Routine update'});
assert.match(stage().textContent,/Label Person 2499/);
assert.deepEqual([summaryReads,requestReads,reads],[people.length,people.length,people.length]);
""")


def test_change_reads_current_rows_after_edits_refresh_and_late_replies(client_modules):
    run(client_modules, PEOPLE + r"""
const people=['a','b','c'].map(id=>person(id,1,'Old '+id));
""" + TABLE + r"""
const pending=hold();answer=()=>pending.promise;
// Replace in place while the form is open. The first duplicate wins, and c has gone.
people.splice(0,3,person('b',4,'First'),person('a',2,'Second'),person('b',8,'Duplicate'));
view.refresh();await settle();
await preview();
assert.deepEqual(sent[0].items,[{target_id:'a',expected_revision:2},{target_id:'b',expected_revision:4},{target_id:'c'}]);
// The response is in another order and a refresh replaced the entire source while it was in flight.
spec.rows=[person('b',9,'Current'),person('b',10,'Duplicate'),person('a',7,'Latest')];
pending.send(reply(['b','c','a']));await settle();
assert.match(stage().textContent,/Label Current.*Server c.*Label Latest/);
assert.doesNotMatch(stage().textContent,/Duplicate|Label Old|Label First/);
// A later filter redraw uses live callbacks from the preview table.
spec.rows[0]=person('b',12,'After filter');
await press(stage(),'3ready');
assert.match(stage().textContent,/Label After filter/);
await press(stage(),'← Back');
spec.rows[2].revision=11;spec.rows.reverse();
sent.length=0;answer=()=>reply(['a','b','c']);await preview();
assert.deepEqual(sent[0].items,[{target_id:'a',expected_revision:11},{target_id:'b',expected_revision:10},{target_id:'c'}]);
assert.match(stage().textContent,/Label Latest.*Label Duplicate.*Server c/);
""")


def test_a_late_preview_after_a_role_and_session_change_cannot_read_rows(client_modules):
    run(client_modules, PEOPLE + r"""
const people=[person('a',1,'Old')];
""" + TABLE + r"""
const pending=hold();answer=()=>pending.promise;
await preview();
bulk.setBulkContext({...bulk.bulkContext(),permits:()=>false});
api.clearSessionState();
spec.rows=[person('a',2,'New account')];reads=0;
pending.send(reply(['a']));await settle();
assert.equal(reads,0);
assert.ok(!document.querySelector('.bulk-tiles'));
assert.equal(sent.length,1);
""")
