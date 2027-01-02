"""The Change… form of several records (bulk_change.ts), from the compiled client in Node: what it offers, what it sends to be
previewed, and how the preview reads. What the server makes of each body is proven beside it (test_bulk_rule_number_merge,
test_bulk_registry_action_payloads)."""
import json

import pytest

from .test_client_read_recovery import run

FORM = r"""
const bulk=await mod('bulk.js'),{openChange}=await mod('bulk_change.js');
dom.setWeekStart(1,'Etc/GMT-2');
bulk.setBulkContext({...bulk.bulkContext(),permits:()=>true,labelOf:(_,id)=>id,
  choices:(field,key)=>key==='programme_id'?[{value:'programme-1',label:'Bulk form programme'}]:undefined});
const sent=[];let answer=()=>fail();
globalThis.fetch=async(path,options)=>{
  // The server turns a local time into an instant, in the department's zone.
  if(path.includes('/api/time/resolve'))return json({instant:new URL(path,'http://x').searchParams.get('local')+':00+02:00'});
  if(!path.includes('/commands/preview'))return json({settings:{bulk_direct_max:0}});  // every change opens its preview
  sent.push(JSON.parse(options.body).payload);return answer();};
let form;
const open=async(collection,rows)=>{openChange({collection,noun:['record','records'],ids:rows.map(r=>r.id),revision:()=>1,rowOf:id=>rows.find(r=>r.id===id)});
  await settle();form=document.querySelector('.bulk-form');};
const choices=()=>form.querySelector('select').querySelectorAll('option').map(o=>[o.value,o.textContent]);
const choose=async words=>{const found=choices().find(([,label])=>label===words);assert.ok(found,JSON.stringify(choices()));
  change(form.querySelector('select'),found[0]);await settle();};
const fill=(label,words)=>{const field=form.querySelectorAll('input').find(n=>n.getAttribute('aria-label')===label);
  assert.ok(field,label+': '+form.querySelectorAll('input').map(n=>n.getAttribute('aria-label')).join(' | '));
  field.focus();field.value=words;for(const type of ['input','change','blur'])field.dispatchEvent(new Event(type,{bubbles:true}));};
const preview=async()=>{form.querySelector('.bulk-foot').querySelectorAll('button').find(b=>b.className.includes('primary')).click();await settle();
  assert.equal(sent.length,1,form.textContent);return sent[0].changes;};
"""


def test_a_rule_number_sends_only_the_number_filled_in(client_modules):
    """No level and no other number: the line keeps them (test_bulk_rule_number_merge)."""
    run(client_modules, FORM + r"""
await open('policy_lines',[{id:'line-1',policy_id:'rule-1',numbers:{min:{value:2,level:'medium'},max:{value:5,level:'mandatory'}}}]);
await choose('Numbers');fill('Max','6');
assert.deepEqual(await preview(),[{field:'numbers',how:'set',value:{max:{value:6}}}]);
""")


def test_a_waiting_rule_preview_with_missing_leavers_fails_closed(client_modules):
    run(client_modules, r"""
const {policyLineLeaverNotice}=await mod('bulk_change.js');
const node=policyLineLeaverNotice({collection:'policy_lines'},[{index:0,result:'waiting',leavers:undefined}]);
assert.ok(node);assert.match(node.textContent,/could not be worked out/);
""")


def test_active_rule_number_warning_reads_the_proposed_record_for_added_line_words(client_modules):
    run(client_modules, r"""
const bulk=await mod('bulk.js'),{ruleNumberPreviewNotice}=await mod('bulk_rule.js'),{RULE_CATALOGUE_V2}=await mod('generated_tables.js');
bulk.setBulkContext({...bulk.bulkContext(),labelOf:(_,id)=>id});
const entry=RULE_CATALOGUE_V2.find(e=>e.id==='duties_per_week');
const old={id:'old-line',measure:'duties',period:{kind:'calendar_week'},numbers:{max:{value:5,level:'mandatory'}},who:{match:'all',conditions:[]}};
const added={id:'added-line',measure:'duties',period:{kind:'calendar_week'},numbers:{max:{value:7,level:'mandatory'}},starts_on:'2026-11-01',who:{match:'all',conditions:[]}};
const active={definition:{rule:{lines:[old],settings:{}}}},proposed={definition:{rule:{lines:[old,added],settings:{}}}};
const row={result:'waiting',record:active,after:{'rule.propose':proposed},results:[{record:proposed}],leavers:{complete:true,leave:[{
  line_id:'old-line',number:'max',after:'partly',people:1,person_ids:['p1'],
  now:[{line_id:'added-line',number:'max',level:'mandatory'}],days:[{starts_on:'2026-11-01',ends_on:null}],left_out_of:[]}],join:[]}};
const e={...entry,rule:{id:'policy-1',revision:2,...active},proposed:null,reach:{},people:1,overlaps:0};
const node=ruleNumberPreviewNotice(e,[added],[row]),text=node?.textContent||'';
assert.match(text,/at most 7\b/);assert.match(text,/from 1 Nov 2026/);assert.doesNotMatch(text,/a line not shown here/);
""")


