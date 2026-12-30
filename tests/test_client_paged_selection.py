"""A selection over more records than are loaded (bulk.ts bulkSelection), on the real "Show their…" list of the compiled client
in Node: what Change… asks the server to preview. The list pages at 200; which records a selection holds is the server's work
(test_bulk_selection, test_bulk_selection_followup), stood in for here by its few rules (`selects`)."""
import pytest

from .test_client_read_recovery import run

LIST = r"""
const bulk=await mod('bulk.js'),children=await mod('bulk_children.js');
const ONE='Staff 01(test)',TWO='Staff 02(test)';
const record=(id,person,status='future')=>({id,revision:1,person_id:person,status,kind:'recorded_leave','person.display_name':person,
  start:'2027-01-01T08:00:00Z',end:'2027-01-01T09:00:00Z'});
const many=(n,name,person)=>Array.from({length:n},(_,i)=>record(name+'-'+i,person));
// Staff 02's 15 come first: the 10 matches beyond the 200 loaded are Staff 01's.
let all=[...many(15,'two',TWO),...many(195,'one',ONE),record('ended',ONE,'ended')];
const holds=(row,node)=>node.conditions?node.conditions[node.match==='any'?'some':'every'](n=>holds(row,n))
  :node.values.map(v=>v.toLowerCase()).includes((node.field==='person_ids'?row.person_id:row.status).toLowerCase())===(node.op==='any');
const selects=sel=>{const w=sel.where||{},states=w.filters?.status?.map(s=>s.toLowerCase());
  return all.filter(r=>!(sel.exclude_ids||[]).includes(r.id)&&((sel.include_ids||[]).includes(r.id)
    ||(!states||states.includes(r.status))&&(!w.q||r.person_id.includes(w.q))&&(!sel.names||sel.names.includes(r.person_id))
      &&(!w.conditions||holds(r,w.conditions))));};
let previewed=null;
globalThis.fetch=async(path,options)=>{const b=options?.body?JSON.parse(options.body):null;
  if(path.includes('/bulk/resolve')){const rows=selects(b);return json({count:rows.length,token:'t',sample:rows.slice(0,100),unmatched:[],ambiguous:[]});}
  if(path.includes('/bulk/rows')){const rows=selects(b.selection),from=b.offset||0;return json({rows:rows.slice(from,from+b.limit),count:rows.length});}
  if(path.includes('/commands/preview')){previewed=b.payload.selection;return fail();}
  return json({views:[],defaults:{},tokens:[]});};
bulk.setBulkContext({...bulk.bulkContext(),permits:()=>true,labelOf:(_,id)=>id,conditionFields:keys=>
  keys.includes('person_ids')?[{key:'person_ids',label:'Person',choices:[ONE,TWO].map(value=>({value,label:value}))}]:[]});
location.hash='#people/related/availability?parent=people&of='+[ONE,TWO].map(encodeURIComponent).join(',');
const open=async()=>{main.replaceChildren();await children.relatedPage(main,'availability');await settle();};
const press=async(words,scope=document)=>{const all=scope.querySelectorAll('button'),name=b=>b.getAttribute('aria-label')||b.textContent;
  const b=all.find(b=>name(b).startsWith(words)||b.textContent.startsWith(words));
  assert.ok(b&&!b.disabled,`${words}: ${all.map(name).join(' | ')}`);b.click();await settle();};
const box=id=>main.querySelectorAll('tr').find(r=>r.getAttribute('data-row')===id).querySelector('.bulk-check');
const set=async(node,on)=>{node.checked=on;node.dispatchEvent(new Event('change',{bubbles:true}));await settle();};
const menu=async words=>{await press('Selection options',main);await press(words,document.querySelector('[role=menu]'));};
const everyMatch=async()=>{await set(main.querySelector('.dt-check-head').querySelector('input'),true);await press('Select all',main.querySelector('.dt-select-banner'));};
const counted=()=>{const bar=main.querySelector('.selection-bar');return bar.hidden?0:parseInt(bar.textContent,10);};
const choose=async(scope,value)=>{scope.querySelector('.pick-button').click();await settle();
  document.querySelectorAll('[role=option]').find(o=>o.textContent===value).click();await settle();await tick(300);};
const byPerson=async who=>{await menu('Select by condition');const pop=document.querySelector('.bulk-condition-pop');
  await choose(pop,who);const said=pop.querySelector('.bulk-condition-count').textContent;pop.querySelector('.button.primary').click();await settle();return said;};
/** The records the server is asked to change, once Change… sends the selection. */
const sent=async()=>{await press('Change…',main);const form=document.querySelector('.bulk-form');
  change(form.querySelector('select'),'a:retract');await settle();form.querySelector('textarea').value='Synthetic reason';
  await press('Preview',form);assert.ok(previewed,form.textContent);return selects(previewed).map(r=>r.id);};
const others=(...ids)=>all.filter(r=>r.status==='future'&&!ids.includes(r.id)).map(r=>r.id);
await open();assert.match(main.querySelector('.dt-pager').textContent,/Page 1 of 2/);
"""


