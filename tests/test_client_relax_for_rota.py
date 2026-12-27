"""Allow for this rota (rule_catalogue.ts numberFields): the number the server takes, from the compiled client in Node."""
from .test_client_read_recovery import run


def test_a_number_relaxed_for_one_rota_says_what_holds_and_is_never_none(client_modules):
    run(client_modules, r"""
const {numberFields}=await mod('rule_catalogue.js'),{RULE_CATALOGUE_V2}=await mod('generated_tables.js');
const entry=RULE_CATALOGUE_V2.find(e=>e.id==='workload_limit'),e={...entry,numbers:{min:entry.numbers.min,max:entry.numbers.max}};
const draw=rota=>{const w={id:'l1',numbers:{min:{value:10,level:'mandatory'},max:{value:40,level:'mandatory'}}},read=[];
  const {node}=numberFields(e,w,true,read,undefined,()=>'',undefined,undefined,!rota,rota);main.replaceChildren(node);
  const inputs=node.querySelectorAll('input').filter(n=>n.getAttribute('type')==='number');
  return {w,read:()=>read.forEach(r=>r()),min:inputs[0],max:inputs[1],none:node.querySelectorAll('.rc-none').map(n=>n.textContent),text:node.textContent};};
const needed=n=>n.required===true||n.hasAttribute('required');
const rule=draw(undefined);
assert.deepEqual(rule.none,['No minimum','No limit']);assert.ok(!needed(rule.max));assert.ok(!rule.text.includes('Now '));
const rota=draw({policy_id:'p1',mode:'set',line_id:'l0',number:'max',amount:40});
assert.deepEqual(rota.none,[]);assert.ok(needed(rota.max)&&!needed(rota.min));
assert.match(rota.text,/Now \D*40/);
rota.max.value='45';rota.read();assert.equal(rota.w.numbers.max.value,45);assert.equal(rota.w.numbers.min.value,10);
""")


def test_a_maximum_alone_relaxed_for_one_rota_has_no_no_limit_choice(client_modules):
    """A maximum-only blocker still needs the rota adjustment number, so its field cannot be cleared to No limit."""
    run(client_modules, r"""
const {numberFields}=await mod('rule_catalogue.js'),{RULE_CATALOGUE_V2}=await mod('generated_tables.js');
const entry=RULE_CATALOGUE_V2.find(e=>e.id==='workload_limit');
const w={id:'l1',numbers:{max:{value:40,level:'mandatory'}}},read=[];
const {node}=numberFields({...entry,numbers:{max:entry.numbers.max}},w,true,read,undefined,()=>'',undefined,undefined,false,
  {policy_id:'p1',mode:'set',line_id:'l0',number:'max',amount:40});
const max=node.querySelector('input[type="number"]');
assert.ok(max.required||max.hasAttribute('required'));
assert.equal(node.querySelectorAll('.rc-none').length,0);
assert.match(node.textContent,/Now \D*40/);
""")


def test_the_window_for_one_rota_opens_with_what_the_line_counts(client_modules):
    """Measure and Period are required choices: filled from the line the server sends, nothing is left to choose."""
    run(client_modules, r"""
const {countFields}=await mod('rule_catalogue.js'),{RULE_CATALOGUE_V2}=await mod('generated_tables.js');
const entry=RULE_CATALOGUE_V2.find(e=>e.id==='workload_limit');
const node=countFields(entry,{id:'l1',numbers:{max:{value:40}},measure:'scheduled_hours',period:{kind:'calendar_week'}},true,[]);
assert.deepEqual(node.querySelectorAll('select').slice(0,2).map(n=>n.value),['scheduled_hours','calendar_week']);
""")


def test_a_reader_sees_counting_dates_only_where_the_line_has_some(client_modules):
    """An empty date shows its example, and in a line that cannot be edited that reads like the date itself."""
    run(client_modules, r"""
const {countFields}=await mod('rule_catalogue.js'),{RULE_CATALOGUE_V2}=await mod('generated_tables.js');
const entry=RULE_CATALOGUE_V2.find(e=>e.id==='workload_limit');
const shown=(editable,dates)=>{const box=document.createElement('div');
  box.append(countFields(entry,{id:'l1',numbers:{max:{value:40}},measure:'scheduled_hours',period:{kind:'calendar_week',...dates}},editable,[]));
  const n=box.querySelectorAll('input').find(x=>x.getAttribute('placeholder')&&!['number','search'].includes(x.getAttribute('type')));
  assert.ok(n,'a date field is drawn');
  return n.closest('[hidden]')?null:box.querySelectorAll('input').filter(x=>x.getAttribute('type')!=='number'&&!x.closest('[hidden]')).map(x=>x.value?'':x.getAttribute('placeholder')).filter(Boolean);};
assert.equal(shown(true,{})[0].startsWith('e.g.'),true);
assert.equal(shown(false,{}),null);
assert.deepEqual(shown(false,{starts_on:'2030-01-06'}),['Ongoing']);
assert.deepEqual(shown(false,{ends_on:'2030-02-02'}),['From the start']);
""")


def test_a_line_replaced_by_many_names_the_first_and_counts_the_rest(client_modules):
    run(client_modules, r"""
const {winnersSaid}=await mod('rules_tree.js'),lines=n=>Array.from({length:n},(_,i)=>'line '+(i+2));
assert.deepEqual([0,1,2,3,4,99].map(n=>winnersSaid(lines(n))),['more specific lines','line 2','line 2 and line 3',
  'line 2 and line 3 and line 4','line 2, line 3 and 2 more','line 2, line 3 and 97 more']);
""")