def test_add_to_programme_sends_the_action_and_its_inputs(client_modules):
    """The last day filled in is the last one included: it is sent as the day after."""
    run(client_modules, FORM + r"""
await open('people',[{id:'person-1'}]);await choose('Add to programme');
fill('From','01/01/2027');fill('Last day','31/03/2027');
assert.deepEqual(await preview(),[{item_kind:'catalogue.create',payload:{programme_id:'programme-1',starts_on:'2027-01-01',ends_on:'2027-04-01'}}]);
""")


def test_a_structured_value_is_not_offered_as_a_text_field(client_modules):
    """A duty type's Details is an object with an editor of its own; its plain fields are offered."""
    run(client_modules, FORM + r"""
await open('assignment_types',[{id:'type-1'},{id:'type-2'}]);const words=choices().map(([,label])=>label);
assert.ok(words.includes('Description'),words.join());assert.ok(!words.includes('Details'),words.join());
""")


def test_now_says_until_changed_for_a_blank_last_day(client_modules):
    run(client_modules, FORM + r"""
await open('eligibilities',[{id:'a',ends_on:null},{id:'b',ends_on:null},{id:'c',ends_on:'2026-11-01'}]);await choose('Last day');
assert.deepEqual(form.querySelectorAll('.now-chip').map(n=>n.textContent),['Until changed: 2','Sat 31 Oct 2026: 1']);
""")


def test_now_resolves_tag_choices_once_per_summary_and_refreshes_on_reselection(client_modules):
    run(client_modules, FORM + r"""
let calls=0,label='First';
bulk.setBulkContext({...bulk.bulkContext(),choices:(_,key)=>{
  if(key!=='tags')return;
  calls++;
  return [{value:'a',label},{value:'a',label:'Second'},{value:'2026-11-01',label:'Date tag'}];
}});
await open('people',[{id:'p1',tags:['a','A','2026-11-01']},{id:'p2',tags:['a','A','2026-11-01'],active:false},
  {id:'p3',tags:['unknown','2026-11-02']},{id:'p4',tags:null},{id:'p5',tags:[]},{id:'p6'}]);
const check=async()=>{
  calls=0;await choose('Tags');
  assert.deepEqual(form.querySelectorAll('.now-chip').map(n=>n.textContent),
    [label+', A, Date tag: 2','Not set: 2','unknown, Mon 2 Nov 2026: 1']);
  assert.ok(calls<=2,'One catalogue for the summary and one for the picker, got '+calls);
};
await check();
await choose('Colour');label='Updated';await check();
""")


def test_the_preview_reads_times_in_the_departments_zone(client_modules):
    run(client_modules, FORM + r"""
answer=()=>json({items:[{index:0,target_id:'leave-1',result:'ready',before:{start:'2027-02-01T06:00:00Z'},after:{start:'2027-02-01T08:15:00Z'}}],
  counts:{ready:1},groups:[],source_fingerprint:'f'});
await open('availability',[{id:'leave-1',start:'2027-02-01T06:00:00Z'}]);await choose('From');
fill('From','01/02/2027');fill('From time','10:15');
assert.deepEqual(await preview(),[{field:'start',how:'set',value:'2027-02-01T10:15:00+02:00'}]);
const words=document.querySelector('.ba').textContent;
assert.match(words,/08:00.*10:15/);assert.doesNotMatch(words,/06:00/);
""")


@pytest.mark.parametrize('child', ['scheduling_facts', 'exceptions', 'policy_lines'])
def test_their_workflow_records_open_on_the_collections_first_statuses(client_modules, child):
    """Proposed, Active, Approved…: never Current / Future, and counted as the list's own filter, not as one the reader set."""
    run(client_modules, FORM + f"const child={json.dumps(child)};" + r"""
const {relatedPage}=await mod('bulk_children.js'),{BULK_COLLECTIONS}=await mod('generated_tables.js');
const status=BULK_COLLECTIONS[child].status,first=status.defaults.map(v=>status.options.find(o=>o.value===v).label);
let asked;globalThis.fetch=async(path,options)=>{if(!path.includes('/bulk/rows'))return json({views:[],defaults:{},tokens:[]});
  asked=JSON.parse(options.body).selection.where;return json({count:2,rows:status.defaults.map(v=>({id:v,revision:1,person_id:'p',status:v}))});};
location.hash=`#people/related/${child}?parent=people&of=p`;await relatedPage(main,child);await settle();
assert.deepEqual(asked,{filters:{status:status.defaults}});
assert.ok(first.includes('Proposed'));for(const word of first)assert.ok(main.textContent.includes(word),word);
const own=main.querySelectorAll('button').find(b=>b.getAttribute('aria-label')==='Filter, 2 from the view');
assert.ok(own);assert.ok(!own.classList.contains('on'));
""")