@pytest.mark.parametrize('case', [
    pytest.param("""await everyMatch();assert.equal(counted(),210);assert.deepEqual(await sent(),others());""", id='all from the banner'),
    pytest.param("""await menu('Select all');assert.equal(counted(),210);assert.deepEqual(await sent(),others());""", id='all from the menu'),
    pytest.param("""await set(box('two-0'),true);await set(box('one-0'),true);await menu('Invert selection');
        assert.equal(counted(),208);assert.deepEqual(await sent(),others('two-0','one-0'));""", id='invert two ticked rows'),
    pytest.param("""assert.match(await byPerson(ONE),/^195 /);assert.equal(counted(),195);await menu('Invert selection');
        assert.equal(counted(),15);assert.deepEqual(await sent(),many(15,'two',TWO).map(r=>r.id));""", id='invert a condition'),
    pytest.param("""await byPerson(ONE);await set(box('two-0'),true);assert.equal(counted(),196);await set(box('one-0'),false);
        assert.equal(counted(),195);assert.deepEqual(await sent(),others(...many(15,'two').slice(1).map(r=>r.id),'one-0'));""", id='tick and untick after a condition'),
])
def test_change_sends_every_record_selected_on_a_paged_list(client_modules, case):
    run(client_modules, LIST + case)


def test_invert_subset_selection_resolves_all_server_ids(client_modules):
    """Inverting a resolver sample excludes every matching id, including rows beyond its 100-row sample."""
    run(client_modules, LIST + r"""
const said=await byPerson(ONE);
assert.match(said,/^195 /);
await menu('Invert selection');
assert.equal(counted(),15);
const inverted=await sent();
assert.equal(inverted.length,15);
assert.ok(inverted.every(id=>id.startsWith('two-')));
assert.equal(inverted.filter(id=>id.startsWith('one-')).length,0);
""")


def test_a_condition_or_pasted_names_select_matches_beyond_the_rows_loaded(client_modules):
    run(client_modules, LIST + r"""
assert.match(await byPerson(ONE),/^195 .* 100 loaded here/);assert.equal(counted(),195);
await menu('Select none');assert.equal(counted(),0);
await menu('Paste names or codes');const text=document.querySelector('.bulk-paste');
text.value=ONE;text.dispatchEvent(new Event('input',{bubbles:true}));await tick(350);
assert.match(document.querySelector('.bulk-paste-result').textContent,/195 matched \(100 loaded here\)/);
await press('Select 195');assert.equal(counted(),195);
assert.deepEqual(await sent(),many(195,'one').map(r=>r.id));
""")


def test_the_lists_own_condition_is_read_by_the_server_and_holds_for_a_selection_by_condition(client_modules):
    """"Status is not Future" finds the one ended record beyond the rows loaded; under "Status is not Ended" that person's ended
    record is never selected."""
    run(client_modules, LIST + r"""
const only=async word=>{await press('Filter',main);const pop=document.querySelector('.popover');
  await press('Clear all filters',pop);change(pop.querySelectorAll('select').find(s=>s.getAttribute('name')==='Filter on'),'status');await settle();
  change(pop.querySelectorAll('select').find(s=>s.getAttribute('name')==='Operator'),'none');await settle();
  await choose(pop,word);await press('Filter',main);await settle();};
const drawn=()=>main.querySelectorAll('tr').map(r=>r.getAttribute('data-row')).filter(Boolean);
await only('Future');assert.deepEqual(drawn(),['ended']);
await only('Ended');assert.match(main.querySelector('.dt-pager').textContent,/Page 1 of 2/);
assert.match(await byPerson(ONE),/^195 /);assert.equal(counted(),195);
assert.deepEqual(await sent(),many(195,'one').map(r=>r.id));
""")


@pytest.mark.parametrize('how', ['everyMatch()', 'byPerson(ONE)'], ids=['all matching', 'condition'])
def test_rows_loaded_later_join_the_selection_that_holds_them(client_modules, how):
    run(client_modules, LIST + f"""
await {how};const before=counted();
await press('Next',main);
assert.match(main.querySelector('.dt-pager').textContent,/Page 2 of 2/);assert.equal(counted(),before);
assert.equal((await sent()).length,before);
const ticked=bulk.keptSelection((await mod('table_view.js')).selectionKey('related-availability',children.parentSelection({{collection:'people',ids:[ONE,TWO]}})));
const expectedTicked={100 if how == 'byPerson(ONE)' else 'before'};
assert.equal(ticked.length,expectedTicked);  // resolver-backed conditions keep their 100-row sample loaded
""")


def test_select_all_matching_keeps_what_was_selected_under_another_search(client_modules):
    run(client_modules, LIST + r"""
all=[...many(5,'two',TWO),...many(210,'one',ONE)];
const search=async words=>{const field=main.querySelectorAll('input').find(n=>n.getAttribute('type')==='search');
  field.value=words;field.dispatchEvent(new Event('input',{bubbles:true}));for(const ms of new Set([...timers.values()].map(t=>t.ms)))await tick(ms);};
await search(TWO);assert.equal(main.querySelectorAll('tr').filter(r=>r.getAttribute('data-row')).length,5);await set(box('two-3'),true);
await search(ONE);assert.match(main.querySelector('.dt-pager').textContent,/Page 1 of 2/);
await everyMatch();assert.equal(counted(),211);
assert.deepEqual(await sent(),['two-3',...many(210,'one').map(r=>r.id)]);
""")


@pytest.mark.parametrize('redraw', [
    "await children.refreshRelated('availability');", 'await open();', "await layout('Cards');await layout('Table');"],
    ids=['read again in place', 'drawn anew', 'as cards and back'])
def test_a_selection_less_one_record_survives_a_redraw(client_modules, redraw):
    run(client_modules, LIST + f"""
const layout=async name=>{{await press('View settings',main);const view=document.querySelectorAll('.popover').at(-1);
  await press(name,view);await press('View settings',main);}};
await everyMatch();await set(box('two-0'),false);assert.equal(counted(),209);
{redraw}await settle();
assert.equal(counted(),209);assert.equal(box('two-0').checked,false);assert.equal(box('two-1').checked,true);
assert.deepEqual(await sent(),others('two-0'));
""")