@pytest.mark.parametrize('role,read_only', [('auditor', True), ('credentialer', True), ('coordinator', False)])
def test_the_people_sheet_is_read_only_for_a_role_that_may_not_edit_people(client_modules, role, read_only):
    """A credentialer may authorise people for clinics, which is no edit of the person."""
    run(client_modules, FORM + f"const role={json.dumps(role)},readOnly={json.dumps(read_only)};" + r"""
const {sheetGrid}=await mod('sheet.js');
bulk.setBulkContext({...bulk.bulkContext(),permits:(...roles)=>roles.includes(role)});
const grid=sheetGrid({collection:'people',table:'people',rows:[{id:'p1',revision:1,display_name:'Staff 01(test)'}],refresh(){}});main.append(grid);
const table=[grid,...grid.querySelectorAll('table')].find(n=>n.getAttribute('role')==='grid');
assert.equal(table.getAttribute('aria-readonly')==='true',readOnly);assert.match(table.textContent,/Staff 01/);
""")


def test_a_requests_condition_is_sent_to_the_server_in_its_own_stages(client_modules):
    """"Status is not Waiting for approval" goes with the read: the server applies it before it pages
    (test_collection_filter_paging), so an older decision beyond the first page is found."""
    run(client_modules, r"""
const {requestsPage}=await mod('requests.js');let asked='';
const item={id:'old',revision:1,source:'request',type:'leave',kind:'leave',stage:'declined',person_id:'p1',person_name:'Staff 01(test)',
  start:'2026-09-04T08:00:00Z',end:'2026-09-05T08:00:00Z',proposed_at:'2026-09-01T08:00:00Z'};
globalThis.fetch=async path=>{if(!path.includes('/requests/all'))return json({views:[],defaults:{},tokens:[],balances:[]});
  asked=new URL(path,'http://x').searchParams.get('filter');
  return json({items:asked?[item]:[],total:asked?1:0,limit:100,offset:0,has_more:false,counts:{to_decide:0,stages:{waiting:105,declined:1}},wishes:null});};
await requestsPage({ready:async()=>{},refresh:async()=>{},navigate(){},permits:(...roles)=>roles.includes('approver'),
  me:{roles:['approver'],person_id:null,identity_id:'me',organisation:{timezone:'Etc/GMT-2',week_start:0}},
  catalogues:{people:[],leave_types:[],assignment_types:[],locations:[],categories:[],tags:[]}},main,{query:new URLSearchParams(''),setQuery(){},showDay(){}});
await settle();assert.equal(asked,null);
const press=(name,scope)=>{const b=scope.querySelectorAll('button').find(b=>(b.getAttribute('aria-label')||b.textContent).startsWith(name));
  assert.ok(b,name+': '+scope.querySelectorAll('button').map(b=>b.getAttribute('aria-label')||b.textContent).join(' | '));b.click();return settle();};
await press('Filter',main);const pop=document.querySelector('.popover');
const line=name=>pop.querySelectorAll('select').findLast(s=>s.getAttribute('name')===name);
change(line('Filter on'),'status');await settle();change(line('Operator'),'none');await settle();
pop.querySelectorAll('.pick-button').at(-1).click();await settle();
document.querySelectorAll('[role=option]').find(o=>o.textContent==='Waiting for approval').click();await settle();await tick(300);
assert.deepEqual(JSON.parse(asked).conditions,{match:'all',conditions:[{field:'stage',op:'none',values:['waiting']}]});
assert.match(main.textContent,/Declined/);
""")


def test_an_empty_number_is_asked_for_at_the_field_and_never_sent_as_zero(client_modules):
    run(client_modules, FORM + r"""
const empty=n=>(n.required||n.hasAttribute('required'))&&n.value==='';
N.prototype.checkValidity=N.prototype.reportValidity=function(){return !(this.tagName==='INPUT'?empty(this):this.querySelectorAll('input').some(empty));};
await open('categories',[{id:'rank-1',sort_order:7}]);await choose('Sort order');
form.querySelector('.bulk-foot').querySelectorAll('button').find(b=>b.className.includes('primary')).click();await settle();
assert.deepEqual(sent,[]);
fill('Sort order','0');
assert.deepEqual(await preview(),[{field:'sort_order',how:'set',value:0}]);
""")


def test_give_rank_asks_which_rank_and_from_when(client_modules):
    """The first of several ranks is never chosen for the reader; one choice only stays chosen (Add to programme above)."""
    run(client_modules, FORM + r"""
bulk.setBulkContext({...bulk.bulkContext(),choices:(field,key)=>key==='category_id'?[{value:'r1',label:'Consultant'},{value:'r2',label:'Resident'}]:undefined});
await open('people',[{id:'person-1'}]);await choose('Give rank');
const rank=form.querySelectorAll('select').find(n=>n.getAttribute('aria-label')==='Rank');
assert.deepEqual([rank.value,rank.required,rank.querySelectorAll('option').map(o=>o.textContent)],['',true,['Choose a rank…','Consultant','Resident']]);
const from=form.querySelectorAll('input').find(n=>n.getAttribute('aria-label')==='From');
assert.equal(dom.missingProblem(from),'Choose a start date');
""")
